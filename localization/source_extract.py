"""源码获取接口的入口定位、依赖遍历与原文范围整理。"""
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, field
import logging
from pathlib import Path
import re
from typing import TYPE_CHECKING

from .config import SDK_LANGUAGES, files_under
from .codegraph import CodeGraph, IndexIdentity, index_identity, index_key, symbol_identity
from .file_context import create_snapshot, check_snapshot, code_text
from .source_dependencies import collect_file_dependencies, collect_python_dependencies

logger = logging.getLogger(__name__)

if TYPE_CHECKING:
    from .api import Localization


@dataclass
class _SourceLookup:
    """在一次提取内共用源码和位置查询，保留用于一致性检查的原文。"""

    root: Path
    graph: CodeGraph
    contents: dict[IndexIdentity, dict]
    sources: dict[str, str] = field(default_factory=dict)
    imports_by_file: dict[str, list[dict]] = field(default_factory=dict)
    symbols_by_file: dict[str, dict] = field(default_factory=dict)

    def source(self, file: str) -> str:
        if file not in self.sources:
            path = (self.root / file).resolve(strict=True)
            if not path.is_file() or not path.is_relative_to(self.root):
                raise ValueError('上游源码文件越界：' + file)
            self.sources[file] = path.read_bytes().decode('utf-8-sig')
        return self.sources[file]

    def content(self, key: dict) -> dict:
        identity = index_identity(key)
        if identity not in self.contents:
            self.contents[identity] = self.graph.content(self.root, node=key)
        return self.contents[identity]

    def owning_unit(self, node: dict) -> dict:
        return self.graph.location(self.root, node).get('container') or node

    def dependency_files(self, file: str) -> set[str]:
        response = self.graph.call(
            'getDependencies', self.root, level='file', input={'kind': 'file', 'filePath': file},
        )
        return {row['filePath'] for row in response.get('dependencies', [])}

    def file_imports(self, file: str) -> list[dict]:
        if file not in self.imports_by_file:
            self.imports_by_file[file] = self.graph.file_imports(self.root, file)['imports']
        return self.imports_by_file[file]

    def file_symbols(self, file: str) -> dict:
        if file not in self.symbols_by_file:
            self.symbols_by_file[file] = self.graph.file_symbols(self.root, file)
        return self.symbols_by_file[file]


def analyze_source(root: Path, language: str, graph: CodeGraph) -> dict:
    """供映射与提取复用的源函数记录，每条同时保留key、原文和原生节点。"""
    snapshot = create_snapshot(root, [root])
    graph.prepare(root, SDK_LANGUAGES[language])
    functions = []
    for node in graph.functions(root):
        content = graph.content(root, node=node)
        functions.append({'key': index_key(node), 'node': node, 'source': content['source'], 'spans': content['spans']})
    check_snapshot(snapshot)
    return {'root': str(root), 'language': language, 'functions': functions, 'snapshot': snapshot}


def extract_source(service: "Localization", project: dict, functions: list[dict]) -> dict:
    """按函数 key 定位入口单元，并汇总源码范围和外部导入依赖。"""
    inventory = service._source_analysis(project)
    root = Path(inventory['root'])
    graph, language = service.graph, service.source
    nodes = [row['node'] for row in inventory['functions']]
    lookup = _SourceLookup(root, graph, {
        index_identity(row['key']): {'node': row['node'], 'source': row['source'], 'spans': row['spans']}
        for row in inventory['functions']
    })
    project_files = [p.relative_to(root).as_posix() for p in files_under(root)]
    entries, direct_entry_ranges = _resolve_entries(functions, nodes, lookup)
    pending, visited = deque((selector, True) for selector in entries), set()
    result = {'entry_units': [], 'dependencies': {'project': [], 'external': []}}
    entry_ranges, dependency_ranges = dict(direct_entry_ranges), {}
    # 队列中的每项都是已确认的源码单元。文件查询只提供候选，不直接扩大交付范围。
    while pending:
        selector, entry = pending.popleft()
        identity = index_identity(selector)
        if identity in visited:
            continue
        visited.add(identity)
        unit = lookup.content(selector)
        spans = source_ranges(unit, lookup.source)
        destination = entry_ranges if entry else dependency_ranges
        for span in spans:
            key = (span['filePath'], span['startLine'], span['endLine'])
            destination[key] = span
        identifiers = referenced_names(unit['source'], language)
        candidates, reference_ranges, function_references = _collect_unit_dependencies(
            lookup, selector, unit, spans, nodes, language, identifiers,
        )
        dependency_ranges.update(reference_ranges)

        if language == 'Python':
            file_candidates, file_ranges, external = collect_python_dependencies(
                spans, selector['name'], project_files,
                source=lookup.source, file_imports=lookup.file_imports, file_symbols=lookup.file_symbols,
            )
        else:
            file_candidates, file_ranges, external = collect_file_dependencies(
                spans, selector['name'], language, nodes, identifiers, function_references,
                owning_unit=lookup.owning_unit, dependency_files=lookup.dependency_files,
                file_imports=lookup.file_imports,
            )
        candidates.update(file_candidates)
        dependency_ranges.update(file_ranges)
        result['dependencies']['external'].extend(external)
        for target in candidates.values():
            node = lookup.content(target)['node']
            if node['kind'] in {'function', 'method', 'constructor'}:
                target = lookup.owning_unit(index_key(target))
            pending.append((target, False))

    # 多个入口和依赖可能覆盖同一单元，入口优先，范围按原始坐标去重。
    result['entry_units'] = sorted(entry_ranges.values(), key=lambda r: (r['filePath'], r['startLine']))
    result['dependencies']['project'] = sorted(
        [span for key, span in dependency_ranges.items() if not any(
            span['filePath'] == entry['filePath'] and entry['startLine'] <= span['startLine']
            and span['endLine'] <= entry['endLine'] for entry in entry_ranges.values())],
        key=lambda r: (r['filePath'], r['startLine']))
    result['dependencies']['external'] = list({tuple(row.items()): row for row in result['dependencies']['external']}.values())
    check_snapshot(inventory['snapshot'])
    return result


_CONTENT_KINDS = {'function', 'method', 'constructor', 'class', 'struct', 'interface', 'variable', 'constant', 'type_alias'}
_FILE_RANGE_KINDS = {'enum', 'union', 'trait'}
_CONTAINER_DELEGATE_KINDS = {'enum_member', 'field', 'property'}


def _resolve_reference_target(
    lookup: _SourceLookup,
    target: dict,
    candidates: dict[IndexIdentity, dict],
    extra_ranges: dict[tuple[str, int, int], dict],
    *,
    seen: set[IndexIdentity] | None = None,
) -> None:
    """按 getFileSymbols 类型分流函数级引用目标，避免对 enum/field 调用 getContent。"""
    seen = seen if seen is not None else set()
    identity = index_identity(target)
    if identity in seen:
        return
    seen.add(identity)
    symbols = lookup.file_symbols(target['filePath'])['symbols']
    entry = next((row for row in symbols if index_identity(row['key']) == identity), None)
    if entry is None:
        entry = next((row for row in symbols if symbol_identity(row['key']) == symbol_identity(target)), None)
    if entry is None:
        logger.warning('getFileSymbols 未找到引用符号：%s', target)
        return
    kind = entry['kind']
    if kind in _CONTENT_KINDS:
        candidates[index_identity(entry['key'])] = entry['key']
    elif kind in _FILE_RANGE_KINDS:
        file = entry['key']['filePath']
        extra_ranges[(file, entry['startLine'], entry['endLine'])] = {
            'filePath': file,
            'name': entry.get('qualifiedName', entry['key']['name']),
            'startLine': entry['startLine'],
            'endLine': entry['endLine'],
        }
    elif kind in _CONTAINER_DELEGATE_KINDS and entry.get('container'):
        _resolve_reference_target(lookup, entry['container'], candidates, extra_ranges, seen=seen)


def _collect_unit_dependencies(
    lookup: _SourceLookup,
    selector: dict,
    unit: dict,
    spans: list[dict],
    nodes: list[dict],
    language: str,
    identifiers: set[str],
) -> tuple[dict[IndexIdentity, dict], dict[tuple[str, int, int], dict], set[str]]:
    """整理成员调用、非函数引用、类型关系以及文件依赖筛选所需的引用名。"""
    candidates, reference_ranges = {}, {}
    members = [node for node in nodes if any(
        node['filePath'] == span['filePath'] and span['startLine'] <= node['startLine'] <= span['endLine']
        for span in spans)]
    function_references = set()
    for member in members:
        body = lookup.content(member)['source']
        clean_body = code_text(body, language)
        if language == 'Python':
            body_start = clean_body.find(':')
        else:
            body_start = clean_body.find('{')
            if body_start < 0:
                body_start = clean_body.find('=>')
        # 抽象方法只有声明。声明中的方法名不能充当调用另一实现的证据。
        if body_start >= 0:
            function_references.update(referenced_names(clean_body[body_start + 1:], language))
        response = lookup.graph.callees(lookup.root, member)
        for field in ('functions', 'decorators', 'instantiates'):
            for target in response[field]:
                candidates[index_identity(target)] = target
        for target in response['references']:
            _resolve_reference_target(lookup, target, candidates, reference_ranges)
    if unit['node']['kind'] in {'class', 'struct', 'interface'}:
        context = lookup.graph.type_context(lookup.root, selector)
        for field in ('bases', 'initializers', 'bindings'):
            for relation in context[field]:
                target = relation['key']
                candidates[index_identity(target)] = target
        dependencies = lookup.graph.call('getDependencies', lookup.root, level='class', input=index_key(selector))
        for target in dependencies['dependencies']:
            if target['name'] in identifiers:
                candidates[index_identity(target)] = target
    return candidates, reference_ranges, function_references


def _resolve_entries(
    functions: list[dict], nodes: list[dict], lookup: _SourceLookup,
) -> tuple[list[dict], dict[tuple[str, int, int], dict]]:
    """公开输入用三元键定位函数或非函数业务符号，索引查询沿用上游完整定位键。"""
    entries, direct_ranges = [], {}
    for function in functions:
        candidates = [node for node in nodes if symbol_identity(function) == symbol_identity(node)]
        if len(candidates) > 1:
            raise ValueError('入口函数三元定位键存在歧义：' + repr(function))
        if len(candidates) == 1:
            entries.append(lookup.owning_unit(candidates[0]))
            continue
        symbols = lookup.file_symbols(function['filePath'])['symbols']
        matched = [row for row in symbols if symbol_identity(row['key']) == symbol_identity(function)]
        if not matched:
            raise ValueError('未找到入口函数：' + repr(function))
        if len(matched) > 1:
            raise ValueError('入口符号三元定位键存在歧义：' + repr(function))
        entry = matched[0]
        kind = entry['kind']
        if kind in _CONTENT_KINDS:
            entries.append(entry['key'])
        elif kind in _FILE_RANGE_KINDS:
            file = entry['key']['filePath']
            direct_ranges[(file, entry['startLine'], entry['endLine'])] = {
                'filePath': file,
                'name': entry.get('qualifiedName', entry['key']['name']),
                'startLine': entry['startLine'],
                'endLine': entry['endLine'],
            }
        elif kind in _CONTAINER_DELEGATE_KINDS and entry.get('container'):
            entries.append(entry['container'])
        else:
            raise ValueError('不支持的入口符号类型：' + repr(function))
    return entries, direct_ranges


def referenced_names(source: str, language: str) -> set[str]:
    return set(re.findall(r'\b[A-Za-z_]\w*\b', code_text(source, language)))


def source_ranges(content: dict, source: Callable[[str], str]) -> list[dict]:
    """直接使用上游返回的分段坐标，按原文边界核验。"""
    node = content['node']
    unit_name = node.get('qualifiedName', node['name'])
    spans = content.get('spans') or []
    if not spans:
        raise ValueError('上游源码范围缺失：' + node['filePath'])
    result = []
    for item in spans:
        file = item['filePath']
        lines = source(file).splitlines()
        if not 1 <= item['startLine'] <= item['endLine'] <= len(lines):
            raise ValueError('上游源码范围无效：' + file)
        result.append({'filePath': file, 'name': unit_name,
                       'startLine': item['startLine'], 'endLine': item['endLine']})
    return result



