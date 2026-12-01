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
                            import_bindings, binding_name, required_units, test_label)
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


def _owner_lines(source: str, first: int, last: int, language: str) -> set[int]:
    """用上游类型范围确认类壳，只选边界和所属命名空间行。"""
    masked = code_text(source, language)
    lines = masked.splitlines(keepends=True)
    if not 1 <= first < last <= len(lines):
        return set()
    start = sum(map(len, lines[:first - 1]))
    end = start + sum(map(len, lines[first - 1:last]))
    opening = masked.find('{', start, end)
    closing = masked.rfind('}', start, end)
    if not start <= opening < closing or lines[last - 1].strip() != '}':
        return set()

    # 屏蔽字符串和注释后，用括号配对核实上游类型边界。
    stack, pairs = [], {}
    for brace in re.finditer(r'[{}]', masked):
        if brace[0] == '{':
            stack.append(brace.start())
        elif stack:
            pairs[stack.pop()] = brace.start()
    if pairs.get(opening) != closing:
        return set()

    selected = set(range(first, masked.count('\n', 0, opening) + 2)) | {last}
    if language == 'Java':
        package = re.search(r'^[ \t]*package\s+[\w.]+[ \t]*;', masked[:start], re.MULTILINE)
        if package:
            selected.update(range(masked.count('\n', 0, package.start()) + 1,
                                  masked.count('\n', 0, package.end()) + 2))
    else:
        namespaces = re.finditer(r'^[ \t]*namespace\s+[\w.]+\s*([;{])', masked[:start], re.MULTILINE)
        for namespace in namespaces:
            close = pairs.get(namespace.start(1), -1)
            if namespace[1] == ';' or close > closing:
                selected.update(range(masked.count('\n', 0, namespace.start()) + 1,
                                      masked.count('\n', 0, namespace.end()) + 2))
                if close > closing:
                    selected.add(masked.count('\n', 0, close) + 1)
    return selected


def _python_class_context(source: str, file: str, owners: set[int]) -> tuple[set[int], set[int]]:
    """查找上游确认的测试类及其外层类声明，并定位由 pytest 隐式调用的类内钩子。"""
    headers, hooks = set(), set()
    scopes = [(symtable.symtable(source, file, 'exec'), ())]
    classes = {}
    decorator_start = None
    for tokens in python_statements(source):
        line = tokens[0].start[0]
        if tokens[0].string == '@':
            if decorator_start is None:
                decorator_start = line
            continue
        if tokens[0].string == 'class':
            classes[line] = (decorator_start or line, tokens[-1].end[0])
        decorator_start = None
    while scopes:
        parent, enclosing = scopes.pop()
        for child in parent.get_children():
            if child.get_type() != 'class':
                continue
            line = child.get_lineno()
            chain = (*enclosing, line)
            scopes.append((child, chain))
            first, _ = classes[line]
            if not any(first <= owner <= line for owner in owners):
                continue
            for declaration in chain:
                begin, end = classes[declaration]
                headers.update(range(begin, end + 1))
            hooks.update(method.get_lineno() for method in child.get_children()
                         if method.get_type() == 'function' and method.get_name() in
                         {'setup_method', 'teardown_method', 'setup_class', 'teardown_class'})
    return headers, hooks


def prepare_round(
    batches: dict[int, list[dict]], batch_no: int, previous_files: dict[str, str],
    analysis: dict, graph: CodeGraph,
) -> dict:
    """准备累计用例、原文和验收规则。"""
    cases = [ref for index, refs in batches.items() if index <= batch_no for ref in refs]
    paths = [name for name, record in analysis['files'].items() if 'source' in record]
    files = prompt_files(analysis, paths)
    owner_ranges = defaultdict(set)
    for row in analysis['cases']:
        if row['case'] in cases and row.get('owner_range'):
            owner_ranges[row['case']['filePath']].add(tuple(row['owner_range']))
    fixed = defaultdict(set)
    hooks = set()
    for file, ranges in sorted(owner_ranges.items()):
        source = analysis['files'][file]['source']
        if analysis['language'] == 'Python':
            headers, hook_lines = _python_class_context(source, file, {first for first, _ in ranges})
            fixed[file].update(headers)
            hooks.update(unit_identity(unit) for unit in analysis['units']
                         if unit['filePath'] == file and unit['node']['startLine'] in hook_lines)
        else:
            for first, last in sorted(ranges):
                fixed[file].update(_owner_lines(source, first, last, analysis['language']))
    needed = required_units(analysis, cases, graph, extra_units=hooks)
    if any(row['case'] not in cases and unit_identity(row['unit']) in needed for row in analysis['cases']):
        raise ValueError('本轮累计测试调用后批用例，当前分批无法组装')
    required = [unit_reference(unit) for unit in analysis['units'] if unit_identity(unit) in needed]
    for unit in required:
        fixed[unit['filePath']].update(range(unit['startLine'], unit['endLine'] + 1))
    for row in analysis['cases']:
        unit = row['unit']
        if row['case'] not in cases and fixed.get(unit['filePath'], set()).intersection(
                range(unit['startLine'], unit['endLine'] + 1)):
            raise ValueError(f"必保范围与后批用例重叠：{row['case']}")
    # 文件内的用例已全部进入本轮时，整文件直接纳入固定范围原样保留，避免裁剪丢失通配导入或静态代码。
    file_cases = defaultdict(list)
    for row in analysis['cases']:
        file_cases[row['case']['filePath']].append(row['case'])
    for file, all_cases in sorted(file_cases.items()):
        if all(case in cases for case in all_cases):
            fixed[file].update(range(1, len(analysis['files'][file]['source'].splitlines()) + 1))
    # 提示词标注行号，模型返回的范围可以定位到原文件。
    for file in files:
        file['source'] = '\n'.join(f'{i}: {line}' for i, line in enumerate(file['source'].splitlines(), 1))
    return {
        'context': {'language': analysis['language'], 'cases': cases,
                    'previous_files': deepcopy(previous_files), 'new_cases': batches[batch_no],
                    'files': files},
        'constraints': {'language': analysis['language'], 'cases': cases,
                        'required_units': required,
                        'fixed_lines': {name: sorted(lines) for name, lines in sorted(fixed.items())},
                        'target_layout': list(analysis['snapshot']['roots'])},
    }


def _import_line(line: str, parts: tuple, bindings: set[str]) -> str:
    indent, prefix, original, ending = parts
    kept = [binding for binding in original if binding in bindings]
    return line if kept == original else indent + prefix + ' ' + ', '.join(kept) + ending


def render_ranges(
    selection: dict, analysis: dict, fixed_lines: dict[str, list[int]],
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
        if analysis['language'] in {'Rust', 'Java', 'C#'}:
            candidate = ''.join(chunks[n] for n in sorted(chunks))
            for line_no in _required_import_lines(originals[name], candidate, analysis['language']):
                chunks[line_no] = lines[line_no - 1]
        if analysis['language'] == 'Python':
            try:
                _restore_python_imports(originals[name], chunks, name)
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


def _rust_use_bindings(line: str) -> list[str]:
    """提取 Rust 顶层单路径、分组 use 与 extern crate 导入的本地绑定名。"""
    single = re.fullmatch(
        r'(?:pub(?:\([^)]*\))?\s+)?use[ \t]+(?:::)?(?:\w+::)*(\w+)(?:[ \t]+as[ \t]+(\w+))?[ \t]*;[ \t]*',
        line,
    )
    if single:
        return [single.group(2) or single.group(1)]
    grouped = re.fullmatch(
        r'(?:pub(?:\([^)]*\))?\s+)?use[ \t]+(?:::)?((?:\w+::)+)\{([^;{}]+)\}[ \t]*;[ \t]*',
        line,
    )
    if grouped:
        prefix_tail = grouped.group(1).rstrip(':').rsplit('::', 1)[-1]
        names: list[str] = []
        for part in grouped.group(2).split(','):
            item = part.strip()
            if not item or item == '*' or item.endswith('::*'):
                continue
            target, _, alias = item.partition(' as ')
            target = target.strip()
            if alias.strip():
                names.append(alias.strip())
            elif target == 'self':
                names.append(prefix_tail)
            else:
                names.append(target.rsplit('::', 1)[-1])
        return names
    extern = re.fullmatch(r'extern[ \t]+crate[ \t]+(\w+)(?:[ \t]+as[ \t]+(\w+))?[ \t]*;[ \t]*', line)
    return [extern.group(2) or extern.group(1)] if extern else []


def _is_wildcard_import(line: str, language: str) -> bool:
    if language == 'Java':
        return bool(re.fullmatch(r'import[ \t]+(?:static[ \t]+)?(?:\w+\.)+\*[ \t]*;[ \t]*', line))
    if language == 'Rust':
        return bool(re.fullmatch(
            r'(?:pub(?:\([^)]*\))?\s+)?use[ \t]+(?:::)?(?:\w+::)+(?:\*|\{[^;{}]*\*\})[ \t]*;[ \t]*',
            line,
        ))
    return False


def _required_import_lines(original: str, candidate: str, language: str) -> set[int]:
    """从文件级显式导入和通配导入判断仍在使用的原文行，覆盖 Rust、Java 与 C# 别名导入。"""
    if language not in {'Rust', 'Java', 'C#'}:
        return set()
    bindings: dict[str, list[int]] = {}
    wildcards: set[int] = set()
    preceding = ''
    for line_no, line in enumerate(code_text(original, language).splitlines(), 1):
        names: list[str] = []
        if language == 'Rust' and not preceding.startswith('#['):
            if _is_wildcard_import(line, language):
                wildcards.add(line_no)
            names = _rust_use_bindings(line)
        elif language == 'Java':
            if _is_wildcard_import(line, language):
                wildcards.add(line_no)
            else:
                match = re.fullmatch(r'import[ \t]+(?:static[ \t]+)?(?:\w+\.)+(\w+)[ \t]*;[ \t]*', line)
                if match:
                    names = [match.group(1)]
        elif language == 'C#':
            match = re.fullmatch(r'(?:global[ \t]+)?using[ \t]+(\w+)[ \t]*=[ \t]*[^;]+;[ \t]*', line)
            if match:
                names = [match.group(1)]
        for name in names:
            bindings.setdefault(name, []).append(line_no)
        if line.strip():
            preceding = line.strip()
    referenced = set(re.findall(r'(?<![\w:.])[A-Za-z_]\w*', code_text(candidate, language)))
    required = {lines[0] for name, lines in bindings.items() if name in referenced and len(lines) == 1}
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


def _restore_python_imports(source: str, chunks: dict[int, str], file: str) -> None:
    """按原位补回仍被引用且唯一匹配的顶层单行导入绑定。"""
    candidate = ''.join(chunks[n] for n in sorted(chunks))
    references = _python_references(candidate, file)
    lines = source.splitlines(keepends=True)
    imports, ambiguous = {}, set()
    scope = symtable.symtable(source, file, 'exec')
    for statement in python_statements(source):
        tokens = [token.string for token in statement]
        if 'import' not in tokens or tokens[:2] == ['from', '__future__']:
            continue
        first = statement[0]
        line = first.start[0]
        if first.start[1] == 0 and line == statement[-1].end[0]:
            parts = import_bindings(lines[line - 1])
            if parts:
                imports[line] = parts
                continue
        # 复杂或条件导入可能重新绑定同名符号，交由模型选择。
        ambiguous.update(references if '*' in tokens else tokens)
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


def _future_imports(text):
    if '__future__' not in text:
        return []
    return [tuple(token.string for token in statement) for statement in python_statements(text)
            if [token.string for token in statement[:3]] == ['from', '__future__', 'import']]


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
        if constraints['language'] in {'Rust', 'Java', 'C#'}:
            original_lines = original.splitlines()
            candidate_lines = set(text.splitlines())
            imports = _required_import_lines(original, text, constraints['language'])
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
            # 按逻辑行比对整个编译指令，覆盖带括号的多行导入。
            if _future_imports(original) != _future_imports(text):
                raise ValueError('组装删除或改变了原有编译指令：' + name)
    check_snapshot(analysis['snapshot'])


def _assemble_round(stage: dict, analysis: dict, graph: CodeGraph, number: int) -> dict[str, str]:
    """向模型请求源码范围，仅对候选校验失败发起一次修正。"""
    constraints = stage['constraints']
    payload = {**stage['context'], 'constraints': constraints}
    for attempt in (1, 2):
        response = llm._call_model(build_messages(RANGE_ASSEMBLY_PROMPT, payload))
        if attempt == 2:
            logger.info('第%s轮组装修正回复：%r', number, response)
        try:
            selection = llm.json_response(response)
            files = render_ranges(selection, analysis, constraints['fixed_lines'])
            logger.info('LLM组装完成，用量：%s', response.get('usage'))
            _validate_files(files, constraints, analysis, graph)
        except (ValueError, SyntaxError) as exc:
            if attempt == 2 or response.get('finish_reason') not in (None, 'stop'):
                logger.error('第%s轮原文范围组装未通过：%s。模型回复：%r', number, exc, response)
                raise
            logger.warning('第%s轮原文范围组装未通过校验，交给模型修正一次：%s。原回复：%r', number, exc, response)
            payload['validation_error'] = '\n'.join([str(exc), *getattr(exc, '__notes__', ())])
        else:
            break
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
                check_snapshot(analysis['snapshot'])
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
