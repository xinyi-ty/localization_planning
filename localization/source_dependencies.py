"""从上游 getFileImports 与 getFileSymbols 追踪依赖和原文范围。"""
from collections import defaultdict, deque
from collections.abc import Callable
from pathlib import PurePosixPath
import re

from .codegraph import index_identity
from .file_context import code_text


def _external_entry(file: str, entry: dict) -> dict:
    return {
        'name': entry['moduleSpecifier'],
        'import': entry['source'].strip(),
        'filePath': file,
        'startLine': entry['startLine'],
    }


def _resolution_targets(resolution: dict) -> list[str]:
    if 'targetFilePaths' in resolution:
        return list(resolution['targetFilePaths'])
    target = resolution.get('targetFilePath')
    return [target] if target else []


def collect_file_dependencies(
    spans: list[dict],
    unit_name: str,
    language: str,
    nodes: list[dict],
    identifiers: set[str],
    function_references: set[str],
    *,
    owning_unit: Callable[[dict], dict],
    dependency_files: Callable[[str], set[str]],
    file_imports: Callable[[str], list[dict]],
) -> tuple[dict, dict, list[dict]]:
    """结合上游 getDependencies 与 getFileImports 收集跨文件依赖和导入行。"""
    candidates, dependency_ranges, external = {}, {}, []
    for span in spans:
        file = span['filePath']
        files = set(dependency_files(file))
        files.add(file)
        for entry in file_imports(file):
            dependency_ranges[(file, entry['startLine'], entry['endLine'])] = {
                'filePath': file,
                'name': unit_name,
                'startLine': entry['startLine'],
                'endLine': entry['endLine'],
            }
            resolution = entry['resolution']
            if resolution['kind'] == 'project':
                files.update(_resolution_targets(resolution))
            elif resolution['kind'] == 'external':
                external.append(_external_entry(file, entry))

        matches_by_name = defaultdict(dict)
        for node in nodes:
            if node['filePath'] not in files:
                continue
            target = owning_unit(node)
            # 类成员调用必须关联其所属类型；独立函数按实际引用名称筛选。
            same_unit = index_identity(target) == index_identity(node)
            if ((not same_unit and target['name'] in identifiers)
                    or (same_unit and node['name'] in function_references)):
                matches_by_name[target['name']][index_identity(target)] = target
        for matches in matches_by_name.values():
            if len(matches) == 1:
                candidates.update(matches)
    return candidates, dependency_ranges, external


def _python_references(text: str) -> set[str]:
    masked = code_text(text, 'Python')
    return set(re.findall(r'(?<![\w.])[^\W\d]\w*(?:\.[^\W\d]\w*)*', masked))


def _slice_lines(file_source: str, start: int, end: int) -> str:
    return '\n'.join(file_source.splitlines()[start - 1:end])


def _package_init_for_specifier(file: str, specifier: str, project_files: set[str]) -> str | None:
    """当模块说明符指向包本身（如 from . import x）时返回其 __init__.py 路径。"""
    if not specifier or specifier == '__future__':
        return None
    relative = len(specifier) - len(specifier.lstrip('.'))
    subpath = specifier.lstrip('.').replace('.', '/')
    if relative:
        parents = PurePosixPath(file).parents
        if relative > len(parents):
            return None
        base = parents[relative - 1]
        candidate = ((base / subpath) if subpath else base) / '__init__.py'
        path = candidate.as_posix()
        return path if path in project_files else None
    candidate = (PurePosixPath(subpath) / '__init__.py').as_posix()
    if candidate in project_files:
        return candidate
    matches = [name for name in project_files if name.endswith('/' + candidate)]
    return matches[0] if len(matches) == 1 else None


def collect_python_dependencies(
    spans: list[dict],
    unit_name: str,
    project_files: list[str],
    *,
    source: Callable[[str], str],
    file_imports: Callable[[str], list[dict]],
    file_symbols: Callable[[str], dict],
) -> tuple[dict, dict, list[dict]]:
    """基于上游 getFileImports 和 getFileSymbols 追踪模块绑定、条件定义与包初始化语句。"""
    candidates, ranges, external = {}, {}, []
    external_seen: set[tuple[str, int]] = set()
    project_file_set = set(project_files)
    pending = deque(
        (span['filePath'], _python_references(_slice_lines(source(span['filePath']), span['startLine'], span['endLine'])))
        for span in spans
    )
    seen = defaultdict(set)

    def keep(file: str, first: int, last: int) -> None:
        ranges[(file, first, last)] = {
            'filePath': file, 'name': unit_name, 'startLine': first, 'endLine': last,
        }

    while pending:
        file, references = pending.popleft()
        new_file = file not in seen
        references = references - seen[file]
        if not (new_file or references):
            continue
        seen[file].update(references)
        if new_file:
            for parent in PurePosixPath(file).parents:
                initializer = (parent / '__init__.py').as_posix()
                if parent != PurePosixPath('.') and initializer != file and initializer in project_file_set:
                    pending.append((initializer, set()))

        by_name = defaultdict(set)
        for reference in references:
            by_name[reference.split('.')[0]].add(reference)

        for entry in file_imports(file):
            specifier = entry['moduleSpecifier']
            kept_entry = False
            for binding in entry['bindings']:
                local = binding['localName']
                if specifier != '__future__' and local not in by_name:
                    continue
                if not kept_entry:
                    keep(file, entry['startLine'], entry['endLine'])
                    kept_entry = True
                resolution = binding.get('resolution') or entry['resolution']
                if resolution['kind'] == 'external':
                    if (file, entry['startLine']) not in external_seen and specifier != '__future__':
                        external_seen.add((file, entry['startLine']))
                        external.append(_external_entry(file, entry))
                    continue
                if resolution['kind'] != 'project':
                    continue
                targets = _resolution_targets(resolution)
                pkg_init = _package_init_for_specifier(file, specifier, project_file_set)
                if pkg_init and pkg_init not in targets and not binding['isWildcard']:
                    # 如 from . import alias 需经过包 __init__.py 的再导出绑定。
                    pending.append((pkg_init, {binding['importedName'] or local}))
                for target in targets:
                    if binding['isWildcard'] or not binding['importedName']:
                        requested = set()
                    elif specifier == binding['importedName']:
                        prefix = local if local != binding['importedName'].split('.')[0] else binding['importedName']
                        requested = {ref[len(prefix) + 1:] for ref in by_name.get(local, ()) if ref.startswith(prefix + '.')}
                    else:
                        imported = binding['importedName']
                        requested = {imported + ref[len(local):] for ref in by_name.get(local, ())}
                    pending.append((target, requested))

        symbols_info = file_symbols(file)
        symbols = symbols_info['symbols']
        blocks = symbols_info['topLevelBlocks']
        file_source = source(file)
        guarded_blocks = [b for b in blocks if b['kind'] == 'if_statement']

        for sym in symbols:
            if sym.get('container') is not None or sym['kind'] not in {'function', 'class'}:
                continue
            if any(b['startLine'] < sym['startLine'] <= sym['endLine'] <= b['endLine'] for b in guarded_blocks):
                continue
            if sym['key']['name'] in by_name:
                candidates[index_identity(sym['key'])] = sym['key']

        for block in blocks:
            first, last = block['startLine'], block['endLine']
            nested_names = {
                sym['key']['name'] for sym in symbols
                if first <= sym['startLine'] <= sym['endLine'] <= last
            }
            bound = bool((set(block['definedNames']) | nested_names) & by_name.keys())
            initializes_package = (
                new_file and PurePosixPath(file).name == '__init__.py'
                and not block['definedNames'] and not nested_names
            )
            if bound or initializes_package:
                keep(file, first, last)
                pending.append((file, _python_references(_slice_lines(file_source, first, last))))

    return candidates, ranges, external
