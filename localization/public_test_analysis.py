"""识别公测用例和源码范围，按需查询辅助代码的调用关系。"""
from collections import defaultdict
from collections.abc import Iterable
import logging
import os
from pathlib import Path
import re

from .codegraph import CodeGraph, GraphError, SymbolIdentity, index_key, rebase_key, symbol_identity, symbol_key
from .config import SDK_LANGUAGES, public_directories, language as normalize_language
from .file_context import SourceText, create_snapshot, check_snapshot, snapshot_roots

logger = logging.getLogger(__name__)

# 实例化与引用关系指向类型声明，这些声明不在 getAllFunctions 返回的函数单元中。
DECLARATION_RELATIONS = ('instantiates', 'references')


EXTENSIONS = {'python': ('.py', '.pyi'), 'java': ('.java',), 'csharp': ('.cs',),
              'cpp': ('.c', '.cpp', '.cc', '.cxx', '.h', '.hpp', '.hh', '.hxx'), 'rust': ('.rs',)}


def reference_identity(ref: dict) -> SymbolIdentity:
    if not isinstance(ref, dict) or set(ref) != {'filePath', 'name', 'startLine'}:
        raise ValueError('用例必须包含filePath、name、startLine')
    return symbol_identity(ref)


def unit_reference(unit):
    return {key: unit[key] for key in ('filePath', 'startLine', 'endLine', 'startByte', 'endByte')}


def unit_identity(unit):
    return unit['filePath'], unit['startByte'], unit['endByte']


def is_test(node, source, file, language):
    """按上游 testIdentity 识别测试用例。"""
    identity = node.get('testIdentity')
    return isinstance(identity, dict) and identity.get('role') == 'case'


def import_bindings(line):
    """只接受可按绑定逐项核对的单行导入，复杂写法沿用完整原行。"""
    match = re.fullmatch(r'(\s*)(from\s+[\w.]+\s+import|import)\s+([^#;\n]+?)(\r?\n)?', line)
    if not match:
        return None
    bindings = [part.strip() for part in match[3].split(',')]
    if not all(re.fullmatch(r'[A-Za-z_]\w*(?:\.\w+)*(?:\s+as\s+[A-Za-z_]\w*)?', b) for b in bindings):
        return None
    return match[1], match[2], bindings, match[4] or ''


def binding_name(binding):
    parts = binding.split()
    return parts[-1] if len(parts) == 3 else binding.split('.')[0]


def _collect_test_nodes(directories, root, files, language, graph):
    """核对上游原文，收集公测用例、所属类型、文件导入与辅助定义。"""
    units, rows, file_imports = [], [], {}
    for directory in directories:
        prefix = directory.relative_to(root)
        graph.prepare(directory, SDK_LANGUAGES[language])
        nodes = graph.functions(directory)
        for file, record in files.items():
            if 'source' not in record or not Path(file).is_relative_to(prefix):
                continue
            relative = Path(file).relative_to(prefix).as_posix()
            content = graph.content(directory, file=relative)
            if content['source'].lstrip('\ufeff') != record['source'].lstrip('\ufeff'):
                raise ValueError('SOURCE_CHANGED：上游原文与公测快照不一致')
            file_imports[file] = graph.file_imports(directory, relative)['imports']
        for node in nodes:
            file = (prefix / node['filePath']).as_posix()
            if file not in files or 'source' not in files[file]:
                continue
            source = files[file]['source']
            lines = source.splitlines(keepends=True)
            span = node['spans'][0]
            first = span['startLine'] - 1
            last = span['endLine']
            if first < 0 or last > len(lines) or first >= last:
                raise ValueError('上游测试节点行号越界')
            start = len(''.join(lines[:first]).encode(files[file]['encoding']))
            end = len(''.join(lines[:last]).encode(files[file]['encoding']))
            text = ''.join(lines[first:last])
            test = is_test(node, text, file, language)
            unit = {'filePath': file, 'startByte': start, 'endByte': end,
                    'startLine': first + 1, 'endLine': last, 'source': text,
                    'kind': 'test' if test else 'helper', 'name': node['name'],
                    'node': node}
            units.append(unit)
            if test:
                located = graph.location(directory, node)
                # 公测输出使用工程相对路径，查询继续使用当前索引的原生节点。
                ref = rebase_key(node, directory, root)
                container = located.get('container')
                scope = ''
                owner_range = None
                if container:
                    parent = graph.content(directory, node=container)['node']
                    scope = parent.get('qualifiedName', container['name'])
                    if language in {'Python', 'Java', 'C#'} and parent['filePath'] == node['filePath']:
                        owner_range = (parent['startLine'], parent['endLine'])
                containers = []
                for item in located['containers']:
                    if item['filePath'] != node['filePath']:
                        continue
                    entry = {**rebase_key(item, directory, root), 'kind': item['kind']}
                    if 'endLine' in item:
                        entry['endLine'] = item['endLine']
                    if language == 'Python' and item['kind'] == 'class':
                        entry['declarationStartLine'] = graph.content(directory, node=item)['spans'][0]['startLine']
                    containers.append(entry)
                fixture_spans = []
                fixture = located.get('fixture')
                if fixture:
                    for fspan in graph.content(directory, node=fixture)['spans']:
                        rebased_file = (prefix / fspan['filePath']).as_posix()
                        if rebased_file in files and 'source' in files[rebased_file]:
                            fixture_spans.append({
                                'filePath': rebased_file,
                                'startLine': fspan['startLine'],
                                'endLine': fspan['endLine'],
                            })
                rows.append({'case': ref, 'unit': unit_reference(unit), 'container': scope,
                             'owner_range': owner_range, 'containers': containers,
                             'fixture_spans': fixture_spans, 'testIdentity': node.get('testIdentity')})
    if not rows:
        raise ValueError('上游索引和测试标记未识别到公测用例')
    seen = set()
    for row in rows:
        identity = reference_identity(row['case'])
        if identity in seen:
            raise ValueError(f"公测三元定位键无法区分同名节点：{row['case']}")
        seen.add(identity)
    return units, rows, file_imports


def analyze_tests(
    test_directories: str | Path | Iterable[str | Path], language: str, graph: CodeGraph,
) -> dict:
    """在同一公测快照上识别用例、源码单元和文件内容。"""
    name = normalize_language(language)
    directories = [test_directories] if isinstance(test_directories, (str, Path)) else list(test_directories)
    directories = list(dict.fromkeys(Path(p).resolve(strict=True) for p in directories))
    if not directories or any(not p.is_dir() for p in directories):
        raise ValueError('须提供原公测目录')
    if any(a != b and a.is_relative_to(b) for a in directories for b in directories):
        raise ValueError('测试目录不能相互嵌套')
    root = Path(os.path.commonpath(directories))
    if root in directories:
        root = root.parent
    root = next((p for p in [root, *root.parents] if p.name == 'target_project'), root)

    extensions = EXTENSIONS[SDK_LANGUAGES[name]]
    snapshot = create_snapshot(root, directories)
    files = {}
    for relative_path in snapshot['files']:
        if relative_path.endswith(extensions):
            source = SourceText((root / relative_path).read_bytes(), name == 'Python')
            files[relative_path] = {'source': source.text, 'encoding': source.encoding}
        else:
            files[relative_path] = {'resource': True}

    units, rows, file_imports = _collect_test_nodes(directories, root, files, name, graph)
    return {'language': name, 'cases': rows, 'units': units, 'files': files,
            'imports': file_imports, 'snapshot': snapshot}


def indexed_test_key(graph: CodeGraph, project: Path, case: dict) -> tuple[Path, dict]:
    """从原公测索引恢复公开用例对应的内部定位键。"""
    origin = next((root for root in public_directories(project)
                   if (project / case['filePath']).is_relative_to(root)), None)
    if origin is None:
        raise ValueError(f"用例不在原公测目录中：{case}")
    key = rebase_key(case, project, origin)
    matches = [row for row in graph.function_keys(origin) if symbol_key(row) == key]
    if len(matches) != 1:
        raise ValueError(f"原公测三元定位键未唯一命中：{case}，候选：{matches}")
    return origin, matches[0]


def test_label(row):
    identity = row.get('testIdentity')
    return identity['displayName'] if identity else row['case']['name']


def call_evidence(node, response):
    """记录已解析的装饰与实例化关系，供核验引用。"""
    return [{'kind': kind, 'source': symbol_key(node), 'target': symbol_key(target)}
            for kind, field in (('decorates', 'decorators'), ('instantiates', 'instantiates'))
            for target in response[field]]


def _test_calls(analysis, graph):
    """按关系类别和公测范围收集必保项，类型关系单独作为证据。"""
    snapshot = analysis['snapshot']
    root = Path(snapshot['root'])
    calls, evidence, targets = defaultdict(set), {}, defaultdict(list)
    for directory in snapshot_roots(snapshot):
        prefix = directory.relative_to(root)
        units = {unit['node']['id']: unit for unit in analysis['units']
                 if Path(unit['filePath']).is_relative_to(prefix)}
        for unit in units.values():
            response = graph.callees(directory, unit['node'])
            identity = unit_identity(unit)
            for relation in call_evidence(unit['node'], response):
                for end in ('source', 'target'):
                    key = relation[end]
                    key['filePath'] = (prefix / key['filePath']).as_posix()
                evidence.setdefault(identity, []).append(relation)
            # 保留索引内原始key供 getContent 定位，另存工程相对路径用于过滤。
            for field in DECLARATION_RELATIONS:
                for item in response[field]:
                    targets[identity].append((directory, item, (prefix / item['filePath']).as_posix()))
            for edge in response['edges']:
                target = units.get(edge['target'])
                if edge['source'] == unit['node']['id'] and target and (
                        edge['kind'] == 'calls' or edge['kind'] == 'decorates' and target['kind'] == 'helper'):
                    calls[identity].add(unit_identity(target))
    return dict(calls), evidence, dict(targets)


def unit_evidence(analysis, selected):
    return [row for unit in sorted(selected) for row in analysis['call_evidence'].get(unit, ())]


def required_units(
    analysis: dict, cases: list[dict], graph: CodeGraph, *, extra_units: set[tuple[str, int, int]] | None = None,
) -> set[tuple[str, int, int]]:
    """按需查询公测调用图，收集可达的必要代码单元。"""
    if 'calls' not in analysis:
        analysis['calls'], analysis['call_evidence'], analysis['relation_targets'] = _test_calls(analysis, graph)
    selected = {unit_identity(row['unit']) for row in analysis['cases'] if row['case'] in cases}
    if extra_units:
        selected.update(extra_units)
    pending = list(selected)
    while pending:
        for target in analysis['calls'].get(pending.pop(), ()):
            if target not in selected:
                selected.add(target)
                pending.append(target)
    return selected


def _declaration_scopes(
    analysis: dict, selected: set[tuple[str, int, int]], graph: CodeGraph,
) -> tuple[list[dict], set[tuple[str, int, int]]]:
    """把已选单元实例化或引用的类型声明解析为原文范围，并收集声明内的成员单元。"""
    root = Path(analysis['snapshot']['root'])
    sources = {name for name, row in analysis['files'].items() if 'source' in row}
    indexed = {(unit['filePath'], unit['name'], unit['startLine']) for unit in analysis['units']}
    declarations, members = {}, set()
    for identity in sorted(selected):
        for directory, item, file in analysis['relation_targets'].get(identity, ()):
            key = symbol_key(item)
            # 外部类型和已是函数单元的目标无需按声明保留。
            if file not in sources or (file, key['name'], key['startLine']) in indexed:
                continue
            try:
                content = graph.content(directory, node=index_key(item))
            except GraphError as exc:
                # 上游白名单未覆盖的节点种类（如 enum、trait）无法按key读取，跳过而不中断组装。
                logger.warning('跳过无法读取的类型声明 %s（%s:%s）：%s',
                               key['name'], file, key['startLine'], exc)
                continue
            prefix = directory.relative_to(root)
            node = content['node']
            for span in content['spans']:
                path = (prefix / span['filePath']).as_posix()
                if path not in sources:
                    continue
                first, last = span['startLine'], span['endLine']
                declarations.setdefault((path, first, last), {
                    'filePath': path, 'startLine': first, 'endLine': last,
                    'name': key['name'], 'kind': node.get('kind', ''),
                    'qualifiedName': node.get('qualifiedName', key['name']),
                })
                for unit in analysis['units']:
                    if (unit['filePath'] == path
                            and first <= unit['startLine'] and unit['endLine'] <= last):
                        members.add(unit_identity(unit))
    return [declarations[name] for name in sorted(declarations)], members


def required_scopes(
    analysis: dict, cases: list[dict], graph: CodeGraph,
    *, extra_units: set[tuple[str, int, int]] | None = None,
) -> tuple[set[tuple[str, int, int]], list[dict]]:
    """在必保函数单元之外，纳入公测实例化或引用的类型声明及其成员单元。"""
    extra = set(extra_units or ())
    selected = set(required_units(analysis, cases, graph, extra_units=extra))
    while True:
        declarations, members = _declaration_scopes(analysis, selected, graph)
        if members <= selected:
            return selected, declarations
        extra |= members - selected
        selected = set(required_units(analysis, cases, graph, extra_units=extra))
