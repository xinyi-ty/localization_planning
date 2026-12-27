"""Source-test discovery and call-graph traversal to source business candidates."""

from pathlib import Path, PurePosixPath

from .codegraph import CodeGraph, IndexIdentity, index_identity, index_key, symbol_key
from .public_test_analysis import call_evidence, is_test


def _is_constructor_member(item: dict, type_name: str, language: str) -> bool:
    key = item["key"]
    if language == "Python":
        return key["name"] == "__init__"
    return item["node"].get("kind") == "constructor" or key["name"] == type_name


def _type_constructors(
    type_key: dict,
    graph: CodeGraph,
    root: Path,
    language: str,
    records: dict[IndexIdentity, dict],
    test_files: set[str],
) -> tuple[list[dict], list[dict]]:
    """Resolve in-project constructors for an instantiated type (including inherited base constructors)."""
    path = PurePosixPath(type_key["filePath"])
    if path.as_posix() in test_files or is_test_file(path):
        return [], []
    context = graph.type_context(root, type_key)
    direct = [
        records[index_identity(item["key"])]
        for item in context["members"]
        if _is_constructor_member(item, type_key["name"], language) and index_identity(item["key"]) in records
    ]
    if direct:
        return direct, []
    for base in context["bases"]:
        if base["node"]["kind"] not in {"class", "struct", "interface"}:
            continue
        base_key = base["key"]
        base_path = PurePosixPath(base_key["filePath"])
        if base_path.as_posix() in test_files or is_test_file(base_path):
            continue
        base_context = graph.type_context(root, base_key)
        inherited = [
            records[index_identity(item["key"])]
            for item in base_context["members"]
            if _is_constructor_member(item, base_key["name"], language) and index_identity(item["key"]) in records
        ]
        if inherited:
            evidence = [{"kind": "base_member", "source": symbol_key(type_key), "target": symbol_key(base_key)}]
            return inherited, evidence
    return [], []


def is_test_file(file: Path | PurePosixPath) -> bool:
    return file.name == "conftest.py" or any(
        part.lower() in {"test", "tests", "public_test", "public_tests"} or part.lower().endswith(".tests")
        for part in file.parts[:-1]
    )


def source_tests(inventory: dict) -> list[dict]:
    """Select source-language test nodes from the indexed inventory."""
    return [record for record in inventory["functions"] if is_test(record["node"])]


def _symbol_record(
    target: dict,
    graph: CodeGraph,
    root: Path,
    records: dict[IndexIdentity, dict],
    test_files: set[str],
) -> dict | None:
    """Fetch content for non-function references or constructorless types via getContent."""
    path = PurePosixPath(target["filePath"])
    if path.as_posix() in test_files or is_test_file(path):
        return None
    key = index_key(target)
    identity = index_identity(key)
    if identity in records:
        return records[identity]
    content = graph.content(root, node=key)
    record = {"key": key, "node": content["node"], "source": content["source"]}
    records[identity] = record
    return record


def source_business_calls(
    test: dict,
    graph: CodeGraph,
    root: Path,
    language: str,
    records: dict[IndexIdentity, dict],
    test_files: set[str],
) -> tuple[list[dict], list[dict]]:
    """Follow calls from a source test and its helpers to source business entries."""
    pending, seen, functions, evidence = [test], set(), [], []
    while pending:
        record = pending.pop()
        identity = index_identity(record["key"])
        if identity in seen:
            continue
        seen.add(identity)
        file = PurePosixPath(record["key"]["filePath"])
        if file.as_posix() in test_files or is_test_file(file):
            response = graph.callees(root, record["node"])
            evidence.extend(call_evidence(record["key"], response))
            called_owners = set()
            for target in response["functions"]:
                if (key := index_identity(target)) in records:
                    pending.append(records[key])
                    qn = records[key]["node"].get("qualifiedName", "")
                    if "::" in qn:
                        called_owners.add(qn.rsplit("::", 1)[0])
            for target in response["instantiates"]:
                ctors, relations = _type_constructors(target, graph, root, language, records, test_files)
                if ctors:
                    pending.extend(ctors)
                    evidence.extend(relations)
                elif target["name"] not in called_owners:
                    if type_record := _symbol_record(target, graph, root, records, test_files):
                        pending.append(type_record)
            for target in response["references"]:
                if ref_record := _symbol_record(target, graph, root, records, test_files):
                    pending.append(ref_record)
        else:
            source = record["source"]
            is_callable = record["node"].get("kind") in {"function", "method", "constructor"}
            if (
                source.strip()
                and not record["node"].get("isAbstract")
                and (not is_callable or language == "Python" or "{" in source or "=>" in source)
            ):
                functions.append(record)
    return functions, evidence
