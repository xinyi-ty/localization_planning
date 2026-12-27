"""Two-stage LLM candidate review and per-candidate reconfirmation."""

import logging
import re
from collections.abc import Callable

from . import llm
from .codegraph import IndexIdentity, index_identity, index_key, symbol_key
from .mapping_retrieval import _canonical_symbol
from .prompts import (
    MAPPING_RECONFIRM_PROMPT,
    MAPPING_REVIEW_PROMPT,
    SOURCE_TEST_RECONFIRM_PROMPT,
    SOURCE_TEST_REVIEW_PROMPT,
    build_messages,
)

logger = logging.getLogger(__name__)
EVIDENCE_LINE_LIMIT = 3


def _case_label(ref: dict) -> str:
    return f"{ref['filePath']}:{ref['startLine']}::{ref['name']}"


def _direct_call_evidence(context: str, candidates: list[dict]) -> list[list[dict]]:
    """Locate target-test lines matching normalized candidate names as second-stage evidence."""
    indexed = []
    for number, line in enumerate(context.splitlines(), 1):
        tokens = {_canonical_symbol(token) for token in re.findall(r"\b[A-Za-z_]\w*\b", line)}
        if tokens:
            indexed.append((number, line.strip(), tokens))
    evidence = []
    for candidate in candidates:
        canonical = _canonical_symbol(candidate["name"])
        hits = []
        if len(canonical) >= 3:
            for number, text, tokens in indexed:
                if canonical in tokens:
                    hits.append({"line": number, "text": text[:200]})
                    if len(hits) >= EVIDENCE_LINE_LIMIT:
                        break
        evidence.append(hits)
    return evidence


def _review_with_reconfirm(
    review_prompt: str,
    reconfirm_prompt: str,
    payload: dict,
    count: int,
    stage: str,
    case: dict,
    *,
    enrich_reconfirm: Callable[[dict], None] | None = None,
) -> list[int]:
    """Run two-stage LLM review: enrich and reconfirm each candidate when stage 1 returns empty."""
    selected = review_numbers(review_prompt, payload, count, stage)
    if not selected and count > 0:
        if enrich_reconfirm is not None:
            enrich_reconfirm(payload)
        selected = _reconfirm_candidates(
            reconfirm_prompt,
            payload,
            count,
            stage,
            case,
        )
    return selected


def verify_candidates(
    case: dict,
    context: str,
    candidates: list[dict],
    records: dict[IndexIdentity, dict],
    source_language: str,
    target_language: str,
    evidence: list[dict],
) -> list[dict]:
    """Verify candidate business entries against source implementations and return index keys."""
    payload = {
        "source_language": source_language,
        "target_language": target_language,
        "case": case,
        "test_context": context,
        "call_evidence": evidence,
        "candidates": [
            {
                "number": number,
                "key": symbol_key(candidate),
                "qualified_name": records[index_identity(candidate)]["node"].get("qualifiedName", candidate["name"]),
                "source": records[index_identity(candidate)]["source"],
            }
            for number, candidate in enumerate(candidates, 1)
        ],
    }

    def add_direct_evidence(data: dict) -> None:
        direct = _direct_call_evidence(context, candidates)
        data["candidates"] = [
            {**candidate, "direct_call_evidence": hits}
            for candidate, hits in zip(data["candidates"], direct, strict=True)
        ]

    selected = _review_with_reconfirm(
        MAPPING_REVIEW_PROMPT,
        MAPPING_RECONFIRM_PROMPT,
        payload,
        len(candidates),
        "candidates",
        case,
        enrich_reconfirm=add_direct_evidence,
    )
    if not selected:
        return []
    result = [index_key(candidates[i - 1]) for i in selected]
    logger.info(
        "Mapping candidate review finished case=%s selected=%s",
        _case_label(case),
        [_case_label(item) for item in result],
    )
    return result


def verify_source_tests(
    case: dict,
    context: str,
    shortlist: list[dict],
    results: list[tuple[list[dict], list[dict]]],
    records: dict[IndexIdentity, dict],
    source_language: str,
    target_language: str,
) -> list[dict]:
    """Verify shortlisted source tests; reconfirm each when stage 1 returns empty."""
    payload = {
        "source_language": source_language,
        "target_language": target_language,
        "case": case,
        "test_context": context,
        "source_tests": [
            {
                "number": i,
                "key": symbol_key(test),
                "source": records[index_identity(test)]["source"],
                "business_entries": [r["node"].get("qualifiedName", r["key"]["name"]) for r in entries],
                "call_evidence": evidence,
            }
            for i, (test, (entries, evidence)) in enumerate(zip(shortlist, results, strict=True), 1)
        ],
    }
    selected = _review_with_reconfirm(
        SOURCE_TEST_REVIEW_PROMPT,
        SOURCE_TEST_RECONFIRM_PROMPT,
        payload,
        len(shortlist),
        "source_tests",
        case,
    )
    return [shortlist[i - 1] for i in selected]


def parse_review_numbers(response: dict) -> list[int]:
    """Parse an integer array of selected candidates; [] means none qualify."""
    numbers = llm.json_response(response, expected=list)
    if any(type(number) is not int for number in numbers):
        raise llm.ReplyFormatError("Model must return a JSON array of integer candidate numbers, or [] if none qualify")
    return numbers


def validate_review_numbers(numbers: list[int], count: int) -> None:
    """Reject out-of-range or duplicate candidate numbers for retry."""
    if any(not 1 <= number <= count for number in numbers):
        raise llm.FeedbackError(f"Candidate numbers must be between 1 and {count}")
    if len(set(numbers)) != len(numbers):
        raise llm.FeedbackError("Reply contains duplicate candidate numbers")


def parse_reconfirm_decisions(response: dict, count: int) -> list[int]:
    """Parse per-candidate reconfirmation objects; every candidate must appear once."""
    decisions = llm.json_response(response, expected=list)
    if len(decisions) != count:
        raise llm.ReplyFormatError(f"Expected exactly {count} candidate decisions, got {len(decisions)}")
    selected, seen = [], set()
    for item in decisions:
        if (
            not isinstance(item, dict)
            or type(item.get("number")) is not int
            or type(item.get("selected")) is not bool
            or not isinstance(item.get("reason"), str)
            or not item["reason"].strip()
        ):
            raise llm.ReplyFormatError(
                "Each decision must contain integer number, boolean selected, and non-empty string reason"
            )
        number = item["number"]
        if not 1 <= number <= count:
            raise llm.ReplyFormatError(f"Candidate numbers must be between 1 and {count}")
        if number in seen:
            raise llm.ReplyFormatError("Decisions contain duplicate candidate numbers")
        seen.add(number)
        if item["selected"]:
            selected.append(number)
    return selected


def _reconfirm_candidates(
    prompt: str,
    payload: dict,
    count: int,
    stage: str,
    case: dict,
) -> list[int]:
    """Run per-candidate reconfirmation after an empty first-stage review."""
    label = _case_label(case)
    stage_name = f"mapping_{stage}_reconfirm"
    messages = build_messages(prompt, payload)
    try:
        selected, response = llm.request_with_feedback(
            messages,
            lambda reply: parse_reconfirm_decisions(reply, count),
            stage_name,
            max_retries=2,
        )
    except OSError as exc:
        exc.add_note(f"{stage_name} call failed case={label}")
        raise
    except ValueError as exc:
        raise ValueError(f"Invalid {stage_name} reply case={label}: {exc}") from exc
    logger.info("%s finished case=%s selected=%s usage=%s", stage_name, label, selected, response.get("usage"))
    if not selected:
        logger.warning("%s confirmed no candidates case=%s", stage_name, label)
    return selected


def review_numbers(prompt: str, payload: dict, count: int, stage: str) -> list[int]:
    case = payload["case"]
    label = _case_label(case)
    stage_name = f"mapping_{stage}_review"
    messages = build_messages(prompt, payload)

    def validate(reply: dict) -> list[int]:
        numbers = parse_review_numbers(reply)
        validate_review_numbers(numbers, count)
        return numbers

    try:
        selected, response = llm.request_with_feedback(messages, validate, stage_name, max_retries=2)
    except OSError as exc:
        exc.add_note(f"{stage_name} call failed case={label}")
        raise
    except ValueError as exc:
        raise ValueError(f"Invalid {stage_name} reply case={label}: {exc}") from exc
    logger.info("%s finished case=%s selected=%s usage=%s", stage_name, label, selected, response.get("usage"))
    if not selected:
        logger.warning("%s confirmed no candidates case=%s", stage_name, label)
    return selected
