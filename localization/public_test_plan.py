"""LLM-based public-test batch planning and plan contract validation."""

import logging
from copy import deepcopy

from . import llm
from .codegraph import CodeGraph
from .file_context import check_snapshot, prompt_files
from .prompts import PURE_PLAN_PROMPT, build_messages
from .public_test_analysis import reference_identity, required_units, unit_identity

logger = logging.getLogger(__name__)
SOFT_SPLIT_MIN_TOTAL_CASES = 6
SOFT_SPLIT_MAX_BATCH_CASES = 3


def ordered_batches(batches: dict, *, require_contiguous: bool) -> dict[int, list]:
    """Normalize batch keys to sorted ints; full plans must be contiguous from 1."""
    if not isinstance(batches, dict) or not batches:
        raise llm.FeedbackError("Batch plan must be a non-empty JSON object")
    result = {}
    for index, refs in batches.items():
        if isinstance(index, str) and index.isascii() and index.isdigit() and str(int(index)) == index:
            index = int(index)
        if type(index) is not int or index < 1 or index in result or not isinstance(refs, list) or not refs:
            raise llm.FeedbackError("Batch keys must be unique positive integers with non-empty case lists")
        result[index] = refs
    if require_contiguous and sorted(result) != list(range(1, len(result) + 1)):
        raise llm.FeedbackError("Batch numbers must be contiguous starting from 1")
    return dict(sorted(result.items()))


def _validate_batches(batches, cases, *, require_all):
    batches = ordered_batches(batches, require_contiguous=require_all)
    known = {reference_identity(case) for case in cases}
    selected = [reference_identity(ref) for refs in batches.values() for ref in refs]
    if len(selected) != len(set(selected)) or not set(selected) <= known:
        raise llm.FeedbackError("Batch plan contains duplicate or unknown public test cases")
    if require_all and set(selected) != known:
        raise llm.FeedbackError("Batch plan omits one or more public test cases")
    return batches


def finalize_batches(
    batches: dict[int | str, list[dict]],
    analysis: dict,
    *,
    require_all: bool = False,
) -> dict[int, list[dict]]:
    """Validate caller-supplied batches; assembly requires full coverage, mapping allows subsets."""
    return deepcopy(_validate_batches(batches, (row["case"] for row in analysis["cases"]), require_all=require_all))


def parse_plan_reply(response: dict) -> dict[int | str, list[int]]:
    """Parse batch numbers and per-batch integer case numbers from an LLM reply."""
    batches = llm.json_response(response)
    if not batches:
        raise llm.ReplyFormatError("Batch plan reply must contain at least one batch")
    for batch, numbers in batches.items():
        if not isinstance(numbers, list) or not numbers or any(type(number) is not int for number in numbers):
            raise llm.ReplyFormatError(f"Batch {batch} must be a non-empty list of integer case numbers")
    return batches


def validate_plan(batches: dict, cases: list[dict], dependencies: list[dict]) -> dict[int, list[dict]]:
    """Verify full test coverage and dependency ordering across batches."""
    result = _validate_batches(batches, cases, require_all=True)
    owners = {reference_identity(case): number for number, batch in result.items() for case in batch}
    for edge in dependencies:
        case = reference_identity(edge["case"])
        required = reference_identity(edge["requires"])
        if owners[required] > owners[case]:
            raise llm.FeedbackError(
                f"Batch plan violates public-test dependency order: batch {owners[case]} {edge['case']} "
                f"depends on batch {owners[required]} {edge['requires']}"
            )
    return result


def plan_tests(analysis: dict, graph: CodeGraph) -> dict[int, list[dict]]:
    """Generate and validate incremental test batches from public tests and call dependencies."""
    check_snapshot(analysis["snapshot"])
    # Integer numbers exist only for this planning request and map back to original case records.
    cases = {}
    numbered_cases = []
    case_units = {}
    for number, row in enumerate(analysis["cases"], 1):
        cases[number] = row["case"]
        case_units[unit_identity(row["unit"])] = number
        numbered = {**row["case"], "number": number}
        if row.get("testIdentity"):
            numbered["testIdentity"] = row["testIdentity"]
        numbered_cases.append(numbered)

    files = [name for name, record in analysis["files"].items() if "source" in record]
    dependencies = []
    for origin, number in case_units.items():
        reached = required_units(analysis, [cases[number]], graph)
        for target in sorted((reached & case_units.keys()) - {origin}):
            dependencies.append({"case": number, "requires": case_units[target]})
    payload = {
        "language": analysis["language"],
        "cases": numbered_cases,
        "files": prompt_files(analysis, files),
        "public_test_dependencies": dependencies,
    }
    messages = build_messages(PURE_PLAN_PROMPT, payload)
    linked_cases = [{"case": cases[edge["case"]], "requires": cases[edge["requires"]]} for edge in dependencies]

    granularity_checked = False

    def validate_reply(response: dict) -> dict[int, list[dict]]:
        nonlocal granularity_checked
        selected = parse_plan_reply(response)
        try:
            batches = {batch: [cases[number] for number in numbers] for batch, numbers in selected.items()}
        except KeyError as exc:
            raise llm.FeedbackError(f"Batch plan contains unknown case number: {exc.args[0]}") from exc
        validated = validate_plan(batches, list(cases.values()), linked_cases)
        if not granularity_checked and len(cases) >= SOFT_SPLIT_MIN_TOTAL_CASES:
            oversized = [
                (no, len(items))
                for no, items in validated.items()
                if len(items) > SOFT_SPLIT_MAX_BATCH_CASES and len(items) * 2 >= len(cases)
            ]
            if oversized:
                granularity_checked = True
                no, count = oversized[0]
                raise llm.FeedbackError(
                    f"Batch {no} contains {count} cases, which is too large; split by independent "
                    f"feature or file into batches of at most {SOFT_SPLIT_MAX_BATCH_CASES} cases "
                    "while preserving dependency order"
                )
        return validated

    try:
        result, response = llm.request_with_feedback(messages, validate_reply, "planning", max_retries=2)
    except (ValueError, OSError) as exc:
        logger.error("Batch planning failed: %s", exc)
        raise
    logger.info("Batch planning finished (usage=%s)", response.get("usage"))
    return result
