"""Public-test case discovery, source spans, and on-demand call-graph collection."""

import os
from collections import defaultdict
from collections.abc import Iterable
from pathlib import Path

from .codegraph import CodeGraph, SymbolIdentity, index_key, rebase_key, symbol_identity, symbol_key
from .config import SDK_LANGUAGES, public_directories
from .config import language as normalize_language
from .file_context import SourceText, create_snapshot, snapshot_roots

# Instantiation and reference edges point to type declarations absent from getAllFunctions.
DECLARATION_RELATIONS = ("instantiates", "references")


EXTENSIONS = {
    "python": (".py", ".pyi"),
    "java": (".java",),
    "csharp": (".cs",),
    "cpp": (".c", ".cpp", ".cc", ".cxx", ".h", ".hpp", ".hh", ".hxx"),
    "rust": (".rs",),
}


def reference_identity(ref: dict) -> SymbolIdentity:
    if not isinstance(ref, dict) or set(ref) != {"filePath", "name", "startLine"}:
        raise ValueError("Test reference must contain filePath, name, and startLine")
    return symbol_identity(ref)


def unit_reference(unit: dict) -> dict:
    return {key: unit[key] for key in ("filePath", "startLine", "endLine", "startByte", "endByte")}


def unit_identity(unit: dict) -> tuple[str, int, int]:
    return unit["filePath"], unit["startByte"], unit["endByte"]


def is_test(node: dict) -> bool:
    """Identify test cases using upstream testIdentity metadata."""
    identity = node.get("testIdentity")
    return isinstance(identity, dict) and identity.get("role") == "case"


def _collect_test_nodes(directories, root, files, language, graph):
    """Verify upstream file contents and collect test cases, containers, imports, and helpers."""
    units, rows, file_imports = [], [], {}
    for directory in directories:
        prefix = directory.relative_to(root)
        graph.prepare(directory, SDK_LANGUAGES[language])
        nodes = graph.functions(directory)
        for file, record in files.items():
            if "source" not in record or not Path(file).is_relative_to(prefix):
                continue
            relative = Path(file).relative_to(prefix).as_posix()
            content = graph.content(directory, file=relative)
            if content["source"].lstrip("\ufeff") != record["source"].lstrip("\ufeff"):
                raise ValueError("SOURCE_CHANGED: upstream content disagrees with public-test snapshot")
            file_imports[file] = graph.file_imports(directory, relative)["imports"]
        for node in nodes:
            file = (prefix / node["filePath"]).as_posix()
            if file not in files or "source" not in files[file]:
                continue
            source = files[file]["source"]
            lines = source.splitlines(keepends=True)
            span = node["spans"][0]
            first = span["startLine"] - 1
            last = span["endLine"]
            if first < 0 or last > len(lines) or first >= last:
                raise ValueError("Upstream test node line range is out of bounds")
            start = len("".join(lines[:first]).encode(files[file]["encoding"]))
            end = len("".join(lines[:last]).encode(files[file]["encoding"]))
            text = "".join(lines[first:last])
            test = is_test(node)
            unit = {
                "filePath": file,
                "startByte": start,
                "endByte": end,
                "startLine": first + 1,
                "endLine": last,
                "source": text,
                "kind": "test" if test else "helper",
                "name": node["name"],
                "node": node,
            }
            units.append(unit)
            if test:
                located = graph.location(directory, node)
                # Public outputs use project-relative paths; queries keep index-local nodes.
                ref = rebase_key(node, directory, root)
                container = located.get("container")
                scope = ""
                if container:
                    parent = graph.content(directory, node=container)["node"]
                    scope = parent.get("qualifiedName", container["name"])
                containers = []
                for item in located["containers"]:
                    if item["filePath"] != node["filePath"]:
                        continue
                    entry = {**rebase_key(item, directory, root), "kind": item["kind"]}
                    if "endLine" in item:
                        entry["endLine"] = item["endLine"]
                    if language == "Python" and item["kind"] == "class":
                        entry["declarationStartLine"] = graph.content(directory, node=item)["spans"][0]["startLine"]
                    containers.append(entry)
                fixture_spans = []
                fixture = located.get("fixture")
                if fixture:
                    for fspan in graph.content(directory, node=fixture)["spans"]:
                        rebased_file = (prefix / fspan["filePath"]).as_posix()
                        if rebased_file in files and "source" in files[rebased_file]:
                            fixture_spans.append(
                                {
                                    "filePath": rebased_file,
                                    "startLine": fspan["startLine"],
                                    "endLine": fspan["endLine"],
                                }
                            )
                rows.append(
                    {
                        "case": ref,
                        "unit": unit_reference(unit),
                        "container": scope,
                        "containers": containers,
                        "fixture_spans": fixture_spans,
                        "testIdentity": node.get("testIdentity"),
                    }
                )
    if not rows:
        raise ValueError("No public test cases recognized by upstream indexing")
    seen = set()
    for row in rows:
        identity = reference_identity(row["case"])
        if identity in seen:
            raise ValueError(f"Ambiguous 3-tuple key for public test case: {row['case']}")
        seen.add(identity)
    return units, rows, file_imports


def analyze_tests(
    test_directories: str | Path | Iterable[str | Path],
    language: str,
    graph: CodeGraph,
) -> dict:
    """Analyze public-test cases, source units, and file contents over a single snapshot."""
    name = normalize_language(language)
    directories = [test_directories] if isinstance(test_directories, (str, Path)) else list(test_directories)
    directories = list(dict.fromkeys(Path(p).resolve(strict=True) for p in directories))
    if not directories or any(not p.is_dir() for p in directories):
        raise ValueError("At least one existing public-test directory is required")
    if any(a != b and a.is_relative_to(b) for a in directories for b in directories):
        raise ValueError("Test directories must not be nested inside one another")
    root = Path(os.path.commonpath(directories))
    if root in directories:
        root = root.parent
    root = next((p for p in [root, *root.parents] if p.name == "target_project"), root)

    extensions = EXTENSIONS[SDK_LANGUAGES[name]]
    snapshot = create_snapshot(root, directories)
    files = {}
    for relative_path in snapshot["files"]:
        if relative_path.endswith(extensions):
            source = SourceText((root / relative_path).read_bytes(), name == "Python")
            files[relative_path] = {"source": source.text, "encoding": source.encoding}
        else:
            files[relative_path] = {"resource": True}

    units, rows, file_imports = _collect_test_nodes(directories, root, files, name, graph)
    return {
        "language": name,
        "cases": rows,
        "units": units,
        "files": files,
        "imports": file_imports,
        "snapshot": snapshot,
    }


def indexed_test_key(graph: CodeGraph, project: Path, case: dict) -> tuple[Path, dict]:
    """Recover the index-local key corresponding to a public test case reference."""
    origin = next(
        (root for root in public_directories(project) if (project / case["filePath"]).is_relative_to(root)), None
    )
    if origin is None:
        raise ValueError(f"Test case is outside public-test directories: {case}")
    key = rebase_key(case, project, origin)
    matches = [row for row in graph.function_keys(origin) if symbol_key(row) == key]
    if len(matches) != 1:
        raise ValueError(f"Public test key did not match a unique indexed node: {case}, matches={matches}")
    return origin, matches[0]


def test_label(row: dict) -> str:
    identity = row.get("testIdentity")
    return identity["displayName"] if identity else row["case"]["name"]


def call_evidence(node: dict, response: dict) -> list[dict]:
    """Record resolved decorator and instantiation relations for review prompts."""
    return [
        {"kind": kind, "source": symbol_key(node), "target": symbol_key(target)}
        for kind, field in (("decorates", "decorators"), ("instantiates", "instantiates"))
        for target in response[field]
    ]


def _test_calls(analysis, graph):
    """Collect intra-test call dependencies and type-declaration evidence."""
    snapshot = analysis["snapshot"]
    root = Path(snapshot["root"])
    calls, evidence, targets = defaultdict(set), {}, defaultdict(list)
    for directory in snapshot_roots(snapshot):
        prefix = directory.relative_to(root)
        units = {
            unit["node"]["id"]: unit for unit in analysis["units"] if Path(unit["filePath"]).is_relative_to(prefix)
        }
        for unit in units.values():
            response = graph.callees(directory, unit["node"])
            identity = unit_identity(unit)
            for relation in call_evidence(unit["node"], response):
                for end in ("source", "target"):
                    key = relation[end]
                    key["filePath"] = (prefix / key["filePath"]).as_posix()
                evidence.setdefault(identity, []).append(relation)
            # Keep index-local keys for getContent alongside project-relative paths for filtering.
            for field in DECLARATION_RELATIONS:
                for item in response[field]:
                    targets[identity].append((directory, item, (prefix / item["filePath"]).as_posix()))
            for edge in response["edges"]:
                target = units.get(edge["target"])
                if (
                    edge["source"] == unit["node"]["id"]
                    and target
                    and (edge["kind"] == "calls" or (edge["kind"] == "decorates" and target["kind"] == "helper"))
                ):
                    calls[identity].add(unit_identity(target))
    return dict(calls), evidence, dict(targets)


def unit_evidence(analysis: dict, selected: Iterable[tuple[str, int, int]]) -> list[dict]:
    return [row for unit in sorted(selected) for row in analysis["call_evidence"].get(unit, ())]


def required_units(
    analysis: dict,
    cases: list[dict],
    graph: CodeGraph,
    *,
    extra_units: set[tuple[str, int, int]] | None = None,
) -> set[tuple[str, int, int]]:
    """Query test call graphs on demand and collect transitively required units."""
    if "calls" not in analysis:
        analysis["calls"], analysis["call_evidence"], analysis["relation_targets"] = _test_calls(analysis, graph)
    selected = {unit_identity(row["unit"]) for row in analysis["cases"] if row["case"] in cases}
    if extra_units:
        selected.update(extra_units)
    pending = list(selected)
    while pending:
        for target in analysis["calls"].get(pending.pop(), ()):
            if target not in selected:
                selected.add(target)
                pending.append(target)
    return selected


def _declaration_scopes(
    analysis: dict,
    selected: set[tuple[str, int, int]],
    graph: CodeGraph,
) -> tuple[list[dict], set[tuple[str, int, int]]]:
    """Resolve instantiated/referenced type declarations to spans and member units."""
    root = Path(analysis["snapshot"]["root"])
    sources = {name for name, row in analysis["files"].items() if "source" in row}
    indexed = {(unit["filePath"], unit["name"], unit["startLine"]) for unit in analysis["units"]}
    declarations, members = {}, set()
    for identity in sorted(selected):
        for directory, item, file in analysis["relation_targets"].get(identity, ()):
            key = symbol_key(item)
            # External types and already-indexed function units do not need declaration retention.
            if file not in sources or (file, key["name"], key["startLine"]) in indexed:
                continue
            content = graph.content(directory, node=index_key(item))
            prefix = directory.relative_to(root)
            node = content["node"]
            for span in content["spans"]:
                path = (prefix / span["filePath"]).as_posix()
                if path not in sources:
                    continue
                first, last = span["startLine"], span["endLine"]
                declarations.setdefault(
                    (path, first, last),
                    {
                        "filePath": path,
                        "startLine": first,
                        "endLine": last,
                        "name": key["name"],
                        "kind": node.get("kind", ""),
                        "qualifiedName": node.get("qualifiedName", key["name"]),
                    },
                )
                for unit in analysis["units"]:
                    if unit["filePath"] == path and first <= unit["startLine"] and unit["endLine"] <= last:
                        members.add(unit_identity(unit))
    return [declarations[name] for name in sorted(declarations)], members


def required_scopes(
    analysis: dict,
    cases: list[dict],
    graph: CodeGraph,
    *,
    extra_units: set[tuple[str, int, int]] | None = None,
) -> tuple[set[tuple[str, int, int]], list[dict]]:
    """Expand required function units to include referenced type declarations and their members."""
    extra = set(extra_units or ())
    selected = set(required_units(analysis, cases, graph, extra_units=extra))
    while True:
        declarations, members = _declaration_scopes(analysis, selected, graph)
        if members <= selected:
            return selected, declarations
        extra |= members - selected
        selected = set(required_units(analysis, cases, graph, extra_units=extra))
