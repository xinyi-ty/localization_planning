"""LLM 两阶段候选核验与逐候选复核。"""
from collections.abc import Callable
import logging
import re

from . import llm
from .codegraph import IndexIdentity, index_identity, index_key, symbol_key
from .mapping_retrieval import _canonical_symbol
from .prompts import (
    MAPPING_RECONFIRM_PROMPT, MAPPING_REVIEW_PROMPT, SOURCE_TEST_RECONFIRM_PROMPT, SOURCE_TEST_REVIEW_PROMPT,
    build_messages,
)


logger = logging.getLogger(__name__)
EVIDENCE_LINE_LIMIT = 3


def _direct_call_evidence(context: str, candidates: list[dict]) -> list[list[dict]]:
    """按规范化名称在目标公测上下文定位同名调用行，作为二次核验的结构化证据。"""
    indexed = []
    for number, line in enumerate(context.splitlines(), 1):
        tokens = {_canonical_symbol(token) for token in re.findall(r'\b[A-Za-z_]\w*\b', line)}
        if tokens:
            indexed.append((number, line.strip(), tokens))
    evidence = []
    for candidate in candidates:
        canonical = _canonical_symbol(candidate['name'])
        hits = []
        if len(canonical) >= 3:
            for number, text, tokens in indexed:
                if canonical in tokens:
                    hits.append({'line': number, 'text': text[:200]})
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
    case,
    *,
    enrich_reconfirm: Callable[[dict], None] | None = None,
) -> list[int]:
    """执行两阶段 LLM 核验：首次为空时补充上下文并进入逐候选复核。"""
    selected = review_numbers(review_prompt, payload, count, stage)
    if not selected and count > 0:
        if enrich_reconfirm is not None:
            enrich_reconfirm(payload)
        selected = _reconfirm_candidates(
            reconfirm_prompt, payload, count, f'{stage}二次核验', case,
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
    """使用已有函数原文核验候选，仅将有效编号转换回三元key。"""
    payload = {'source_language': source_language, 'target_language': target_language,
               'case': case, 'test_context': context, 'call_evidence': evidence,
               'candidates': [
                   {'number': number, 'key': symbol_key(candidate),
                    'qualified_name': records[index_identity(candidate)]['node'].get('qualifiedName', candidate['name']),
                    'source': records[index_identity(candidate)]['source']}
                   for number, candidate in enumerate(candidates, 1)]}

    def add_direct_evidence(data: dict) -> None:
        direct = _direct_call_evidence(context, candidates)
        data['candidates'] = [
            {**candidate, 'direct_call_evidence': hits}
            for candidate, hits in zip(data['candidates'], direct, strict=True)
        ]

    selected = _review_with_reconfirm(
        MAPPING_REVIEW_PROMPT, MAPPING_RECONFIRM_PROMPT, payload, len(candidates), '映射', case,
        enrich_reconfirm=add_direct_evidence,
    )
    if not selected:
        return []
    result = [index_key(candidates[i - 1]) for i in selected]
    logger.info('映射核验完成 case=%s selected=%s', case, result)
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
    """核验召回的原语言测试；首次为空时逐条复核，仍为空则返回空列表。"""
    payload = {'source_language': source_language, 'target_language': target_language,
               'case': case, 'test_context': context, 'source_tests': [
                   {'number': i, 'key': symbol_key(test), 'source': records[index_identity(test)]['source'],
                    'business_entries': [r['node'].get('qualifiedName', r['key']['name']) for r in entries],
                    'call_evidence': evidence}
                   for i, (test, (entries, evidence)) in enumerate(zip(shortlist, results), 1)]}
    selected = _review_with_reconfirm(
        SOURCE_TEST_REVIEW_PROMPT, SOURCE_TEST_RECONFIRM_PROMPT, payload, len(shortlist), '原测试', case,
    )
    return [shortlist[i - 1] for i in selected]


def parse_review_numbers(response: dict) -> list[int]:
    """解析编号数组，空数组表示模型确认没有候选。"""
    numbers = llm.json_response(response, expected=list)
    if any(type(number) is not int for number in numbers):
        raise llm.ReplyFormatError('模型须返回整数候选编号数组，没有候选时返回 []')
    return numbers


def validate_review_numbers(numbers: list[int], count: int) -> None:
    """拒绝越界或重复编号，交由统一反馈机制重试。"""
    if any(not 1 <= number <= count for number in numbers):
        raise llm.FeedbackError(f'候选编号须在 1 到 {count} 之间')
    if len(set(numbers)) != len(numbers):
        raise llm.FeedbackError('模型回复包含重复候选编号')


def parse_reconfirm_decisions(response: dict, count: int) -> list[int]:
    """解析逐候选判定，要求每个候选恰好回答一次。"""
    decisions = llm.json_response(response, expected=list)
    if len(decisions) != count:
        raise llm.ReplyFormatError(f'须对全部{count}个候选逐一判定，实际收到{len(decisions)}条')
    selected, seen = [], set()
    for item in decisions:
        if (not isinstance(item, dict) or type(item.get('number')) is not int
                or type(item.get('selected')) is not bool
                or not isinstance(item.get('reason'), str) or not item['reason'].strip()):
            raise llm.ReplyFormatError('每条判定须包含整数number、布尔selected和非空reason')
        number = item['number']
        if not 1 <= number <= count:
            raise llm.ReplyFormatError(f'候选编号须在1到{count}之间')
        if number in seen:
            raise llm.ReplyFormatError('判定包含重复候选编号')
        seen.add(number)
        if item['selected']:
            selected.append(number)
    return selected


def _reconfirm_candidates(
    prompt: str, payload: dict, count: int, stage: str, case,
) -> list[int]:
    """首次核验为空时的统一逐候选复核。"""
    messages = build_messages(prompt, payload)
    try:
        selected, response = llm.request_with_feedback(
            messages, lambda reply: parse_reconfirm_decisions(reply, count), f'{stage} case={case}', max_retries=2,
        )
    except OSError as exc:
        exc.add_note(f'{stage}调用失败 case={case}')
        raise
    except ValueError as exc:
        raise ValueError(f'{stage}回复无效 case={case}：{exc}') from exc
    logger.info('%s完成 case=%s selected=%s usage=%s', stage, case, selected, response.get('usage'))
    if not selected:
        logger.warning('%s仍未确认候选 case=%s', stage, case)
    return selected


def review_numbers(prompt: str, payload: dict, count: int, stage: str) -> list[int]:
    case = payload['case']
    messages = build_messages(prompt, payload)

    def validate(reply: dict) -> list[int]:
        numbers = parse_review_numbers(reply)
        validate_review_numbers(numbers, count)
        return numbers

    try:
        selected, response = llm.request_with_feedback(messages, validate, f'{stage}核验 case={case}', max_retries=2)
    except OSError as exc:
        exc.add_note(f'{stage}核验调用失败 case={case}')
        raise
    except ValueError as exc:
        raise ValueError(f'{stage}核验回复无效 case={case}：{exc}') from exc
    logger.info('%s核验结果 case=%s selected=%s usage=%s', stage, case, selected, response.get('usage'))
    if not selected:
        logger.warning('%s核验未确认候选 case=%s', stage, case)
    return selected
