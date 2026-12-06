"""原语言测试发现与沿调用链追踪源业务候选。"""
from pathlib import Path, PurePosixPath
import re

from .codegraph import CodeGraph, IndexIdentity, index_identity, index_key, symbol_identity, symbol_key
from .file_context import code_text
from .public_test_analysis import call_evidence, is_test
from .source_extract import _CONTAINER_DELEGATE_KINDS, _CONTENT_KINDS, _FILE_RANGE_KINDS


def _is_constructor_member(item: dict, type_name: str, language: str) -> bool:
    key = item['key']
    if language == 'Python':
        return key['name'] == '__init__'
    return item['node'].get('kind') == 'constructor' or key['name'] == type_name


def _type_constructors(
    type_key: dict, graph: CodeGraph, root: Path, language: str,
    records: dict[IndexIdentity, dict], test_files: set[str],
) -> tuple[list[dict], list[dict]]:
    """从实例化类型解析项目内构造器（含无显式定义时的基类构造器）。"""
    path = PurePosixPath(type_key['filePath'])
    if path.as_posix() in test_files or is_test_file(path):
        return [], []
    context = graph.type_context(root, type_key)
    direct = [
        records[index_identity(item['key'])]
        for item in context['members']
        if _is_constructor_member(item, type_key['name'], language)
        and index_identity(item['key']) in records
    ]
    if direct:
        return direct, []
    for base in context['bases']:
        if base['node']['kind'] not in {'class', 'struct', 'interface'}:
            continue
        base_key = base['key']
        base_path = PurePosixPath(base_key['filePath'])
        if base_path.as_posix() in test_files or is_test_file(base_path):
            continue
        base_context = graph.type_context(root, base_key)
        inherited = [
            records[index_identity(item['key'])]
            for item in base_context['members']
            if _is_constructor_member(item, base_key['name'], language)
            and index_identity(item['key']) in records
        ]
        if inherited:
            evidence = [{'kind': 'base_member', 'source': symbol_key(type_key), 'target': symbol_key(base_key)}]
            return inherited, evidence
    return [], []


def is_test_file(file):
    return (file.name == 'conftest.py' or
            any(part.lower() in {'test', 'tests', 'public_test', 'public_tests'} or
                part.lower().endswith('.tests') for part in file.parts[:-1]))


def source_tests(inventory: dict, language: str) -> list[dict]:
    """从索引识别原语言测试，包括测试文件中带断言的 C++ main。"""
    tests = []
    for record in inventory['functions']:
        key, node = record['key'], record['node']
        file = PurePosixPath(key['filePath'])
        standalone = language == 'C++' and (is_test_file(file) or 'test' in file.stem.lower()) and (
            key['name'].startswith('test_') or key['name'] == 'main'
            and re.search(r'\bassert\s*\(', code_text(record['source'], language)))
        if standalone or is_test(node, record['source'], key['filePath'], language):
            tests.append(record)
    return tests


def _symbol_record(
    target: dict, graph: CodeGraph, root: Path,
    records: dict[IndexIdentity, dict], test_files: set[str],
    symbols_cache: dict[str, list[dict]],
) -> dict | None:
    """为 getCallees().references 或无显式构造器的类补齐可核验记录。"""
    path = PurePosixPath(target['filePath'])
    if path.as_posix() in test_files or is_test_file(path):
        return None
    identity = index_identity(target)
    if identity in records:
        return records[identity]
    if path.as_posix() not in symbols_cache:
        symbols_cache[path.as_posix()] = graph.file_symbols(root, path.as_posix())['symbols']
    symbols = symbols_cache[path.as_posix()]
    entry = next((row for row in symbols if index_identity(row['key']) == identity), None)
    if entry is None:
        entry = next((row for row in symbols if symbol_identity(row['key']) == symbol_identity(target)), None)
    if entry is None:
        return None
    kind = entry['kind']
    if kind in _CONTAINER_DELEGATE_KINDS and entry.get('container'):
        return _symbol_record(entry['container'], graph, root, records, test_files, symbols_cache)
    key = index_key(entry['key'])
    record_id = index_identity(key)
    if record_id in records:
        return records[record_id]
    if kind in _CONTENT_KINDS:
        content = graph.content(root, node=key)
        node = content['node']
        source = content['source']
    elif kind in _FILE_RANGE_KINDS:
        lines = (root / key['filePath']).read_text(encoding='utf-8-sig').splitlines(keepends=True)
        source = ''.join(lines[entry['startLine'] - 1:entry['endLine']])
        node = {
            'id': key.get('symbolId') or f"{kind}:{key['filePath']}:{key['startLine']}",
            'kind': kind,
            'name': key['name'],
            'qualifiedName': entry.get('qualifiedName', key['name']),
            'filePath': key['filePath'],
            'startLine': entry['startLine'],
            'endLine': entry['endLine'],
        }
    else:
        return None
    record = {'key': key, 'node': node, 'source': source}
    records[record_id] = record
    return record


def _imported_non_function_symbols(
    file: str, source: str, language: str, graph: CodeGraph, root: Path,
    records: dict[IndexIdentity, dict], test_files: set[str],
    symbols_cache: dict[str, list[dict]],
) -> list[dict]:
    """借助上游 getFileImports 补齐跨文件导入的项目内非函数符号（常量/枚举/类型别名）。"""
    tokens = set(re.findall(r'\b[A-Za-z_]\w*\b', code_text(source, language)))
    results = []
    for item in graph.file_imports(root, file).get('imports', []):
        for binding in item.get('bindings', []):
            res = binding.get('resolution') or item.get('resolution') or {}
            if res.get('kind') != 'project':
                continue
            target_file = res.get('targetFilePath')
            local = binding.get('localName', '')
            imported = binding.get('importedName', '')
            if not target_file or not local or local not in tokens:
                continue
            if target_file not in symbols_cache:
                symbols_cache[target_file] = graph.file_symbols(root, target_file)['symbols']
            for sym in symbols_cache[target_file]:
                if sym['kind'] not in {'variable', 'constant', 'enum', 'enum_member', 'type_alias', 'union'}:
                    continue
                if sym['key']['name'] == imported or (local == imported and sym['key']['name'] in tokens):
                    rec = _symbol_record(sym['key'], graph, root, records, test_files, symbols_cache)
                    if rec is not None:
                        results.append(rec)
    return results


def source_business_calls(
    test: dict, graph: CodeGraph, root: Path, language: str,
    records: dict[IndexIdentity, dict], test_files: set[str],
    symbols_cache: dict[str, list[dict]] | None = None,
) -> tuple[list[dict], list[dict]]:
    """沿原测试及其辅助函数查找业务入口（含函数、构造器及非函数引用符号）。"""
    symbols_cache = symbols_cache if symbols_cache is not None else {}
    pending, seen, functions, evidence = [test], set(), [], []
    while pending:
        record = pending.pop()
        identity = index_identity(record['key'])
        if identity in seen:
            continue
        seen.add(identity)
        file = PurePosixPath(record['key']['filePath'])
        if file.as_posix() in test_files or is_test_file(file):
            response = graph.callees(root, record['node'])
            evidence.extend(call_evidence(record['key'], response))
            called_owners = set()
            for target in response['functions']:
                if (key := index_identity(target)) in records:
                    pending.append(records[key])
                    qn = records[key]['node'].get('qualifiedName', '')
                    if '::' in qn:
                        called_owners.add(qn.rsplit('::', 1)[0])
            for target in response['instantiates']:
                ctors, relations = _type_constructors(target, graph, root, language, records, test_files)
                if ctors:
                    pending.extend(ctors)
                    evidence.extend(relations)
                elif target['name'] not in called_owners:
                    if (type_record := _symbol_record(target, graph, root, records, test_files, symbols_cache)):
                        pending.append(type_record)
            for target in response['references']:
                if (ref_record := _symbol_record(target, graph, root, records, test_files, symbols_cache)):
                    pending.append(ref_record)
            pending.extend(_imported_non_function_symbols(
                file.as_posix(), record['source'], language, graph, root, records, test_files, symbols_cache,
            ))
        else:
            source = record['source']
            is_callable = record['node'].get('kind') in {'function', 'method', 'constructor'}
            if (source.strip() and not record['node'].get('isAbstract')
                    and (not is_callable or language == 'Python' or '{' in source or '=>' in source)):
                functions.append(record)
    return functions, evidence
