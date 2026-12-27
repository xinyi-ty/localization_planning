"""In-place line-range rendering of public tests with cross-language import handling."""
from collections import Counter
import re
import symtable

from .assembly_constraints import _expand_safe_declarations
from .file_context import code_text


def _render_python_import(entry: dict, lines: list[str], needed: list[dict]) -> str:
    """Reconstruct a single-line Python import from structured getFileImports metadata."""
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
        if b['localName'] == b['importedName'].split('.')[0]
        else f"{b['importedName']} as {b['localName']}"
        for b in needed
    ]
    return f"import {', '.join(items)}{ending}"


def render_ranges(
    selection: dict, analysis: dict, fixed_lines: dict[str, list[int]],
    *, declarations: dict[str, list[dict]] | None = None,
    blocked_lines: dict[str, set[int]] | None = None,
) -> dict[str, str]:
    """Merge confirmed fixed lines with model-selected ranges and render in source order."""
    originals = {name: row['source'] for name, row in analysis['files'].items() if 'source' in row}
    if not isinstance(selection, dict) or not selection.keys() <= originals.keys() or not (selection or fixed_lines):
        raise ValueError('Assembly range selection is empty or contains unknown file paths')
    files = {}
    for name in sorted(selection.keys() | fixed_lines.keys()):
        spans = selection.get(name, [])
        if not isinstance(spans, list) or (name in selection and not spans):
            raise ValueError(f'Line ranges for {name} must be a non-empty list')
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
                raise ValueError(f'Each range for {name} must be a two-element list [startLine, endLine]')
            first, last = span
            if type(first) is not int or type(last) is not int or not end < first <= last <= len(lines):
                raise ValueError(
                    f'Range {first}-{last} for {name} is out of bounds, overlapping, or out of order'
                )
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
            for line_no in _required_import_lines(file_imports, candidate, analysis['language']):
                if line_no not in file_blocked:
                    chunks[line_no] = lines[line_no - 1]
        if analysis['language'] == 'Python':
            _restore_python_imports(originals[name], chunks, name, file_imports)
        files[name] = ''.join(chunks[n] for n in sorted(chunks))
    return files


def _required_import_lines(file_imports: list[dict] | tuple[dict, ...], candidate: str, language: str) -> set[int]:
    """Identify import lines still referenced in candidate code using getFileImports data."""
    if language not in {'Rust', 'Java', 'C#', 'C++'}:
        return set()
    bindings: dict[str, list[tuple[int, ...]]] = {}
    wildcards: set[int] = set()
    for entry in file_imports:
        first, last = entry['startLine'], entry['endLine']
        span = tuple(range(first, last + 1))
        # Retain full lines conservatively when upstream supplies no bindings (e.g., using/include/wildcard).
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
    """Collect referenced names from Python symtable."""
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
    """Keep __future__ imports and prune or restore top-level Python imports via getFileImports."""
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
            # Drop partial multi-line imports before calling symtable to avoid syntax errors.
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
            ambiguous.update(b['localName'] for b in entry['bindings'])
    references.difference_update(ambiguous)

    occurrences = Counter(
        b['localName']
        for entry, _, _ in imports
        for b in entry['bindings']
    )
    available = {name for name in references if occurrences[name] == 1 and not scope.lookup(name).is_assigned()}
    for entry, in_chunks, all_in_chunks in imports:
        span = range(entry['startLine'], entry['endLine'] + 1)
        needed = [b for b in entry['bindings'] if b['localName'] in available]
        if in_chunks:
            if any(occurrences[b['localName']] == 1 for b in entry['bindings']):
                if len(needed) == len(entry['bindings']) and all_in_chunks:
                    continue
                for n in span:
                    chunks.pop(n, None)
                if needed:
                    chunks[entry['startLine']] = _render_python_import(entry, lines, needed)
        elif needed:
            chunks[entry['startLine']] = _render_python_import(entry, lines, needed)
