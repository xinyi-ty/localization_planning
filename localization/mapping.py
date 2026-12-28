"""Test-mapping orchestration: context assembly, hybrid retrieval, and two-stage review."""

import json
import logging
from collections import Counter
from collections.abc import Callable
from functools import cache
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING

import torch

from .codegraph import CodeGraph, IndexIdentity, index_identity, symbol_identity, symbol_key
from .mapping_retrieval import (
    DIRECT_BUSINESS_LIMIT,
    SOURCE_TEST_LIMIT,
    JinaEmbeddings,
    _business_symbol_tokens,
    _extract_symbol_tokens,
    _query_symbols,
    _rank_with_symbol_bonus,
)
from .mapping_review import _case_label, verify_candidates, verify_source_tests
from .mapping_sources import is_test_file, source_business_calls, source_tests
from .public_test_analysis import (
    reference_identity,
    required_units,
    test_label,
    unit_evidence,
    unit_identity,
)
from .public_test_plan import finalize_batches

if TYPE_CHECKING:
    from .api import Localization


logger = logging.getLogger(__name__)


def _key_labels(keys: list[dict]) -> list[str]:
    return [_case_label(key) for key in keys]


def test_context(analysis: dict, case: dict, graph: CodeGraph) -> str:
    """Assemble target test source, reachable helpers, file context, and call evidence."""
    units = {unit_identity(unit): unit for unit in analysis["units"]}
    selected = required_units(analysis, [case["case"]], graph)
    file = case["case"]["filePath"]
    sections = [f"Test case: {test_label(case)}\n{units[unit_identity(case['unit'])]['source']}"]
    for identity in sorted(selected - {unit_identity(case["unit"])}):
        unit = units[identity]
        sections.append(f"Supporting code ({unit['filePath']}):\n{unit['source']}")
    # Lines outside indexed function units carry imports, class headers, constants, and setup.
    lines = analysis["files"][file]["source"].splitlines(keepends=True)
    occupied = {
        line
        for unit in analysis["units"]
        if unit["filePath"] == file
        for line in range(unit["startLine"], unit["endLine"] + 1)
    }
    context = "".join(line for number, line in enumerate(lines, 1) if number not in occupied)
    if context.strip():
        sections.append("File context:\n" + context)
    evidence = unit_evidence(analysis, selected)
    if evidence:
        sections.append("Resolved type and decorator references:\n" + json.dumps(evidence, ensure_ascii=False))
    return "\n\n".join(sections)


def _map_case(
    batch_no: int,
    ref: dict,
    context: str,
    vectors: torch.Tensor,
    query_symbols: set[str],
    rank_tests: Callable[[torch.Tensor, set[str], int], list[dict]],
    rank_business: Callable[[torch.Tensor, set[str], int], list[dict]],
    records: dict[IndexIdentity, dict],
    business_functions: Callable[[IndexIdentity], tuple[list[dict], list[dict]]],
    source_language: str,
    target_language: str,
    *,
    use_source_test_bridge: bool = True,
) -> list[dict]:
    """Locate business entries via source tests first; fall back to direct business retrieval."""
    label = _case_label(ref)

    def direct_business(
        reason: str,
        excluded: set[IndexIdentity] | frozenset[IndexIdentity] = frozenset(),
    ) -> list[dict]:
        ranked = rank_business(vectors, query_symbols, DIRECT_BUSINESS_LIMIT)
        candidates = [records[index_identity(row)]["key"] for row in ranked if index_identity(row) not in excluded]
        if not candidates:
            return []
        logger.warning(
            "%s; falling back to direct business retrieval batch=%s case=%s candidates=%s",
            reason,
            batch_no,
            label,
            _key_labels(candidates),
        )
        return verify_candidates(ref, context, candidates, records, source_language, target_language, [])

    if not use_source_test_bridge:
        return direct_business("Source-test bridge disabled by ablation")

    shortlist = rank_tests(vectors, query_symbols, SOURCE_TEST_LIMIT)
    results = [business_functions(index_identity(test)) for test in shortlist]
    entry_sets = [{index_identity(r["key"]) for r in items} for items, _ in results]
    if not any(entry_sets):
        if shortlist:
            logger.warning(
                "Source tests yielded no business candidates case=%s source_tests=%s", label, _key_labels(shortlist)
            )
        return direct_business("Source tests had no business call edges")

    # Ask the LLM to disambiguate when shortlisted source tests point to different business entries.
    matches = shortlist[:1]
    if any(keys != entry_sets[0] for keys in entry_sets[1:]):
        matches = verify_source_tests(ref, context, shortlist, results, records, source_language, target_language)
    keys, evidence = set(), []
    for test in matches:
        entries, relations = business_functions(index_identity(test))
        keys.update(index_identity(row["key"]) for row in entries)
        evidence.extend(relations)
    if not keys:
        logger.warning(
            "Selected source tests yielded no business candidates case=%s source_tests=%s", label, _key_labels(matches)
        )
        return direct_business("Selected source tests had no business candidates")
    candidates = [records[key]["key"] for key in sorted(keys)]
    logger.info(
        "Mapping candidates batch=%s case=%s source_tests=%s candidates=%s",
        batch_no,
        label,
        _key_labels(matches),
        _key_labels(candidates),
    )
    verified = verify_candidates(ref, context, candidates, records, source_language, target_language, evidence)
    if verified:
        return verified
    return direct_business("All candidates from source tests were rejected", excluded=keys)


def map_tests(
    service: "Localization",
    project: dict,
    batches: dict[int | str, list[dict]],
    *,
    use_source_test_bridge: bool = True,
) -> dict[int, list[dict]]:
    """Match target tests to source tests, traverse calls to business symbols, and verify via LLM."""
    analysis = service._test_analysis(project)
    batches = finalize_batches(batches, analysis)
    refs = [ref for cases in batches.values() for ref in cases]
    identities = [reference_identity(ref) for ref in refs]
    cases = {reference_identity(row["case"]): row for row in analysis["cases"]}

    inventory = service._source_analysis(project)
    originals = source_tests(inventory)
    records = {index_identity(record["key"]): record for record in inventory["functions"]}
    test_files = {record["key"]["filePath"] for record in originals}
    business_pool = [
        record
        for record in inventory["functions"]
        if record["key"]["filePath"] not in test_files
        and not is_test_file(PurePosixPath(record["key"]["filePath"]))
        and record["source"].strip()
        and not record["node"].get("isAbstract")
    ]
    if not originals and not business_pool:
        logger.warning("No source tests or business functions indexed root=%s", inventory["root"])
        return {batch_no: [] for batch_no in batches}
    if not originals:
        logger.warning("No source tests detected; using direct business retrieval root=%s", inventory["root"])
    root = Path(inventory["root"])

    @cache
    def business_functions(key: IndexIdentity) -> tuple[list[dict], list[dict]]:
        return source_business_calls(
            records[key],
            service.graph,
            root,
            service.source,
            records,
            test_files,
        )

    if use_source_test_bridge:
        # Filter out source tests with no business entries so they do not crowd retrieval slots.
        with_entries = [record for record in originals if business_functions(index_identity(record["key"]))[0]]
        usable = with_entries or originals
    else:
        usable = []

    if service._embedding_model is None:
        settings = service.config["mapping"]
        service._embedding_model = JinaEmbeddings(settings["model_path"], settings=settings)
    encoder = service._embedding_model

    def make_ranker(pool: list[dict], symbol_map: dict[int, set[str]]):
        documents = None

        def rank(query_vectors: torch.Tensor, query_symbols: set[str], limit: int) -> list[dict]:
            nonlocal documents
            if not pool:
                return []
            if documents is None:
                documents = encoder.encode([r["source"] for r in pool], query=False)
            return _rank_with_symbol_bonus(
                query_vectors,
                documents,
                pool,
                query_symbols,
                symbol_map,
                limit=limit,
            )

        return rank

    rank_tests = make_ranker(
        usable,
        {
            index: _extract_symbol_tokens(
                entry["key"]["name"] for entry in business_functions(index_identity(record["key"]))[0]
            )
            for index, record in enumerate(usable)
        }
        if use_source_test_bridge
        else {},
    )
    rank_business = make_ranker(
        business_pool,
        {index: _business_symbol_tokens(record) for index, record in enumerate(business_pool)},
    )
    queries = [test_context(analysis, cases[identity], service.graph) for identity in identities]
    encoded_queries = encoder.encode(queries, query=True)
    query_indices = {identity: index for index, identity in enumerate(identities)}

    public_counts = Counter(symbol_identity(record["key"]) for record in records.values())
    mapped = {}
    for batch_no, batch_refs in batches.items():
        selected = {}
        for ref in batch_refs:
            index = query_indices[reference_identity(ref)]
            vectors = encoded_queries["vectors"][
                [i for i, owner in enumerate(encoded_queries["owners"]) if owner == index]
            ]
            matches = _map_case(
                batch_no,
                ref,
                queries[index],
                vectors,
                _query_symbols(queries[index]),
                rank_tests,
                rank_business,
                records,
                business_functions,
                service.source,
                service.target,
                use_source_test_bridge=use_source_test_bridge,
            )
            selected.update((index_identity(key), key) for key in matches)
        unique_keys = {}
        for key in selected.values():
            if public_counts[symbol_identity(key)] > 1:
                raise ValueError(f"Ambiguous 3-tuple key for business entry: {symbol_key(key)}")
            unique_keys.setdefault(symbol_identity(key), symbol_key(key))
        mapped[batch_no] = list(unique_keys.values())
    return mapped
