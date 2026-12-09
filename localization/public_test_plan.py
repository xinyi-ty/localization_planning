"""分批接口及批次校验。"""
from copy import deepcopy
import logging

from . import llm
from .codegraph import CodeGraph
from .file_context import check_snapshot, prompt_files
from .prompts import PURE_PLAN_PROMPT, build_messages
from .public_test_analysis import reference_identity, required_units, unit_identity

logger = logging.getLogger(__name__)
SOFT_SPLIT_MIN_TOTAL_CASES = 6
SOFT_SPLIT_MAX_BATCH_CASES = 3


def ordered_batches(batches, *, require_contiguous):
    """统一批次键，完整计划要求编号从 1 连续递增。"""
    if not isinstance(batches, dict) or not batches:
        raise llm.FeedbackError('批次计划须为非空字典')
    result = {}
    for index, refs in batches.items():
        if isinstance(index, str) and index.isascii() and index.isdigit() and str(int(index)) == index:
            index = int(index)
        if type(index) is not int or index < 1 or index in result or not isinstance(refs, list) or not refs:
            raise llm.FeedbackError('批次编号须为不重复正整数，每批须有用例')
        result[index] = refs
    if require_contiguous and sorted(result) != list(range(1, len(result) + 1)):
        raise llm.FeedbackError('批次编号须从1连续递增')
    return dict(sorted(result.items()))


def _validate_batches(batches, cases, *, require_all):
    batches = ordered_batches(batches, require_contiguous=require_all)
    known = {reference_identity(case) for case in cases}
    selected = [reference_identity(ref) for refs in batches.values() for ref in refs]
    if len(selected) != len(set(selected)) or not set(selected) <= known:
        raise llm.FeedbackError('批次用例重复或无法在当前公测中定位')
    if require_all and set(selected) != known:
        raise llm.FeedbackError('批次遗漏公测用例')
    return batches


def finalize_batches(
    batches: dict[int | str, list[dict]], analysis: dict, *, require_all: bool = False,
) -> dict[int, list[dict]]:
    """校验调用方批次，组装要求完整覆盖，映射可处理其中一部分。"""
    return deepcopy(_validate_batches(batches, (row['case'] for row in analysis['cases']),
                                      require_all=require_all))


def parse_plan_reply(response: dict) -> dict[int | str, list[int]]:
    """解析批次编号和各批新增用例的整数编号。"""
    batches = llm.json_response(response)
    if not batches:
        raise llm.ReplyFormatError('分批回复须包含至少一批')
    for batch, numbers in batches.items():
        if type(batch) is not int and not (isinstance(batch, str) and batch.isascii() and batch.isdecimal()):
            raise llm.ReplyFormatError(f'批次键须为十进制编号：{batch!r}')
        if not isinstance(numbers, list) or not numbers or any(type(number) is not int for number in numbers):
            raise llm.ReplyFormatError(f'第 {batch} 批须为非空用例编号列表，编号须为整数')
    return batches


def validate_plan(batches: dict, cases: list[dict], dependencies: list[dict]) -> dict[int, list[dict]]:
    """核对完整用例集以及已经确认的公测调用顺序。"""
    result = _validate_batches(batches, cases, require_all=True)
    owners = {reference_identity(case): number for number, batch in result.items() for case in batch}
    for edge in dependencies:
        case = reference_identity(edge['case'])
        required = reference_identity(edge['requires'])
        if owners[required] > owners[case]:
            raise llm.FeedbackError(
                f"分批违反公测调用约束：第 {owners[case]} 批 {edge['case']} "
                f"依赖第 {owners[required]} 批 {edge['requires']}"
            )
    return result


def plan_tests(analysis: dict, graph: CodeGraph) -> dict[int, list[dict]]:
    """结合原公测和已确认的调用关系生成并校验完整批次。"""
    check_snapshot(analysis['snapshot'])
    # 编号仅在本次分批中使用，还原时从同一清单取回原始用例记录。
    cases = {}
    numbered_cases = []
    case_units = {}
    for number, row in enumerate(analysis['cases'], 1):
        cases[number] = row['case']
        case_units[unit_identity(row['unit'])] = number
        numbered = {**row['case'], 'number': number}
        if row.get('testIdentity'):
            numbered['testIdentity'] = row['testIdentity']
        numbered_cases.append(numbered)

    files = [name for name, record in analysis['files'].items() if 'source' in record]
    dependencies = []
    for origin, number in case_units.items():
        reached = required_units(analysis, [cases[number]], graph)
        for target in sorted((reached & case_units.keys()) - {origin}):
            dependencies.append({'case': number, 'requires': case_units[target]})
    payload = {'language': analysis['language'], 'cases': numbered_cases, 'files': prompt_files(analysis, files),
               'public_test_dependencies': dependencies}
    messages = build_messages(PURE_PLAN_PROMPT, payload)
    linked_cases = [{'case': cases[edge['case']], 'requires': cases[edge['requires']]} for edge in dependencies]

    granularity_checked = False

    def validate_reply(response: dict) -> dict[int, list[dict]]:
        nonlocal granularity_checked
        selected = parse_plan_reply(response)
        try:
            batches = {batch: [cases[number] for number in numbers] for batch, numbers in selected.items()}
        except KeyError as exc:
            raise llm.FeedbackError(f'分批回复包含清单外用例编号：{exc.args[0]}') from exc
        validated = validate_plan(batches, list(cases.values()), linked_cases)
        if not granularity_checked and len(cases) >= SOFT_SPLIT_MIN_TOTAL_CASES:
            oversized = [(no, len(items)) for no, items in validated.items()
                         if len(items) > SOFT_SPLIT_MAX_BATCH_CASES and len(items) * 2 >= len(cases)]
            if oversized:
                granularity_checked = True
                no, count = oversized[0]
                raise llm.FeedbackError(
                    f'第 {no} 批包含 {count} 个用例过多，请按独立功能或文件继续拆分为每批不超过 '
                    f'{SOFT_SPLIT_MAX_BATCH_CASES} 个用例的小批次，并保持依赖顺序'
                )
        return validated

    try:
        result, response = llm.request_with_feedback(messages, validate_reply, '分批', max_retries=2)
    except (ValueError, OSError) as exc:
        logger.error('纯LLM分批失败：%s', exc)
        raise
    logger.info('纯LLM分批完成，用量：%s', response.get('usage'))
    return result
