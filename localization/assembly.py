"""通过 LLM 组装累计公测文件，统一校验发布。"""
import shutil
from collections import Counter, defaultdict
from collections.abc import Iterator
from copy import deepcopy
import logging
import os
import re
import symtable
from pathlib import Path
import tempfile

from . import llm
from .codegraph import CodeGraph, GraphError, request_scope
from .file_context import SourceText, check_snapshot, snapshot_roots, prompt_files, python_statements, code_text
from .prompts import RANGE_ASSEMBLY_PROMPT, build_messages
from .public_test_analysis import (analyze_tests, reference_identity, unit_identity, unit_reference,
                            import_bindings, binding_name, required_scopes, test_label)
from .public_test_plan import finalize_batches

logger = logging.getLogger(__name__)


def source_items(text, language):
    """导入按原绑定核验，其他非空行按原文顺序核验。"""
    items = []
    for line in text.splitlines(keepends=True):
        parts = import_bindings(line) if language == 'Python' else None
        if parts:
            indent, prefix, bindings, _ = parts
            items.extend(('import', indent, prefix, binding) for binding in bindings)
        elif line.strip() and line.strip() != 'pass':
            items.append(('source', line.rstrip()))
    return items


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
        span = _line_span(declaration)
        fixed[declaration['filePath']].update(span)
        for row in analysis['cases']:
            unit = row['unit']
            if (row['case'] not in cases and unit['filePath'] == declaration['filePath']
                    and span & _line_span(unit)):
                raise ValueError(f"必保的类型声明 {declaration['qualifiedName']} 与后批用例重叠：{row['case']}")
    for row in analysis['cases']:
        unit = row['unit']
        if row['case'] not in cases and fixed.get(unit['filePath'], set()) & _line_span(unit):
            raise ValueError(f"必保范围与后批用例重叠：{row['case']}")

    # 上游 getCallees 不感知同文件嵌套类型的静态调用，按引用补回并登记为必保声明。
    declaration_candidates = file_declarations(analysis, graph)
    blocked_lines = _future_case_lines(analysis, cases)
    for name in sorted(declaration_candidates):
        original = analysis['files'][name]['source']
        extra, matched = _expand_safe_declarations(
            original, fixed.get(name, set()), declaration_candidates[name],
            analysis['language'], blocked_lines.get(name, set()),
        )
        if extra:
            declarations.extend(matched)
            fixed[name].update(extra)
    # 提示词标注行号，模型返回的范围可以定位到原文件。
    for file in files:
        file['source'] = '\n'.join(f'{i}: {line}' for i, line in enumerate(file['source'].splitlines(), 1))
    return {
        'context': {'language': analysis['language'], 'cases': cases,
                    'previous_files': deepcopy(previous_files), 'new_cases': batches[batch_no],
                    'files': files},
        'constraints': {'language': analysis['language'], 'cases': cases,
                        'required_units': required,
                        'required_declarations': declarations,
                        'fixed_lines': {name: sorted(lines) for name, lines in sorted(fixed.items())},
                        'target_layout': list(analysis['snapshot']['roots'])},
        'file_declarations': declaration_candidates,
        'blocked_lines': blocked_lines,
    }


def _import_line(line: str, parts: tuple, bindings: set[str]) -> str:
    indent, prefix, original, ending = parts
    kept = [binding for binding in original if binding in bindings]
    return line if kept == original else indent + prefix + ' ' + ', '.join(kept) + ending


def render_ranges(
    selection: dict, analysis: dict, fixed_lines: dict[str, list[int]],
    *, declarations: dict[str, list[dict]] | None = None,
    blocked_lines: dict[str, set[int]] | None = None,
) -> dict[str, str]:
    """合并已确认的原文行和模型范围，按原位渲染。"""
    originals = {name: row['source'] for name, row in analysis['files'].items() if 'source' in row}
    if not isinstance(selection, dict) or not selection.keys() <= originals.keys() or not (selection or fixed_lines):
        raise ValueError('组装范围为空或包含未知路径')
    files = {}
    for name in sorted(selection.keys() | fixed_lines.keys()):
        spans = selection.get(name, [])
        if not isinstance(spans, list) or (name in selection and not spans):
            raise ValueError(f'{name} 的保留范围须为非空列表')
        if len(spans) == 2 and all(type(line) is int for line in spans):
            logger.info('组装回复的单区间已转为区间列表：%s %s', name, spans)
            spans = [spans]
        lines = originals[name].splitlines(keepends=True)
        fixed_for_file = fixed_lines.get(name, ())
        if len(fixed_for_file) == len(lines) and set(fixed_for_file) == set(range(1, len(lines) + 1)):
            files[name] = originals[name]
            continue
        end = 0
        chunks = {n: lines[n - 1] for n in fixed_for_file}
        for span in spans:
            if not isinstance(span, list) or len(span) != 2:
                raise ValueError(f'{name} 的保留范围须为 [起始行, 结束行]')
            first, last = span
            if type(first) is not int or type(last) is not int or not end < first <= last <= len(lines):
                raise ValueError(f'{name} 的保留范围越界、重叠或未按原文顺序排列：{first}–{last}')
            end = last
            chunks.update((n, lines[n - 1]) for n in range(first, last + 1))
        if declarations and name in declarations:
            extra, _ = _expand_safe_declarations(originals[name], set(chunks), declarations[name],
                                                 analysis['language'], (blocked_lines or {}).get(name, set()))
            chunks.update((n, lines[n - 1]) for n in extra)
        file_imports = analysis.get('imports', {}).get(name, ())
        if analysis['language'] in {'Rust', 'Java', 'C#', 'C++'}:
            candidate = ''.join(chunks[n] for n in sorted(chunks))
            for line_no in _required_import_lines(file_imports, originals[name], candidate, analysis['language']):
                chunks[line_no] = lines[line_no - 1]
        if analysis['language'] == 'Python':
            try:
                _restore_python_imports(originals[name], chunks, name, file_imports)
            except IndentationError as exc:
                if exc.lineno and 1 <= exc.lineno <= len(chunks):
                    original_line = sorted(chunks)[exc.lineno - 1]
                    for row in analysis.get('cases', ()):
                        unit = row['unit']
                        if (unit['filePath'] == name and unit['startLine'] <= original_line <= unit['endLine']
                                and row.get('owner_range')):
                            exc.add_note(f"{name}:{original_line} 用例 {row['case']['name']} 的所属类 "
                                         f"{row['container']} 声明在原文第 {row['owner_range'][0]} 行")
                            break
                raise
        files[name] = ''.join(chunks[n] for n in sorted(chunks))
    return files


def _required_import_lines(file_imports: list[dict] | tuple[dict, ...], original: str, candidate: str, language: str) -> set[int]:
    """从上游 getFileImports 结构化导入判断仍在使用的原文行。"""
    if language not in {'Rust', 'Java', 'C#', 'C++'}:
        return set()
    source_lines = original.splitlines()
    bindings: dict[str, list[tuple[int, ...]]] = {}
    wildcards: set[int] = set()
    for entry in file_imports:
        first, last = entry['startLine'], entry['endLine']
        if language == 'Rust' and first > 1 and source_lines[first - 2].lstrip().startswith('#['):
            continue
        span = tuple(range(first, last + 1))
        # 上游未给出任何绑定时（C# 命名空间 using、C/C++ include）无法判断引用，保守整行保留。
        if not entry['bindings'] or any(binding['isWildcard'] for binding in entry['bindings']):
            wildcards.update(span)
        for binding in entry['bindings']:
            if not binding['isWildcard']:
                bindings.setdefault(binding['localName'], []).append(span)
    referenced = set(re.findall(r'(?<![\w:.])[A-Za-z_]\w*', code_text(candidate, language)))
    required = {line for name, spans in bindings.items() if name in referenced and len(spans) == 1 for line in spans[0]}
    if referenced:
        required.update(wildcards)
    return required


def _python_references(text, name):
    """保留原有导入仍被引用的校验。"""
    table = symtable.symtable(text, name, 'exec')
    references = {symbol.get_name() for symbol in table.get_symbols() if symbol.is_referenced()}
    scopes = table.get_children()
    while scopes:
        scope = scopes.pop()
        references.update(symbol.get_name() for symbol in scope.get_symbols()
                          if symbol.is_global() and symbol.is_referenced())
        scopes.extend(scope.get_children())
    return references


def _restore_python_imports(
    source: str, chunks: dict[int, str], file: str, file_imports: list[dict] | tuple[dict, ...],
) -> None:
    """利用上游 getFileImports 结构化绑定按原位补回或裁剪顶层单行导入。"""
    candidate = ''.join(chunks[n] for n in sorted(chunks))
    references = _python_references(candidate, file)
    lines = source.splitlines(keepends=True)
    imports, ambiguous = {}, set()
    scope = symtable.symtable(source, file, 'exec')
    for entry in file_imports:
        if entry['moduleSpecifier'] == '__future__':
            continue
        line = entry['startLine']
        text = lines[line - 1]
        if (line == entry['endLine'] and text.lstrip() == text
                and not any(binding['isWildcard'] for binding in entry['bindings'])
                and (parts := import_bindings(text))):
            imports[line] = parts
            continue
        # 复杂、多行、条件或通配导入交由模型与原位快照控制。
        if any(binding['isWildcard'] for binding in entry['bindings']):
            ambiguous.update(references)
        else:
            ambiguous.update(binding['localName'] for binding in entry['bindings'])
    references.difference_update(ambiguous)
    occurrences = Counter(binding_name(binding) for parts in imports.values() for binding in parts[2])
    available = {name for name in references if occurrences[name] == 1 and not scope.lookup(name).is_assigned()}
    for line, parts in imports.items():
        needed = {binding for binding in parts[2] if binding_name(binding) in available}
        if line in chunks:
            if any(occurrences[binding_name(binding)] == 1 for binding in parts[2]):
                if needed:
                    chunks[line] = _import_line(lines[line - 1], parts, needed)
                else:
                    del chunks[line]
        elif needed:
            chunks[line] = _import_line(lines[line - 1], parts, needed)


def _future_bindings(file_imports: list[dict] | tuple[dict, ...]) -> list[tuple]:
    return [
        (entry['source'].strip(), tuple((b['importedName'], b['localName']) for b in entry['bindings']))
        for entry in file_imports
        if entry['moduleSpecifier'] == '__future__'
    ]


def _validate_files(
    files: dict[str, str], constraints: dict, analysis: dict, graph: CodeGraph,
) -> None:
    """通过隔离的上游索引检查用例，按原文核对已识别的定义。"""
    originals = {name: row for name, row in analysis['files'].items() if 'source' in row}
    if not isinstance(files, dict) or not files or not files.keys() <= originals.keys():
        raise ValueError('组装文件为空或包含未知路径')
    if any(not isinstance(text, str) for text in files.values()):
        raise ValueError('组装文件须为完整源码字符串')
    # 校验始终使用新目录，避免同步覆盖原公测索引或使用上一轮节点缓存。
    with tempfile.TemporaryDirectory(prefix='localization-check-') as temporary:
        target = Path(temporary) / 'target_project'
        roots = [target / name for name in constraints['target_layout']]
        for root in roots:
            root.mkdir(parents=True, exist_ok=True)
        for name, text in files.items():
            path = target / name
            path.parent.mkdir(parents=True, exist_ok=True)
            raw = text.encode(originals[name]['encoding'])
            if constraints['language'] == 'Python':
                compile(raw, name, 'exec', dont_inherit=True)
            path.write_bytes(raw)
        observed = analyze_tests(roots, constraints['language'], graph)
    # 生成文件的行号会变化，以所属类型、名称和原文关联原始用例，保留出现次数。
    def case_signature(result, row):
        unit = next(unit for unit in result['units'] if unit_identity(unit) == unit_identity(row['unit']))
        return row['case']['filePath'], row['container'], test_label(row), unit['source'].strip()
    expected = Counter(case_signature(analysis, row) for row in analysis['cases'] if row['case'] in constraints['cases'])
    actual = Counter(case_signature(observed, row) for row in observed['cases'])
    if actual != expected:
        missing = [f'{file} {owner}.{name}' for file, owner, name, _ in (expected - actual).elements()]
        extra = [f'{file} {owner}.{name}' for file, owner, name, _ in (actual - expected).elements()]
        raise ValueError(f'上游复核发现未来用例、遗漏或重复用例：缺失或原文不符 {missing}，额外 {extra}')
    # 按原始定义核对正文，保留辅助代码与当前轮测试的实际实现。
    required = {unit_identity(ref) for ref in constraints['required_units']}
    present = Counter((unit['filePath'], unit['source'].strip()) for unit in observed['units'])
    required_counts = Counter((unit['filePath'], unit['source'].strip()) for unit in analysis['units']
                              if unit_identity(unit) in required)
    if required_counts - present:
        raise ValueError('组装改变或遗漏上游已识别的测试或辅助定义')
    for declaration in constraints.get('required_declarations', ()):
        name = declaration['filePath']
        original_lines = originals[name]['source'].splitlines(keepends=True)
        text = ''.join(original_lines[declaration['startLine'] - 1:declaration['endLine']])
        if text not in files.get(name, ''):
            raise ValueError(
                f"组装遗漏或改动了公测实例化或引用的类型声明：{name} {declaration['qualifiedName']}"
                f"（原文第 {declaration['startLine']}–{declaration['endLine']} 行）")
    original_helpers = Counter((unit['filePath'], unit['source'].strip()) for unit in analysis['units']
                               if unit['kind'] != 'test')
    actual_helpers = Counter((unit['filePath'], unit['source'].strip()) for unit in observed['units']
                             if unit['kind'] != 'test')
    if actual_helpers - original_helpers:
        raise ValueError('组装改变了辅助定义的原始实现')
    for name, text in files.items():
        original = originals[name]['source']
        allowed = iter(source_items(original, constraints['language']))
        for item in source_items(text, constraints['language']):
            if not any(candidate == item for candidate in allowed):
                raise ValueError('组装新增或重排了原文件之外的代码或导入绑定：' + name)
        original_imports = analysis.get('imports', {}).get(name, ())
        if constraints['language'] in {'Rust', 'Java', 'C#', 'C++'}:
            original_lines = original.splitlines()
            candidate_lines = set(text.splitlines())
            imports = _required_import_lines(original_imports, original, text, constraints['language'])
            missing = [f'{i}: {original_lines[i - 1].strip()}'
                       for i in sorted(imports) if original_lines[i - 1] not in candidate_lines]
            if missing:
                raise ValueError(f"组装删除了保留代码仍引用的导入：{name} {', '.join(missing)}")
        if constraints['language'] == 'Python':
            retained = _python_references(text, name)
            before = Counter(item for item in source_items(original, 'Python') if item[0] == 'import')
            after = Counter(item for item in source_items(text, 'Python') if item[0] == 'import')
            missing = sorted(binding_name(item[-1]) for item in before - after if binding_name(item[-1]) in retained)
            if missing:
                raise ValueError(f'组装删除了保留代码仍引用的导入：{name} {missing}')
            observed_imports = observed.get('imports', {}).get(name, ())
            if _future_bindings(original_imports) != _future_bindings(observed_imports):
                raise ValueError('组装删除或改变了原有编译指令：' + name)


def _assemble_round(stage: dict, analysis: dict, graph: CodeGraph, number: int) -> dict[str, str]:
    """向模型请求源码范围，校验未通过时按统一反馈机制重试。"""
    constraints = stage['constraints']
    payload = {**stage['context'], 'constraints': constraints}

    def validate_round(response: dict) -> dict[str, str]:
        selection = llm.json_response(response)
        try:
            files = render_ranges(selection, analysis, constraints['fixed_lines'],
                                  declarations=stage.get('file_declarations'),
                                  blocked_lines=stage.get('blocked_lines'))
            logger.info('LLM组装完成，用量：%s', response.get('usage'))
            _validate_files(files, constraints, analysis, graph)
        except (ValueError, SyntaxError) as exc:
            if isinstance(exc, llm.FeedbackError) or str(exc).startswith('SOURCE_CHANGED'):
                raise
            feedback = llm.FeedbackError(str(exc))
            for note in getattr(exc, '__notes__', ()):
                feedback.add_note(note)
            raise feedback from exc
        return files

    def rebuild_with_error(
        _messages: list[dict[str, str]], _response: dict, exc: llm.FeedbackError, _attempt: int,
    ) -> list[dict[str, str]]:
        updated = {**payload, 'validation_error': '\n'.join([str(exc), *getattr(exc, '__notes__', ())])}
        return build_messages(RANGE_ASSEMBLY_PROMPT, updated)

    files, _ = llm.request_with_feedback(
        build_messages(RANGE_ASSEMBLY_PROMPT, payload),
        validate_round,
        f'第{number}轮原文范围组装',
        max_retries=2,
        build_feedback=rebuild_with_error,
    )
    return files


def _write_round(
    candidate_files: dict[str, str], constraints: dict, analysis: dict, round_dir: Path,
) -> list[str]:
    """写入已通过校验的文件及原始公测资源。"""
    target = Path(round_dir)
    target.mkdir(parents=True, exist_ok=True)
    for name, text in candidate_files.items():
        path = target / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(text.encode(analysis['files'][name]['encoding']))
    root = Path(analysis['snapshot']['root'])
    for name, row in analysis['files'].items():
        if row.get('resource'):
            path = target / name
            path.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(root / name, path)
    names = sorted({ref['filePath'] for ref in constraints['cases']})
    return [str(target / name) for name in names]


def _assembly_output(output: Path, analysis: dict) -> Path:
    """统一校验独立组装与逐批组装的输出目录。"""
    if not output.is_absolute():
        raise ValueError('输出目录须为绝对路径')
    if output.is_symlink():
        raise FileExistsError('不覆盖已有输出目录：' + str(output))
    output = output.resolve()
    roots = snapshot_roots(analysis['snapshot'])
    if any(output.is_relative_to(p) or p.is_relative_to(output) for p in roots):
        raise ValueError('输出目录不能覆盖或位于原测试目录内')
    if output.exists():
        raise FileExistsError('不覆盖已有输出目录：' + str(output))
    output.parent.mkdir(parents=True, exist_ok=True)
    return output


@request_scope
def _write_checked_round(
    batches: dict[int, list[dict]], index: int, previous: dict[str, str],
    analysis: dict, graph: CodeGraph, target: Path,
) -> list[str]:
    """单轮查询、组装、校验和写入。"""
    stage = prepare_round(batches, index, previous, analysis, graph)
    candidate = _assemble_round(stage, analysis, graph, index)
    return _write_round(candidate, stage['constraints'], analysis, target)


def iter_assembled_tests(
    batches: dict[int | str, list[dict]], analysis: dict, graph: CodeGraph,
    *, output_dir: Path,
) -> Iterator[tuple[int, list[str]]]:
    """只在调用方请求下一轮时生成下一套累计公测。"""
    check_snapshot(analysis['snapshot'])
    batches = finalize_batches(batches, analysis, require_all=True)
    output = _assembly_output(output_dir, analysis)
    output.mkdir()
    previous: dict[str, str] = {}
    for index in batches:
        round_dir = output / f'round_{index:03d}'
        try:
            with tempfile.TemporaryDirectory(prefix='.assemble-', dir=output) as temporary:
                staging = Path(temporary) / 'round'
                target = staging / 'target_project'
                paths = _write_checked_round(batches, index, previous, analysis, graph, target)
                previous = {
                    path.relative_to(target).as_posix():
                        SourceText(path.read_bytes(), analysis['language'] == 'Python').text
                    for path in target.rglob('*') if path.is_file()
                    and 'source' in analysis['files'].get(path.relative_to(target).as_posix(), {})
                }
                staging.rename(round_dir)
        except (ValueError, SyntaxError, GraphError, OSError) as exc:
            logger.error('第%s轮组装失败：%s', index, exc)
            exc.add_note(f'第 {index} 轮累计公测组装失败')
            raise
        yield index, [str(round_dir / Path(path).relative_to(staging)) for path in paths]


def assemble_tests(
    batches: dict[int | str, list[dict]], analysis: dict, graph: CodeGraph,
    *, output_dir: str | Path | None = None,
) -> dict[int, list[str]]:
    """独立组装接口在全部轮次验收后统一发布。"""
    output = (
        Path(output_dir) if output_dir is not None
        else Path(tempfile.gettempdir()) / ('localization-rounds-' + os.urandom(8).hex())
    )
    output = _assembly_output(output, analysis)
    with tempfile.TemporaryDirectory(prefix='.assemble-', dir=output.parent) as temporary:
        staging = Path(temporary) / 'result'
        rounds = dict(iter_assembled_tests(batches, analysis, graph, output_dir=staging))
        staging.rename(output)
    return {
        number: [str(output / Path(path).relative_to(staging)) for path in paths]
        for number, paths in rounds.items()
    }
