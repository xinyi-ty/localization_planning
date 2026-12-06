"""向量嵌入加载、符号词提取与相似度混合检索。"""
from collections.abc import Iterable
import logging
from pathlib import Path
import re

import torch
from torch.nn import functional as F
from transformers import AutoModel, AutoTokenizer

from .config import load_config


logger = logging.getLogger(__name__)
CHUNK_OVERLAP = 256
SOURCE_TEST_LIMIT = 3
SYMBOL_BONUS_LIMIT = 2
DIRECT_BUSINESS_LIMIT = 5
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

def _canonical_symbol(name: str) -> str:
    """将跨语言标识符归一化为小写字母数字串，兼容蛇形与驼峰命名。"""
    return re.sub(r'[^a-z0-9]+', '', name.lower())


def _extract_symbol_tokens(names: Iterable[str]) -> set[str]:
    """统一归一化标识符并过滤过短词与通用关键字。"""
    tokens: set[str] = set()
    for name in names:
        canonical = _canonical_symbol(name)
        if len(canonical) >= 3 and canonical not in COMMON_SYMBOLS:
            tokens.add(canonical)
    return tokens


def _query_symbols(context: str) -> set[str]:
    """从目标公测上下文提取非通用标识符，用于补充召回候选。"""
    return _extract_symbol_tokens(re.findall(r'\b[A-Za-z_]\w*\b', context))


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
    qualified = record['node'].get('qualifiedName') or ''
    parts = re.split(r'::|\.', qualified) if qualified else []
    return _extract_symbol_tokens([record['key']['name'], *parts])


class _CandidateRetriever:
    """按需懒编码候选源码并执行向量+符号加权检索。"""

    def __init__(self, encoder: JinaEmbeddings, pool: list[dict], symbol_map: dict[int, set[str]]) -> None:
        self._encoder = encoder
        self._pool = pool
        self._symbol_map = symbol_map
        self._documents: dict | None = None

    @property
    def is_empty(self) -> bool:
        return not self._pool

    def rank(self, query_vectors: torch.Tensor, query_symbols: set[str], *, limit: int) -> list[dict]:
        if not self._pool:
            return []
        if self._documents is None:
            self._documents = self._encoder.encode([r['source'] for r in self._pool], query=False)
        return _rank_with_symbol_bonus(
            query_vectors, self._documents, self._pool, query_symbols, self._symbol_map, limit=limit,
        )
