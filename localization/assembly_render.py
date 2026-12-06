"""按选定行区间原位渲染公测源码，并补回或裁剪跨语言导入绑定。"""
from collections import Counter
import logging
import re
import symtable

from .assembly_constraints import _expand_safe_declarations
from .file_context import code_text
from .public_test_analysis import binding_name, import_bindings


logger = logging.getLogger(__name__)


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
