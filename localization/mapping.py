"""先匹配原语言测试，再召回并核验各用例对应的源业务函数。"""
from collections import Counter
from collections.abc import Callable
from functools import cache
import json
import logging
from pathlib import Path, PurePosixPath
import re
from typing import TYPE_CHECKING

import torch
from torch.nn import functional as F
from transformers import AutoModel, AutoTokenizer

from . import llm
from .codegraph import CodeGraph, IndexIdentity, index_identity, index_key, symbol_identity, symbol_key
from .config import load_config
from .file_context import check_snapshot, code_text
from .prompts import (
    MAPPING_RECONFIRM_PROMPT, MAPPING_REVIEW_PROMPT, SOURCE_TEST_RECONFIRM_PROMPT, SOURCE_TEST_REVIEW_PROMPT,
    build_messages,
)
from .public_test_analysis import (
    call_evidence, is_test, reference_identity, required_units, test_label, unit_evidence, unit_identity,
)
from .public_test_plan import finalize_batches
from .source_extract import _CONTAINER_DELEGATE_KINDS, _CONTENT_KINDS, _FILE_RANGE_KINDS

if TYPE_CHECKING:
    from .api import Localization


logger = logging.getLogger(__name__)
CHUNK_OVERLAP = 256
SOURCE_TEST_LIMIT = 3
SYMBOL_BONUS_LIMIT = 2
EVIDENCE_LINE_LIMIT = 3
DIRECT_BUSINESS_LIMIT = 5
DIRECT_FALLBACK_LIMIT = 3
COMMON_SYMBOLS = {
    'test', 'assert', 'true', 'false', 'none', 'null', 'self', 'this', 'super',
    'class', 'struct', 'interface', 'public', 'private', 'protected', 'static', 'void',
    'return', 'import', 'from', 'using', 'include', 'string', 'str', 'int', 'bool',
    'float', 'list', 'dict', 'set', 'map', 'vec', 'option', 'result', 'error',
    'exception', 'value', 'object', 'args', 'kwargs', 'expected', 'actual',
    'run', 'get', 'set', 'new', 'init', 'main', 'setup', 'teardown',
}


class JinaEmbeddings:
    """一个实例加载一次权重，逐块编码以控制8GB显卡上的显存使用。"""

    def __init__(self, model_path: str | Path, *, settings: dict | None = None) -> None:
        settings = settings or {}
        if not {'query_prompt', 'document_prompt', 'max_length'} <= settings.keys():
            settings = {**load_config()['mapping'], **settings}
        self.query_prompt = settings['query_prompt']
        self.document_prompt = settings['document_prompt']
        self.max_length = settings['max_length']
        path = Path(model_path).expanduser().resolve(strict=True)
        self.device = torch.device('cuda' if torch.cuda.is_available() else 'cpu')
        self.tokenizer = AutoTokenizer.from_pretrained(path, local_files_only=True, padding_side='left')
        self.model = AutoModel.from_pretrained(
            path, local_files_only=True,
            dtype=torch.float16 if self.device.type == 'cuda' else torch.float32,
            attn_implementation='sdpa',
        ).to(self.device).eval()
        logger.info('Jina模型已加载 device=%s path=%s', self.device, path)

    def encode(self, texts: list[str], *, query: bool) -> dict:
        """返回归一化向量及所属输入编号，长代码分块保留全部Token。"""
        prompt = self.query_prompt if query else self.document_prompt
        prefix = self.tokenizer.encode(prompt, add_special_tokens=False)
        if type(self.max_length) is not int or self.max_length <= len(prefix) + CHUNK_OVERLAP:
            raise ValueError('mapping.max_length 必须是大于前缀长度和重叠 Token 数之和的整数')
        capacity = self.max_length - len(prefix)
        vectors, owners = [], []
        with torch.inference_mode():
            for index, text in enumerate(texts):
                tokens = self.tokenizer.encode(text, add_special_tokens=False)
                if not tokens:
                    raise ValueError('待编码源码不能为空')
                # 相邻块重叠，降低调用或断言刚好跨越切分点的影响。
                offset = 0
                while offset < len(tokens):
                    part = prefix + tokens[offset:offset + capacity]
                    input_ids = torch.tensor([part], dtype=torch.long, device=self.device)
                    attention_mask = torch.ones_like(input_ids)
                    output = self.model(input_ids=input_ids, attention_mask=attention_mask, use_cache=False)
                    # 官方模型采用最后一个有效Token的隐藏状态作为代码向量。
                    vector = F.normalize(output.last_hidden_state[:, -1].float(), p=2, dim=1)
                    vectors.append(vector.cpu())
                    owners.append(index)
                    del output, input_ids, attention_mask, vector
                    if offset + capacity >= len(tokens):
                        break
                    offset += capacity - CHUNK_OVERLAP
        return {'vectors': torch.cat(vectors), 'owners': owners}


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


def rank_candidates(
    query_vectors: torch.Tensor, documents: dict, functions: list[dict], top_k: int,
) -> list[dict]:
    """同一代码记录的多个向量按最高余弦相似度归并。"""
    similarities = (query_vectors @ documents['vectors'].T).amax(dim=0)
    scores = {}
    for score, owner in zip(similarities.tolist(), documents['owners']):
        scores[owner] = max(scores.get(owner, -1.0), score)
    # 稳定排序让同分候选按源码位置排列，结果可重复核对。
    ordered = sorted(scores, key=lambda i: (-scores[i], functions[i]['key']['filePath'],
                                           functions[i]['key']['startLine'], functions[i]['key']['name']))
    return [{**functions[i]['key'], 'score': round(scores[i], 6)} for i in ordered[:top_k]]


def _canonical_symbol(name: str) -> str:
    """将跨语言标识符归一化为小写字母数字串，兼容蛇形与驼峰命名。"""
    return re.sub(r'[^a-z0-9]+', '', name.lower())


def _query_symbols(context: str) -> set[str]:
    """从目标公测上下文提取非通用标识符，用于补充召回候选。"""
    symbols: set[str] = set()
    for token in re.findall(r'\b[A-Za-z_]\w*\b', context):
        canonical = _canonical_symbol(token)
        if len(canonical) >= 3 and canonical not in COMMON_SYMBOLS:
            symbols.add(canonical)
    return symbols


def _rank_with_symbol_bonus(
    query_vectors: torch.Tensor, documents: dict, functions: list[dict],
    query_symbols: set[str], entry_symbols: dict[int, set[str]],
    *, limit: int = SOURCE_TEST_LIMIT,
) -> list[dict]:
    """保留向量前 top_k，并按目标公测符号名命中补充少量高相关候选。"""
    similarities = (query_vectors @ documents['vectors'].T).amax(dim=0)
    scores: dict[int, float] = {}
    for score, owner in zip(similarities.tolist(), documents['owners']):
        scores[owner] = max(scores.get(owner, -1.0), score)
    ordered = sorted(scores, key=lambda i: (-scores[i], functions[i]['key']['filePath'],
                                           functions[i]['key']['startLine'], functions[i]['key']['name']))
    selected = ordered[:limit]
    if query_symbols:
        picked = set(selected)
        bonus = [i for i in ordered[limit:]
                 if i not in picked and (entry_symbols.get(i, set()) & query_symbols)]
        selected.extend(bonus[:SYMBOL_BONUS_LIMIT])
    return [{**functions[i]['key'], 'score': round(scores[i], 6)} for i in selected]


def _business_symbol_tokens(record: dict) -> set[str]:
    """提取业务函数名称及限定名中的有效符号词，用于直接召回加权。"""
    tokens: set[str] = set()
    raw_names = [record['key']['name']]
    qualified = record['node'].get('qualifiedName') or ''
    if qualified:
        raw_names.extend(re.split(r'::|\.', qualified))
    for name in raw_names:
        canonical = _canonical_symbol(name)
        if len(canonical) >= 3 and canonical not in COMMON_SYMBOLS:
            tokens.add(canonical)
    return tokens


def _direct_business_fallback(
    batch_no: int,
    ref: dict,
    context: str,
    query_vectors: torch.Tensor,
    query_symbols: set[str],
    business_pool: list[dict],
    business_symbols: dict[int, set[str]],
    get_business_docs: Callable[[], dict],
    records: dict[IndexIdentity, dict],
    source_language: str,
    target_language: str,
) -> list[dict]:
    """当原测试无可用调用边或缺失原测试时，直接按向量与符号召回业务函数并核验。"""
    if not business_pool:
        return []
    ranked = _rank_with_symbol_bonus(
        query_vectors, get_business_docs(), business_pool, query_symbols,
        business_symbols, limit=DIRECT_BUSINESS_LIMIT,
    )
    candidates = [records[index_identity(row)]['key'] for row in ranked]
    logger.warning('原语言测试无业务调用边，启用业务函数直召回 batch=%s case=%s candidates=%s',
                   batch_no, ref, candidates)
    confirmed = verify_candidates(ref, context, candidates, records, source_language, target_language, [])
    if confirmed:
        return confirmed
    direct_hits = [
        candidate for candidate, hits in zip(candidates, _direct_call_evidence(context, candidates))
        if hits
    ]
    if direct_hits:
        picked = direct_hits[:DIRECT_FALLBACK_LIMIT]
        logger.warning('业务函数直召回核验未确认，按同名调用证据保底 batch=%s case=%s picked=%s',
                       batch_no, ref, picked)
        return picked
    if ranked and float(ranked[0].get('score', 0.0)) >= SOURCE_TEST_FALLBACK_MIN_SCORE:
        logger.warning('业务函数直召回核验未确认，按最高分 %.3f 保底采用 Top-1 batch=%s case=%s candidate=%s',
                       float(ranked[0]['score']), batch_no, ref, candidates[0])
        return [candidates[0]]
    return []


def _is_constructor_member(item: dict, type_name: str, language: str) -> bool:
    key = item['key']
    if language == 'Python':
        return key['name'] == '__init__'
    return item['node'].get('kind') == 'constructor' or key['name'] == type_name


def _type_constructors(
    type_key: dict, graph: CodeGraph, root: Path, language: str,
    records: dict[IndexIdentity, dict], test_files: set[str],
) -> tuple[list[dict], list[dict]]:
    """从实例化类型解析项目内构造器（含无显式定义时的基类构造器）。"""
    path = PurePosixPath(type_key['filePath'])
    if path.as_posix() in test_files or is_test_file(path):
        return [], []
    context = graph.type_context(root, type_key)
    direct = [
        records[index_identity(item['key'])]
        for item in context['members']
        if _is_constructor_member(item, type_key['name'], language)
        and index_identity(item['key']) in records
    ]
    if direct:
        return direct, []
    for base in context['bases']:
        if base['node']['kind'] not in {'class', 'struct', 'interface'}:
            continue
        base_key = base['key']
        base_path = PurePosixPath(base_key['filePath'])
        if base_path.as_posix() in test_files or is_test_file(base_path):
            continue
        base_context = graph.type_context(root, base_key)
        inherited = [
            records[index_identity(item['key'])]
            for item in base_context['members']
            if _is_constructor_member(item, base_key['name'], language)
            and index_identity(item['key']) in records
        ]
        if inherited:
            evidence = [{'kind': 'base_member', 'source': symbol_key(type_key), 'target': symbol_key(base_key)}]
            return inherited, evidence
    return [], []


def is_test_file(file):
    return (file.name == 'conftest.py' or
            any(part.lower() in {'test', 'tests', 'public_test', 'public_tests'} or
                part.lower().endswith('.tests') for part in file.parts[:-1]))


def source_tests(inventory: dict, language: str) -> list[dict]:
    """从索引识别原语言测试，包括测试文件中带断言的 C++ main。"""
    tests = []
    for record in inventory['functions']:
        key, node = record['key'], record['node']
        file = PurePosixPath(key['filePath'])
        standalone = language == 'C++' and (is_test_file(file) or 'test' in file.stem.lower()) and (
            key['name'].startswith('test_') or key['name'] == 'main'
            and re.search(r'\bassert\s*\(', code_text(record['source'], language)))
        if standalone or is_test(node, record['source'], key['filePath'], language):
            tests.append(record)
    return tests


def _symbol_record(
    target: dict, graph: CodeGraph, root: Path,
    records: dict[IndexIdentity, dict], test_files: set[str],
    symbols_cache: dict[str, list[dict]],
) -> dict | None:
    """为 getCallees().references 或无显式构造器的类补齐可核验记录。"""
    path = PurePosixPath(target['filePath'])
    if path.as_posix() in test_files or is_test_file(path):
        return None
    identity = index_identity(target)
    if identity in records:
        return records[identity]
    if path.as_posix() not in symbols_cache:
        symbols_cache[path.as_posix()] = graph.file_symbols(root, path.as_posix())['symbols']
    symbols = symbols_cache[path.as_posix()]
    entry = next((row for row in symbols if index_identity(row['key']) == identity), None)
    if entry is None:
        entry = next((row for row in symbols if symbol_identity(row['key']) == symbol_identity(target)), None)
    if entry is None:
        return None
    kind = entry['kind']
    if kind in _CONTAINER_DELEGATE_KINDS and entry.get('container'):
        return _symbol_record(entry['container'], graph, root, records, test_files, symbols_cache)
    key = index_key(entry['key'])
    record_id = index_identity(key)
    if record_id in records:
        return records[record_id]
    if kind in _CONTENT_KINDS:
        content = graph.content(root, node=key)
        node = content['node']
        source = content['source']
    elif kind in _FILE_RANGE_KINDS:
        lines = (root / key['filePath']).read_text(encoding='utf-8-sig').splitlines(keepends=True)
        source = ''.join(lines[entry['startLine'] - 1:entry['endLine']])
        node = {
            'id': key.get('symbolId') or f"{kind}:{key['filePath']}:{key['startLine']}",
            'kind': kind,
            'name': key['name'],
            'qualifiedName': entry.get('qualifiedName', key['name']),
            'filePath': key['filePath'],
            'startLine': entry['startLine'],
            'endLine': entry['endLine'],
        }
    else:
        return None
    record = {'key': key, 'node': node, 'source': source}
    records[record_id] = record
    return record


def _imported_non_function_symbols(
    file: str, source: str, language: str, graph: CodeGraph, root: Path,
    records: dict[IndexIdentity, dict], test_files: set[str],
    symbols_cache: dict[str, list[dict]],
) -> list[dict]:
    """借助上游 getFileImports 补齐跨文件导入的项目内非函数符号（常量/枚举/类型别名）。"""
    tokens = set(re.findall(r'\b[A-Za-z_]\w*\b', code_text(source, language)))
    results = []
    for item in graph.file_imports(root, file).get('imports', []):
        for binding in item.get('bindings', []):
            res = binding.get('resolution') or item.get('resolution') or {}
            if res.get('kind') != 'project':
                continue
            target_file = res.get('targetFilePath')
            local = binding.get('localName', '')
            imported = binding.get('importedName', '')
            if not target_file or not local or local not in tokens:
                continue
            if target_file not in symbols_cache:
                symbols_cache[target_file] = graph.file_symbols(root, target_file)['symbols']
            for sym in symbols_cache[target_file]:
                if sym['kind'] not in {'variable', 'constant', 'enum', 'enum_member', 'type_alias', 'union'}:
                    continue
                if sym['key']['name'] == imported or (local == imported and sym['key']['name'] in tokens):
                    rec = _symbol_record(sym['key'], graph, root, records, test_files, symbols_cache)
                    if rec is not None:
                        results.append(rec)
    return results


def source_business_calls(
    test: dict, graph: CodeGraph, root: Path, language: str,
    records: dict[IndexIdentity, dict], test_files: set[str],
    symbols_cache: dict[str, list[dict]] | None = None,
) -> tuple[list[dict], list[dict]]:
    """沿原测试及其辅助函数查找业务入口（含函数、构造器及非函数引用符号）。"""
    symbols_cache = symbols_cache if symbols_cache is not None else {}
    pending, seen, functions, evidence = [test], set(), [], []
    while pending:
        record = pending.pop()
        identity = index_identity(record['key'])
        if identity in seen:
            continue
        seen.add(identity)
        file = PurePosixPath(record['key']['filePath'])
        if file.as_posix() in test_files or is_test_file(file):
            response = graph.callees(root, record['node'])
            evidence.extend(call_evidence(record['key'], response))
            called_owners = set()
            for target in response['functions']:
                if (key := index_identity(target)) in records:
                    pending.append(records[key])
                    qn = records[key]['node'].get('qualifiedName', '')
                    if '::' in qn:
                        called_owners.add(qn.rsplit('::', 1)[0])
            for target in response['instantiates']:
                ctors, relations = _type_constructors(target, graph, root, language, records, test_files)
                if ctors:
                    pending.extend(ctors)
                    evidence.extend(relations)
                elif target['name'] not in called_owners:
                    if (type_record := _symbol_record(target, graph, root, records, test_files, symbols_cache)):
                        pending.append(type_record)
            for target in response['references']:
                if (ref_record := _symbol_record(target, graph, root, records, test_files, symbols_cache)):
                    pending.append(ref_record)
            pending.extend(_imported_non_function_symbols(
                file.as_posix(), record['source'], language, graph, root, records, test_files, symbols_cache,
            ))
        else:
            source = record['source']
            is_callable = record['node'].get('kind') in {'function', 'method', 'constructor'}
            if (source.strip() and not record['node'].get('isAbstract')
                    and (not is_callable or language == 'Python' or '{' in source or '=>' in source)):
                functions.append(record)
    return functions, evidence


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


SOURCE_TEST_FALLBACK_MIN_SCORE = 0.5


def verify_candidates(case, context, candidates, records, source_language, target_language, evidence):
    """使用已有函数原文核验候选，仅将有效编号转换回三元key。"""
    payload = {'source_language': source_language, 'target_language': target_language,
               'case': case, 'test_context': context, 'call_evidence': evidence,
               'candidates': [
                   {'number': number, 'key': symbol_key(candidate),
                    'qualified_name': records[index_identity(candidate)]['node'].get('qualifiedName', candidate['name']),
                    'source': records[index_identity(candidate)]['source']}
                   for number, candidate in enumerate(candidates, 1)]}
    selected, usage = review_numbers(MAPPING_REVIEW_PROMPT, payload, len(candidates), '映射')
    if not selected:
        # 首次为空不直接放弃：补上同名调用证据，要求模型逐候选判定以避免整体弃权。
        direct = _direct_call_evidence(context, candidates)
        payload['candidates'] = [
            {**candidate, 'direct_call_evidence': hits}
            for candidate, hits in zip(payload['candidates'], direct, strict=True)
        ]
        selected, usage = _reconfirm_candidates(
            MAPPING_RECONFIRM_PROMPT, payload, len(candidates), '映射二次核验', case,
        )
        if not selected:
            return []
    result = [index_key(candidates[i - 1]) for i in selected]
    logger.info('映射核验完成 case=%s selected=%s usage=%s', case, result, usage)
    return result


def verify_source_tests(case, context, shortlist, results, records, source_language, target_language):
    """核验召回的原语言测试；首次为空时逐条复核，仍为空且高分时兜底采用 Top-1。"""
    payload = {'source_language': source_language, 'target_language': target_language,
               'case': case, 'test_context': context, 'source_tests': [
                   {'number': i, 'key': symbol_key(test), 'source': records[index_identity(test)]['source'],
                    'business_entries': [r['node'].get('qualifiedName', r['key']['name']) for r in entries],
                    'call_evidence': evidence}
                   for i, (test, (entries, evidence)) in enumerate(zip(shortlist, results), 1)]}
    selected, _ = review_numbers(SOURCE_TEST_REVIEW_PROMPT, payload, len(shortlist), '原测试')
    if not selected and shortlist:
        selected, _ = _reconfirm_candidates(
            SOURCE_TEST_RECONFIRM_PROMPT, payload, len(shortlist), '原测试二次核验', case,
        )
        if not selected:
            top_score = float(shortlist[0].get('score', 0.0))
            if top_score >= SOURCE_TEST_FALLBACK_MIN_SCORE:
                logger.warning('原测试二次核验仍未确认候选，按最高分 %.3f 兜底采用 Top-1 原测试 case=%s test=%s',
                               top_score, case, symbol_key(shortlist[0]))
                return [shortlist[0]]
            return []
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
) -> tuple[list[int], dict | None]:
    """首次核验为空时的统一逐候选复核，回复无效或仍为空时放弃该阶段。"""
    messages = build_messages(prompt, payload)
    try:
        selected, response = llm.request_with_feedback(
            messages, lambda reply: parse_reconfirm_decisions(reply, count), f'{stage} case={case}', max_retries=2,
        )
    except OSError as exc:
        exc.add_note(f'{stage}调用失败 case={case}')
        raise
    except ValueError as exc:
        # 二次核验自身回复无效时不再上抛，避免把可继续的映射流程整体中断。
        logger.warning('%s回复无效，放弃本次复核 case=%s：%s', stage, case, exc)
        return [], None
    if not selected:
        logger.warning('%s仍未确认候选 case=%s', stage, case)
    return selected, response.get('usage')


def reconfirm_numbers(payload: dict, count: int, case) -> tuple[list[int], dict | None]:
    """兼容原有映射二次核验入口。"""
    return _reconfirm_candidates(MAPPING_RECONFIRM_PROMPT, payload, count, '映射二次核验', case)


def review_numbers(prompt: str, payload: dict, count: int, stage: str) -> tuple[list[int], dict | None]:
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
    if not selected:
        logger.warning('%s核验未确认候选 case=%s', stage, case)
    return selected, response.get('usage')


def _map_case(
    batch_no: int,
    ref: dict,
    context: str,
    shortlist: list[dict],
    records: dict[IndexIdentity, dict],
    business_functions: Callable[[IndexIdentity], tuple[list[dict], list[dict]]],
    source_language: str,
    target_language: str,
    direct_fallback: Callable[[], list[dict]] | None = None,
) -> list[dict]:
    """按原测试的业务调用候选，确认目标测试实际覆盖的源函数。"""
    results = [business_functions(index_identity(test)) for test in shortlist]
    entry_sets = [{index_identity(r['key']) for r in items} for items, _ in results]
    if not any(entry_sets):
        logger.warning('原语言测试未定位到候选业务函数 case=%s source_tests=%s', ref, shortlist)
        return direct_fallback() if direct_fallback is not None else []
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
        return []
    candidates = [records[key]['key'] for key in sorted(keys)]
    logger.info('映射候选 batch=%s case=%s source_tests=%s candidates=%s', batch_no, ref, matches, candidates)
    return verify_candidates(ref, context, candidates, records, source_language, target_language, evidence)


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
    originals = source_tests(inventory, service.source)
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
        check_snapshot(analysis['snapshot'])
        return {batch_no: [] for batch_no in batches}
    if not originals:
        logger.warning('映射未识别到原语言测试，启用业务函数直召回 root=%s', inventory['root'])
    root = Path(inventory['root'])
    symbols_cache: dict[str, list[dict]] = {}

    @cache
    def business_functions(key: IndexIdentity) -> tuple[list[dict], list[dict]]:
        return source_business_calls(
            records[key], service.graph, root, service.source, records, test_files, symbols_cache,
        )

    # 存在有业务入口的原测试时过滤空候选，避免挤占向量召回名额；全为空时保留原清单以维持完整快照核验。
    with_entries = [record for record in originals if business_functions(index_identity(record['key']))[0]]
    usable = with_entries or originals

    if service._embedding_model is None:
        settings = service.config['mapping']
        service._embedding_model = JinaEmbeddings(settings['model_path'], settings=settings)
    encoder = service._embedding_model
    test_documents = encoder.encode([record['source'] for record in usable], query=False) if usable else None
    business_documents: dict | None = None

    def get_business_docs() -> dict:
        nonlocal business_documents
        if business_documents is None:
            business_documents = encoder.encode([record['source'] for record in business_pool], query=False)
        return business_documents

    business_symbols = {index: _business_symbol_tokens(record) for index, record in enumerate(business_pool)}
    queries = [test_context(analysis, cases[identity], service.graph) for identity in identities]
    encoded_queries = encoder.encode(queries, query=True)
    query_indices = {identity: index for index, identity in enumerate(identities)}
    entry_symbols = {
        index: {
            canonical
            for entry in business_functions(index_identity(record['key']))[0]
            if len(canonical := _canonical_symbol(entry['key']['name'])) >= 3
            and canonical not in COMMON_SYMBOLS
        }
        for index, record in enumerate(usable)
    }

    public_counts = Counter(symbol_identity(record['key']) for record in records.values())
    mapped = {}
    for batch_no, batch_refs in batches.items():
        selected = {}
        for ref in batch_refs:
            index = query_indices[reference_identity(ref)]
            vectors = encoded_queries['vectors'][
                [i for i, owner in enumerate(encoded_queries['owners']) if owner == index]
            ]
            q_symbols = _query_symbols(queries[index])
            direct_fallback = lambda: _direct_business_fallback(
                batch_no, ref, queries[index], vectors, q_symbols, business_pool,
                business_symbols, get_business_docs, records, service.source, service.target,
            )
            check_snapshot(analysis['snapshot'])
            check_snapshot(inventory['snapshot'])
            if test_documents is None:
                matches = direct_fallback()
            else:
                shortlist = _rank_with_symbol_bonus(
                    vectors, test_documents, usable, q_symbols, entry_symbols,
                )
                matches = _map_case(
                    batch_no, ref, queries[index], shortlist, records, business_functions,
                    service.source, service.target, direct_fallback=direct_fallback,
                )
            selected.update((index_identity(key), key) for key in matches)
        unique_keys = {}
        for key in selected.values():
            if public_counts[symbol_identity(key)] > 1:
                raise ValueError(f'业务入口的三元定位键无法区分同名节点：{symbol_key(key)}')
            unique_keys.setdefault(symbol_identity(key), symbol_key(key))
        mapped[batch_no] = list(unique_keys.values())
    check_snapshot(analysis['snapshot'])
    check_snapshot(inventory['snapshot'])
    return mapped
