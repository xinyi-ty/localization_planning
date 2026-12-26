"""公测组装的前置约束计算、固定锚点提取与安全声明扩展。"""
from collections import defaultdict
from copy import deepcopy
from pathlib import Path
import re

from .codegraph import CodeGraph
from .file_context import code_text, prompt_files, python_statements, snapshot_roots
from .public_test_analysis import required_scopes, unit_identity, unit_reference


def _container_lines(source: str, container: dict, language: str) -> set[int]:
    """按上游返回的 containers 范围提取类头、外层类型壳与包/命名空间声明行。"""
    first = container.get('declarationStartLine', container['startLine'])
    if language == 'Python':
        for tokens in python_statements(source):
            if tokens[0].string == 'class' and tokens[0].start[0] == container['startLine']:
                return set(range(first, tokens[-1].end[0] + 1))
        return {first}
    last = container.get('endLine', first)
    masked = code_text(source, language)
    lines = masked.splitlines(keepends=True)
    if not 1 <= first <= last <= len(lines):
        return set()
    start = sum(map(len, lines[:first - 1]))
    end = start + sum(map(len, lines[first - 1:last]))
    if container['kind'] == 'namespace' and (first == last or '{' not in masked[start:end]):
        return set(range(first, last + 1))
    opening = masked.find('{', start, end)
    closing = masked.rfind('}', start, end)
    if not start <= opening < closing:
        return set()
    stack, pairs = [], {}
    for brace in re.finditer(r'[{}]', masked):
        if brace[0] == '{':
            stack.append(brace.start())
        elif stack:
            pairs[stack.pop()] = brace.start()
    if pairs.get(opening) != closing:
        return set()
    return set(range(first, masked.count('\n', 0, opening) + 2)) | {last}


_NON_DECLARATION_KINDS = {'namespace', 'module', 'package', 'file'}


def file_declarations(analysis: dict, graph: CodeGraph) -> dict[str, list[dict]]:
    """借助上游 getFileSymbols 收集公测文件内未作为函数单元的声明范围。"""
    snapshot = analysis['snapshot']
    root = Path(snapshot['root'])
    indexed = {(unit['filePath'], unit['name'], unit['startLine']) for unit in analysis['units']}
    result: dict[str, list[dict]] = {}
    for directory in snapshot_roots(snapshot):
        prefix = directory.relative_to(root)
        for name, record in analysis['files'].items():
            if 'source' not in record or not Path(name).is_relative_to(prefix):
                continue
            relative = Path(name).relative_to(prefix).as_posix()
            rows = result.setdefault(name, [])
            for symbol in graph.file_symbols(directory, relative)['symbols']:
                key = symbol['key']
                if (name, key['name'], key['startLine']) in indexed:
                    continue
                if symbol['kind'] in _NON_DECLARATION_KINDS:
                    continue
                rows.append({'filePath': name, 'name': key['name'],
                             'startLine': symbol['startLine'], 'endLine': symbol['endLine'],
                             'kind': symbol['kind'],
                             'qualifiedName': symbol.get('qualifiedName', key['name'])})
    return result


def _future_case_lines(analysis: dict, cases: list[dict]) -> dict[str, set[int]]:
    """未进入本轮的用例范围，补回同文件声明时不得跨越。"""
    blocked: dict[str, set[int]] = {}
    for row in analysis['cases']:
        if row['case'] not in cases:
            unit = row['unit']
            blocked.setdefault(unit['filePath'], set()).update(
                range(unit['startLine'], unit['endLine'] + 1))
    return blocked


def _line_span(row: dict) -> set[int]:
    return set(range(row['startLine'], row['endLine'] + 1))


def _line_ranges(lines: set[int]) -> list[list[int]]:
    ranges: list[list[int]] = []
    for line in sorted(lines):
        if ranges and line == ranges[-1][1] + 1:
            ranges[-1][1] = line
        else:
            ranges.append([line, line])
    return ranges


def _format_numbered_source(source: str, blocked: set[int]) -> str:
    lines = source.splitlines()
    if not blocked:
        return '\n'.join(f'{i}: {line}' for i, line in enumerate(lines, 1))
    rendered: list[str] = []
    index = 1
    while index <= len(lines):
        if index in blocked:
            end = index
            while end + 1 <= len(lines) and end + 1 in blocked:
                end += 1
            label = str(index) if index == end else f'{index}-{end}'
            rendered.append(f'{label}: [OMITTED FUTURE TEST LINES - DO NOT SELECT]')
            index = end + 1
        else:
            rendered.append(f'{index}: {lines[index - 1]}')
            index += 1
    return '\n'.join(rendered)


def _expand_safe_declarations(
    original: str, kept: set[int], candidates: list[dict], language: str, blocked: set[int],
) -> tuple[set[int], list[dict]]:
    """迭代收集保留代码引用、且不与未入选用例重叠的同文件声明行与声明记录。"""
    lines = original.splitlines(keepends=True)
    extra: set[int] = set()
    if not candidates:
        return extra, []
    while True:
        present = kept | extra
        text = ''.join(lines[n - 1] for n in sorted(present) if 1 <= n <= len(lines))
        referenced = set(re.findall(r'(?<![\w:.])[A-Za-z_]\w*', code_text(text, language)))
        added = set()
        for row in candidates:
            span = _line_span(row)
            if row['name'] in referenced and not span <= present and not span & blocked:
                added |= span
        if not added:
            break
        extra |= added
    matched = [row for row in candidates if _line_span(row) <= extra]
    return extra, matched


def _collect_fixed_anchors(
    analysis: dict, cases: list[dict], selected_rows: list[dict],
) -> tuple[dict[str, set[int]], set]:
    """收集本轮必保的容器壳、fixture、lifecycle hook 以及全选中文件的整文件范围。"""
    fixed = defaultdict(set)
    hooks = set()
    selected_files = {row['case']['filePath'] for row in selected_rows}
    selected_suites = set()
    selected_container_ranges = []
    for row in selected_rows:
        case_file = row['case']['filePath']
        identity = row.get('testIdentity')
        if isinstance(identity, dict) and identity.get('suite'):
            parts = identity['suite'].split('::')
            for i in range(1, len(parts) + 1):
                selected_suites.add((case_file, '::'.join(parts[:i])))
        if row.get('container'):
            selected_suites.add((case_file, row['container']))
        for container in row.get('containers', ()):
            file = container['filePath']
            if file in analysis['files'] and 'source' in analysis['files'][file]:
                fixed[file].update(_container_lines(analysis['files'][file]['source'], container, analysis['language']))
            if container['kind'] != 'namespace':
                selected_suites.add((file, container['name']))
                if 'endLine' in container:
                    selected_container_ranges.append((file, container['startLine'], container['endLine']))
        for span in row.get('fixture_spans', ()):
            file = span['filePath']
            if file in analysis['files'] and 'source' in analysis['files'][file]:
                fixed[file].update(_line_span(span))
                for unit in analysis['units']:
                    if (unit['kind'] != 'test' and unit['filePath'] == file
                            and span['startLine'] <= unit['startLine'] <= unit['endLine'] <= span['endLine']):
                        hooks.add(unit_identity(unit))
    for unit in analysis['units']:
        identity = unit['node'].get('testIdentity')
        if not isinstance(identity, dict) or identity.get('role') != 'hook':
            continue
        suite = identity.get('suite')
        in_container = any(
            unit['filePath'] == f and s <= unit['startLine'] <= e
            for f, s, e in selected_container_ranges
        )
        if (suite is None and unit['filePath'] in selected_files) or in_container or (
                suite is not None and (unit['filePath'], suite) in selected_suites):
            hooks.add(unit_identity(unit))
    # 文件内的用例已全部进入本轮时，整文件直接纳入固定范围原样保留，避免裁剪丢失通配导入或静态代码。
    file_cases = defaultdict(list)
    for row in analysis['cases']:
        file_cases[row['case']['filePath']].append(row['case'])
    for file, all_cases in sorted(file_cases.items()):
        if all(case in cases for case in all_cases):
            fixed[file].update(range(1, len(analysis['files'][file]['source'].splitlines()) + 1))
    return fixed, hooks


def prepare_round(
    batches: dict[int, list[dict]], batch_no: int, previous_files: dict[str, str],
    analysis: dict, graph: CodeGraph,
) -> dict:
    """准备累计用例、原文和验收规则。"""
    cases = [ref for index, refs in batches.items() if index <= batch_no for ref in refs]
    paths = [name for name, record in analysis['files'].items() if 'source' in record]
    files = prompt_files(analysis, paths)
    selected_rows = [row for row in analysis['cases'] if row['case'] in cases]
    fixed, hooks = _collect_fixed_anchors(analysis, cases, selected_rows)

    needed, declarations = required_scopes(analysis, cases, graph, extra_units=hooks)
    if any(row['case'] not in cases and unit_identity(row['unit']) in needed for row in analysis['cases']):
        raise ValueError('本轮累计测试调用后批用例，当前分批无法组装')
    required = [unit_reference(unit) for unit in analysis['units'] if unit_identity(unit) in needed]
    for unit in required:
        fixed[unit['filePath']].update(_line_span(unit))
    for declaration in declarations:
        fixed[declaration['filePath']].update(_line_span(declaration))
    for row in analysis['cases']:
        unit = row['unit']
        if row['case'] not in cases and fixed.get(unit['filePath'], set()) & _line_span(unit):
            raise ValueError(f"必保范围与后批用例重叠：{row['case']}")

    # 同文件非函数声明统一在 render_ranges 渲染后按实际保留代码补回。
    declaration_candidates = file_declarations(analysis, graph)
    blocked_lines = _future_case_lines(analysis, cases)
    excluded_ranges = {name: _line_ranges(lines) for name, lines in sorted(blocked_lines.items()) if lines}
    # 提示词标注行号并遮蔽未来用例，模型返回的范围仍定位到原文件。
    for file in files:
        file['source'] = _format_numbered_source(
            file['source'], blocked_lines.get(file['filePath'], set()),
        )
    return {
        'context': {'language': analysis['language'], 'cases': cases,
                    'previous_files': deepcopy(previous_files), 'new_cases': batches[batch_no],
                    'files': files},
        'constraints': {'language': analysis['language'], 'cases': cases,
                        'required_units': required,
                        'required_declarations': declarations,
                        'fixed_lines': {name: sorted(lines) for name, lines in sorted(fixed.items())},
                        'excluded_line_ranges': excluded_ranges,
                        'target_layout': list(analysis['snapshot']['roots'])},
        'file_declarations': declaration_candidates,
        'blocked_lines': blocked_lines,
    }
