"""测试映射编排主入口：组装目标测试上下文、协调检索与核验组件。"""
from collections import Counter
from collections.abc import Callable
from functools import cache
import json
import logging
from pathlib import Path, PurePosixPath
import re
from typing import TYPE_CHECKING

import torch

from .codegraph import CodeGraph, IndexIdentity, index_identity, symbol_identity, symbol_key
from .mapping_retrieval import (
    DIRECT_BUSINESS_LIMIT, SOURCE_TEST_LIMIT, JinaEmbeddings,
    _business_symbol_tokens, _extract_symbol_tokens, _query_symbols,
    _rank_with_symbol_bonus,
)
from .mapping_review import verify_candidates, verify_source_tests
from .mapping_sources import is_test_file, source_business_calls, source_tests
from .public_test_analysis import (
    reference_identity, required_units, test_label, unit_evidence, unit_identity,
)
from .public_test_plan import finalize_batches

if TYPE_CHECKING:
    from .api import Localization


logger = logging.getLogger(__name__)


def test_context(analysis: dict, case: dict, graph: CodeGraph) -> str:
    """复用共享分析中的调用证据，收集用例与可确认的辅助代码。"""
    units = {unit_identity(unit): unit for unit in analysis['units']}
    selected = required_units(analysis, [case['case']], graph)
    file = case['case']['filePath']
    same_file_helpers = [unit for unit in analysis['units']
                         if unit['filePath'] == file and unit['kind'] != 'test']
    # 仅补充被当前用例或已选辅助函数通过标识符或注解字符串引用的同文件辅助定义。
    added = True
    while added:
        added = False
        referenced = {
            token
            for uid in selected
            for token in re.findall(r'\b[A-Za-z_]\w*\b', units[uid]['source'])
        }
        for helper in same_file_helpers:
            uid = unit_identity(helper)
            if uid not in selected and helper['name'] in referenced:
                selected.update(required_units(analysis, [], graph, extra_units={uid}))
                added = True
    sections = [f"Test case: {test_label(case)}\n{units[unit_identity(case['unit'])]['source']}"]
    for identity in sorted(selected - {unit_identity(case['unit'])}):
        unit = units[identity]
        sections.append(f"Supporting code ({unit['filePath']}):\n{unit['source']}")
    # 文件中未被索引为函数的部分包含导入、类声明、参数数据和初始化上下文。
    lines = analysis['files'][file]['source'].splitlines(keepends=True)
    occupied = {line for unit in analysis['units'] if unit['filePath'] == file
                for line in range(unit['startLine'], unit['endLine'] + 1)}
    context = ''.join(line for number, line in enumerate(lines, 1) if number not in occupied)
    if context.strip():
        sections.append('File context:\n' + context)
    evidence = unit_evidence(analysis, selected)
    if evidence:
        sections.append('Resolved type and decorator references:\n' + json.dumps(evidence, ensure_ascii=False))
    return '\n\n'.join(sections)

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
) -> list[dict]:
    """优先经原测试调用链定位业务入口；无原测试、测试未命中或候选全被拒时启用业务函数直召回。"""
    def direct_business(
        reason: str, excluded: set[IndexIdentity] | frozenset[IndexIdentity] = frozenset(),
    ) -> list[dict]:
        ranked = rank_business(vectors, query_symbols, DIRECT_BUSINESS_LIMIT)
        candidates = [
            records[index_identity(row)]['key']
            for row in ranked
            if index_identity(row) not in excluded
        ]
        if not candidates:
            return []
        logger.warning('%s，启用业务函数直召回 batch=%s case=%s candidates=%s',
                       reason, batch_no, ref, candidates)
        return verify_candidates(ref, context, candidates, records, source_language, target_language, [])

    shortlist = rank_tests(vectors, query_symbols, SOURCE_TEST_LIMIT)
    results = [business_functions(index_identity(test)) for test in shortlist]
    entry_sets = [{index_identity(r['key']) for r in items} for items, _ in results]
    if not any(entry_sets):
        if shortlist:
            logger.warning('原语言测试未定位到候选业务函数 case=%s source_tests=%s', ref, shortlist)
        return direct_business('原语言测试无业务调用边')

    # 候选测试导向不同业务入口时，再调用模型复核测试匹配结果。
    matches = shortlist[:1]
    if any(keys != entry_sets[0] for keys in entry_sets[1:]):
        matches = verify_source_tests(ref, context, shortlist, results, records,
                                      source_language, target_language)
    keys, evidence = set(), []
    for test in matches:
        entries, relations = business_functions(index_identity(test))
        keys.update(index_identity(row['key']) for row in entries)
        evidence.extend(relations)
    if not keys:
        logger.warning('选中的原语言测试没有业务候选 case=%s source_tests=%s', ref, matches)
        return direct_business('选中的原语言测试没有业务候选')
    candidates = [records[key]['key'] for key in sorted(keys)]
    logger.info('映射候选 batch=%s case=%s source_tests=%s candidates=%s', batch_no, ref, matches, candidates)
    verified = verify_candidates(ref, context, candidates, records, source_language, target_language, evidence)
    if verified:
        return verified
    return direct_business('原语言测试候选均未通过核验', excluded=keys)


def map_tests(
    service: "Localization", project: dict, batches: dict[int | str, list[dict]],
) -> dict[int, list[dict]]:
    """匹配原语言测试，沿调用链召回业务函数，再按目标测试核验。"""
    analysis = service._test_analysis(project)
    batches = finalize_batches(batches, analysis)
    refs = [ref for cases in batches.values() for ref in cases]
    identities = [reference_identity(ref) for ref in refs]
    cases = {reference_identity(row['case']): row for row in analysis['cases']}

    inventory = service._source_analysis(project)
    originals = source_tests(inventory)
    records = {index_identity(record['key']): record for record in inventory['functions']}
    test_files = {record['key']['filePath'] for record in originals}
    business_pool = [
        record for record in inventory['functions']
        if record['key']['filePath'] not in test_files
        and not is_test_file(PurePosixPath(record['key']['filePath']))
        and record['source'].strip()
        and not record['node'].get('isAbstract')
    ]
    if not originals and not business_pool:
        logger.warning('映射未识别到原语言测试 root=%s', inventory['root'])
        return {batch_no: [] for batch_no in batches}
    if not originals:
        logger.warning('映射未识别到原语言测试，启用业务函数直召回 root=%s', inventory['root'])
    root = Path(inventory['root'])

    @cache
    def business_functions(key: IndexIdentity) -> tuple[list[dict], list[dict]]:
        return source_business_calls(
            records[key], service.graph, root, service.source, records, test_files,
        )

    # 存在有业务入口的原测试时过滤空候选，避免挤占向量召回名额。
    with_entries = [record for record in originals if business_functions(index_identity(record['key']))[0]]
    usable = with_entries or originals

    if service._embedding_model is None:
        settings = service.config['mapping']
        service._embedding_model = JinaEmbeddings(settings['model_path'], settings=settings)
    encoder = service._embedding_model

    def make_ranker(pool: list[dict], symbol_map: dict[int, set[str]]):
        documents = None
        def rank(query_vectors: torch.Tensor, query_symbols: set[str], limit: int) -> list[dict]:
            nonlocal documents
            if not pool:
                return []
            if documents is None:
                documents = encoder.encode([r['source'] for r in pool], query=False)
            return _rank_with_symbol_bonus(
                query_vectors, documents, pool, query_symbols, symbol_map, limit=limit,
            )
        return rank

    rank_tests = make_ranker(usable, {
        index: _extract_symbol_tokens(
            entry['key']['name'] for entry in business_functions(index_identity(record['key']))[0]
        )
        for index, record in enumerate(usable)
    })
    rank_business = make_ranker(
        business_pool, {index: _business_symbol_tokens(record) for index, record in enumerate(business_pool)},
    )
    queries = [test_context(analysis, cases[identity], service.graph) for identity in identities]
    encoded_queries = encoder.encode(queries, query=True)
    query_indices = {identity: index for index, identity in enumerate(identities)}

    public_counts = Counter(symbol_identity(record['key']) for record in records.values())
    mapped = {}
    for batch_no, batch_refs in batches.items():
        selected = {}
        for ref in batch_refs:
            index = query_indices[reference_identity(ref)]
            vectors = encoded_queries['vectors'][
                [i for i, owner in enumerate(encoded_queries['owners']) if owner == index]
            ]
            matches = _map_case(
                batch_no, ref, queries[index], vectors, _query_symbols(queries[index]),
                rank_tests, rank_business, records, business_functions,
                service.source, service.target,
            )
            selected.update((index_identity(key), key) for key in matches)
        unique_keys = {}
        for key in selected.values():
            if public_counts[symbol_identity(key)] > 1:
                raise ValueError(f'业务入口的三元定位键无法区分同名节点：{symbol_key(key)}')
            unique_keys.setdefault(symbol_identity(key), symbol_key(key))
        mapped[batch_no] = list(unique_keys.values())
    return mapped
