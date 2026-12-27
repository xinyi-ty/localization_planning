"""Entry resolution, transitive dependency traversal, and source-range extraction."""

import re
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING

from .codegraph import CodeGraph, IndexIdentity, index_identity, index_key, symbol_identity
from .config import SDK_LANGUAGES, files_under
from .file_context import check_snapshot, code_text, create_snapshot
from .source_dependencies import collect_file_dependencies, collect_python_dependencies

if TYPE_CHECKING:
    from .api import Localization


@dataclass
class _SourceLookup:
    """Cache source text and graph lookups within one extraction call."""

    root: Path
    graph: CodeGraph
    contents: dict[IndexIdentity, dict]
    sources: dict[str, str] = field(default_factory=dict)
    imports_by_file: dict[str, list[dict]] = field(default_factory=dict)
    symbols_by_file: dict[str, dict] = field(default_factory=dict)

    def source(self, file: str) -> str:
        if file not in self.sources:
            path = (self.root / file).resolve(strict=True)
            if not path.is_file() or not path.is_relative_to(self.root):
                raise ValueError("Upstream source file escapes repository root: " + file)
            self.sources[file] = path.read_bytes().decode("utf-8-sig")
        return self.sources[file]

    def content(self, key: dict) -> dict:
        identity = index_identity(key)
        if identity not in self.contents:
            self.contents[identity] = self.graph.content(self.root, node=key)
        return self.contents[identity]

    def owning_unit(self, node: dict) -> dict:
        return self.graph.location(self.root, node).get("container") or node

    def file_imports(self, file: str) -> list[dict]:
        if file not in self.imports_by_file:
            self.imports_by_file[file] = self.graph.file_imports(self.root, file)["imports"]
        return self.imports_by_file[file]

    def file_symbols(self, file: str) -> dict:
        if file not in self.symbols_by_file:
            self.symbols_by_file[file] = self.graph.file_symbols(self.root, file)
        return self.symbols_by_file[file]


def analyze_source(root: Path, language: str, graph: CodeGraph) -> dict:
    """Index source functions with their keys, raw source text, and native nodes."""
    snapshot = create_snapshot(root, [root])
    graph.prepare(root, SDK_LANGUAGES[language])
    functions = []
    for node in graph.functions(root):
        content = graph.content(root, node=node)
        functions.append({"key": index_key(node), "node": node, "source": content["source"], "spans": content["spans"]})
    check_snapshot(snapshot)
    return {"root": str(root), "language": language, "functions": functions, "snapshot": snapshot}


def extract_source(service: "Localization", project: dict, functions: list[dict]) -> dict:
    """Resolve entry keys to source spans and collect project/external dependencies."""
    inventory = service._source_analysis(project)
    root = Path(inventory["root"])
    graph, language = service.graph, service.source
    nodes = [row["node"] for row in inventory["functions"]]
    lookup = _SourceLookup(
        root,
        graph,
        {
            index_identity(row["key"]): {"node": row["node"], "source": row["source"], "spans": row["spans"]}
            for row in inventory["functions"]
        },
    )
    project_files = [p.relative_to(root).as_posix() for p in files_under(root)]
    entries = _resolve_entries(functions, nodes, lookup)
    pending, visited = deque((selector, True) for selector in entries), set()
    result = {"entry_units": [], "dependencies": {"project": [], "external": []}}
    entry_ranges, dependency_ranges = {}, {}
    # Every queued item is a confirmed unit; file queries only contribute candidates.
    while pending:
        selector, entry = pending.popleft()
        identity = index_identity(selector)
        if identity in visited:
            continue
        visited.add(identity)
        unit = lookup.content(selector)
        spans = source_ranges(unit, lookup.source)
        destination = entry_ranges if entry else dependency_ranges
        for span in spans:
            key = (span["filePath"], span["startLine"], span["endLine"])
            destination[key] = span
        identifiers = referenced_names(unit["source"], language)
        candidates = _collect_unit_dependencies(
            lookup,
            selector,
            unit,
            spans,
            nodes,
            identifiers,
        )

        if language == "Python":
            file_candidates, file_ranges, external = collect_python_dependencies(
                spans,
                selector["name"],
                project_files,
                source=lookup.source,
                file_imports=lookup.file_imports,
                file_symbols=lookup.file_symbols,
            )
            candidates.update(file_candidates)
        else:
            file_ranges, external = collect_file_dependencies(
                spans,
                selector["name"],
                file_imports=lookup.file_imports,
            )
        dependency_ranges.update(file_ranges)
        result["dependencies"]["external"].extend(external)
        for target in candidates.values():
            node = lookup.content(target)["node"]
            if node["kind"] in {"function", "method", "constructor"}:
                target = lookup.owning_unit(index_key(target))
            pending.append((target, False))

    # Deduplicate overlapping spans, giving entry units precedence over dependencies.
    result["entry_units"] = sorted(entry_ranges.values(), key=lambda r: (r["filePath"], r["startLine"]))
    result["dependencies"]["project"] = sorted(
        [
            span
            for key, span in dependency_ranges.items()
            if not any(
                span["filePath"] == entry["filePath"]
                and entry["startLine"] <= span["startLine"]
                and span["endLine"] <= entry["endLine"]
                for entry in entry_ranges.values()
            )
        ],
        key=lambda r: (r["filePath"], r["startLine"]),
    )
    result["dependencies"]["external"] = list(
        {tuple(row.items()): row for row in result["dependencies"]["external"]}.values()
    )
    return result


def _collect_unit_dependencies(
    lookup: _SourceLookup,
    selector: dict,
    unit: dict,
    spans: list[dict],
    nodes: list[dict],
    identifiers: set[str],
) -> dict[IndexIdentity, dict]:
    """Collect member calls, non-function references, and type relations."""
    candidates = {}
    members = [
        node
        for node in nodes
        if any(
            node["filePath"] == span["filePath"] and span["startLine"] <= node["startLine"] <= span["endLine"]
            for span in spans
        )
    ]
    for member in members:
        response = lookup.graph.callees(lookup.root, member)
        for relation_key in ("functions", "decorators", "instantiates", "references"):
            for target in response[relation_key]:
                candidates[index_identity(target)] = target
    if unit["node"]["kind"] in {"class", "struct", "interface"}:
        context = lookup.graph.type_context(lookup.root, selector)
        for relation_key in ("bases", "initializers", "bindings"):
            for relation in context[relation_key]:
                target = relation["key"]
                candidates[index_identity(target)] = target
        dependencies = lookup.graph.call("getDependencies", lookup.root, level="class", input=index_key(selector))
        for target in dependencies["dependencies"]:
            if target["name"] in identifiers:
                candidates[index_identity(target)] = target
    return candidates


def _resolve_entries(
    functions: list[dict],
    nodes: list[dict],
    lookup: _SourceLookup,
) -> list[dict]:
    """Resolve public 3-tuple keys to indexed function or symbol keys."""
    entries = []
    for function in functions:
        candidates = [node for node in nodes if symbol_identity(function) == symbol_identity(node)]
        if len(candidates) > 1:
            raise ValueError("Ambiguous 3-tuple key for entry function: " + repr(function))
        if len(candidates) == 1:
            entries.append(lookup.owning_unit(candidates[0]))
            continue
        symbols = lookup.file_symbols(function["filePath"])["symbols"]
        matched = [row for row in symbols if symbol_identity(row["key"]) == symbol_identity(function)]
        if not matched:
            raise ValueError("Entry function not found: " + repr(function))
        if len(matched) > 1:
            raise ValueError("Ambiguous 3-tuple key for entry symbol: " + repr(function))
        entries.append(matched[0]["key"])
    return entries


def referenced_names(source: str, language: str) -> set[str]:
    return set(re.findall(r"\b[A-Za-z_]\w*\b", code_text(source, language)))


def source_ranges(content: dict, source: Callable[[str], str]) -> list[dict]:
    """Validate and convert upstream span coordinates against source file lines."""
    node = content["node"]
    unit_name = node.get("qualifiedName", node["name"])
    spans = content.get("spans") or []
    if not spans:
        raise ValueError("Upstream source spans missing: " + node["filePath"])
    result = []
    for item in spans:
        file = item["filePath"]
        lines = source(file).splitlines()
        if not 1 <= item["startLine"] <= item["endLine"] <= len(lines):
            raise ValueError("Upstream source span out of bounds: " + file)
        result.append({"filePath": file, "name": unit_name, "startLine": item["startLine"], "endLine": item["endLine"]})
    return result
