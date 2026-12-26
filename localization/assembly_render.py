"""按选定行区间原位渲染公测源码，并补回或裁剪跨语言导入绑定。"""
from collections import Counter
import logging
import re
import symtable

from .assembly_constraints import _expand_safe_declarations
from .file_context import code_text


logger = logging.getLogger(__name__)


def _python_binding_local(entry: dict, binding: dict, lines: list[str]) -> str:
    """修正上游对无别名 `import pkg.sub` 返回末段 `sub` 而非顶层包名 `pkg` 的差异。"""
    first_line = lines[entry['startLine'] - 1].lstrip()
    imported, local = binding['importedName'], binding['localName']
    if (not first_line.startswith('from ')
            and '.' in imported
            and local == imported.split('.')[-1]
            and f' as {local}' not in entry.get('source', '')):
        return imported.split('.')[0]
    return local


def _render_python_import(entry: dict, lines: list[str], needed: list[dict]) -> str:
    """根据上游 getFileImports 结构化字段重构单行合法 Python 导入。"""
    first_line = lines[entry['startLine'] - 1]
    ending = '\r\n' if first_line.endswith('\r\n') else ('\n' if first_line.endswith('\n') else '')
    if first_line.lstrip().startswith('from '):
        items = [
            b['importedName'] if b['importedName'] == b['localName'] else f"{b['importedName']} as {b['localName']}"
            for b in needed
        ]
        return f"from {entry['moduleSpecifier']} import {', '.join(items)}{ending}"
    items = [
        b['importedName']
        if _python_binding_local(entry, b, lines) == b['importedName'].split('.')[0]
        and f" as {b['localName']}" not in entry.get('source', '')
        else f"{b['importedName']} as {b['localName']}"
        for b in needed
    ]
    return f"import {', '.join(items)}{ending}"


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
        file_blocked = (blocked_lines or {}).get(name, set())
        chunks = {n: lines[n - 1] for n in fixed_for_file}
        for span in spans:
            if not isinstance(span, list) or len(span) != 2:
                raise ValueError(f'{name} 的保留范围须为 [起始行, 结束行]')
            first, last = span
            if type(first) is not int or type(last) is not int or not end < first <= last <= len(lines):
                raise ValueError(f'{name} 的保留范围越界、重叠或未按原文顺序排列：{first}–{last}')
            end = last
            chunks.update((n, lines[n - 1]) for n in range(first, last + 1) if n not in file_blocked)
        if not chunks:
            continue
        if declarations and name in declarations:
            extra, _ = _expand_safe_declarations(originals[name], set(chunks), declarations[name],
                                                 analysis['language'], file_blocked)
            chunks.update((n, lines[n - 1]) for n in extra)
        file_imports = analysis.get('imports', {}).get(name, ())
        if analysis['language'] in {'Rust', 'Java', 'C#', 'C++'}:
            candidate = ''.join(chunks[n] for n in sorted(chunks))
            for line_no in _required_import_lines(file_imports, originals[name], candidate, analysis['language']):
                if line_no not in file_blocked:
                    chunks[line_no] = lines[line_no - 1]
        if analysis['language'] == 'Python':
            _restore_python_imports(originals[name], chunks, name, file_imports)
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
    """统一基于上游 getFileImports 保留 __future__，并对单行/多行顶层导入按引用裁剪或重构补回。"""
    lines = source.splitlines(keepends=True)
    imports, other_imports = [], []
    for entry in file_imports:
        span = range(entry['startLine'], entry['endLine'] + 1)
        if entry['moduleSpecifier'] == '__future__':
            for n in span:
                chunks[n] = lines[n - 1]
            continue
        first_line = lines[entry['startLine'] - 1]
        if (first_line.lstrip() == first_line
                and entry['bindings']
                and not any(binding['isWildcard'] for binding in entry['bindings'])):
            in_chunks = any(n in chunks for n in span)
            all_in_chunks = all(n in chunks for n in span)
            # 先移除残缺多行导入，避免 symtable 解析半块括号时抛 IndentationError/SyntaxError。
            if in_chunks and not all_in_chunks:
                for n in span:
                    chunks.pop(n, None)
            imports.append((entry, in_chunks, all_in_chunks))
        else:
            other_imports.append(entry)

    candidate = ''.join(chunks[n] for n in sorted(chunks))
    references = _python_references(candidate, file)
    scope = symtable.symtable(source, file, 'exec')
    ambiguous = set()
    for entry in other_imports:
        if any(binding['isWildcard'] for binding in entry['bindings']):
            ambiguous.update(references)
        else:
            ambiguous.update(_python_binding_local(entry, b, lines) for b in entry['bindings'])
    references.difference_update(ambiguous)

    occurrences = Counter(
        _python_binding_local(entry, b, lines)
        for entry, _, _ in imports
        for b in entry['bindings']
    )
    available = {name for name in references if occurrences[name] == 1 and not scope.lookup(name).is_assigned()}
    for entry, in_chunks, all_in_chunks in imports:
        span = range(entry['startLine'], entry['endLine'] + 1)
        needed = [b for b in entry['bindings'] if _python_binding_local(entry, b, lines) in available]
        if in_chunks:
            if any(occurrences[_python_binding_local(entry, b, lines)] == 1 for b in entry['bindings']):
                if len(needed) == len(entry['bindings']) and all_in_chunks:
                    continue
                for n in span:
                    chunks.pop(n, None)
                if needed:
                    chunks[entry['startLine']] = _render_python_import(entry, lines, needed)
        elif needed:
            chunks[entry['startLine']] = _render_python_import(entry, lines, needed)
