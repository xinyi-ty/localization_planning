"""Query previously delivered target business symbols referenced by new public tests."""

from collections import defaultdict, deque
from pathlib import Path

from localization.codegraph import CodeGraph, index_identity, index_key, request_scope, symbol_identity, symbol_key
from localization.config import SDK_LANGUAGES
from localization.public_test_analysis import indexed_test_key


@request_scope
def find_target_dependencies(
    graph: CodeGraph,
    language: str,
    original_tests: Path,
    project: Path,
    cases: list[dict],
    test_paths: list[Path],
    business_files: set[str],
) -> list[dict]:
    """Query assembled test positions in candidate project; report original 3-tuple keys."""
    graph.prepare(project, SDK_LANGUAGES[language])
    test_files = {path.relative_to(project).as_posix() for path in test_paths}
    nodes = defaultdict(list)
    for row in graph.function_keys(project):
        if row["filePath"] in test_files:
            nodes[row["filePath"], row["name"]].append(row)

    dependencies = []
    for case in cases:
        candidates = nodes[case["filePath"], case["name"]]
        if language == "C++" or len(candidates) > 1:
            origin, original_key = indexed_test_key(graph, original_tests, case)
            if (identity := original_key.get("testIdentity")) is not None:
                candidates = [row for row in candidates if row.get("testIdentity") == identity]
        if len(candidates) > 1:
            # Assembly can shift line numbers; disambiguate using source text and enclosing containers.
            original_source = graph.content(origin, node=original_key)["source"].strip()
            candidates = [
                key for key in candidates if graph.content(project, node=key)["source"].strip() == original_source
            ]
            if len(candidates) > 1:
                original_containers = [c["name"] for c in graph.location(origin, original_key)["containers"]]
                candidates = [
                    key
                    for key in candidates
                    if [c["name"] for c in graph.location(project, key)["containers"]] == original_containers
                ]
        if len(candidates) != 1:
            raise ValueError(f"Could not uniquely locate assembled test: {case}, candidates={candidates}")

        confirmed, visited = {}, set()
        queue = deque(candidates)
        while queue:
            key = queue.popleft()
            identity = index_identity(key)
            if identity in visited:
                continue
            visited.add(identity)
            # Traverse test helpers until reaching previously delivered business files.
            calls = graph.callees(project, key)["functions"]
            for call in calls:
                callee = index_key(call)
                path = callee["filePath"]
                if path in business_files:
                    confirmed[index_identity(callee)] = callee
                elif path in test_files:
                    queue.append(callee)
        # Only resolved edges are returned; an empty list means no target dependency was confirmed.
        public_keys = {symbol_identity(key): symbol_key(key) for key in confirmed.values()}
        if len(public_keys) != len(confirmed):
            raise ValueError(f"Ambiguous 3-tuple key for target dependencies of test: {case}")
        dependencies.append({"case": case, "dependencies": list(public_keys.values())})
    return dependencies
