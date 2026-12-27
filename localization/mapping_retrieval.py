"""Embedding encoder, normalized symbol extraction, and hybrid retrieval."""

import logging
import re
from collections.abc import Iterable
from pathlib import Path

import torch
from torch.nn import functional as F
from transformers import AutoModel, AutoTokenizer

logger = logging.getLogger(__name__)
CHUNK_OVERLAP = 256
SOURCE_TEST_LIMIT = 3
SYMBOL_BONUS_LIMIT = 2
DIRECT_BUSINESS_LIMIT = 5
COMMON_SYMBOLS = {
    "test",
    "assert",
    "true",
    "false",
    "none",
    "null",
    "self",
    "this",
    "super",
    "class",
    "struct",
    "interface",
    "public",
    "private",
    "protected",
    "static",
    "void",
    "return",
    "import",
    "from",
    "using",
    "include",
    "string",
    "str",
    "int",
    "bool",
    "float",
    "list",
    "dict",
    "set",
    "map",
    "vec",
    "option",
    "result",
    "error",
    "exception",
    "value",
    "object",
    "args",
    "kwargs",
    "expected",
    "actual",
    "run",
    "get",
    "new",
    "init",
    "main",
    "setup",
    "teardown",
}


class JinaEmbeddings:
    """Load embedding weights once per instance and encode chunk by chunk to limit VRAM use."""

    def __init__(self, model_path: str | Path, *, settings: dict) -> None:
        self.query_prompt = settings["query_prompt"]
        self.document_prompt = settings["document_prompt"]
        self.max_length = settings["max_length"]
        path = Path(model_path).expanduser().resolve(strict=True)
        self.device = torch.device("cuda" if torch.cuda.is_available() else "cpu")
        self.tokenizer = AutoTokenizer.from_pretrained(path, local_files_only=True, padding_side="left")
        self.model = (
            AutoModel.from_pretrained(
                path,
                local_files_only=True,
                dtype=torch.float16 if self.device.type == "cuda" else torch.float32,
                attn_implementation="sdpa",
            )
            .to(self.device)
            .eval()
        )
        logger.info("Loaded Jina embedding model device=%s path=%s", self.device, path)

    def encode(self, texts: list[str], *, query: bool) -> dict:
        """Return normalized embeddings and owner indices, chunking long inputs with overlap."""
        prompt = self.query_prompt if query else self.document_prompt
        prefix = self.tokenizer.encode(prompt, add_special_tokens=False)
        if type(self.max_length) is not int or self.max_length <= len(prefix) + CHUNK_OVERLAP:
            raise ValueError("mapping.max_length must be an int greater than len(prefix) + CHUNK_OVERLAP")
        capacity = self.max_length - len(prefix)
        vectors, owners = [], []
        with torch.inference_mode():
            for index, text in enumerate(texts):
                tokens = self.tokenizer.encode(text, add_special_tokens=False)
                if not tokens:
                    raise ValueError("Input text for embedding cannot be empty")
                # Overlap consecutive chunks so calls or assertions straddling boundaries stay intact.
                offset = 0
                while offset < len(tokens):
                    part = prefix + tokens[offset : offset + capacity]
                    input_ids = torch.tensor([part], dtype=torch.long, device=self.device)
                    attention_mask = torch.ones_like(input_ids)
                    output = self.model(input_ids=input_ids, attention_mask=attention_mask, use_cache=False)
                    # Use the last token hidden state as recommended by the Jina code embedding model.
                    vector = F.normalize(output.last_hidden_state[:, -1].float(), p=2, dim=1)
                    vectors.append(vector.cpu())
                    owners.append(index)
                    del output, input_ids, attention_mask, vector
                    if offset + capacity >= len(tokens):
                        break
                    offset += capacity - CHUNK_OVERLAP
        return {"vectors": torch.cat(vectors), "owners": owners}


def _canonical_symbol(name: str) -> str:
    """Normalize cross-language identifiers to lowercase alphanumerics (snake/camel tolerant)."""
    return re.sub(r"[^a-z0-9]+", "", name.lower())


def _extract_symbol_tokens(names: Iterable[str]) -> set[str]:
    """Normalize identifiers and drop short or overly generic tokens."""
    tokens: set[str] = set()
    for name in names:
        canonical = _canonical_symbol(name)
        if len(canonical) >= 3 and canonical not in COMMON_SYMBOLS:
            tokens.add(canonical)
    return tokens


def _query_symbols(context: str) -> set[str]:
    """Extract distinctive identifiers from target public-test context."""
    return _extract_symbol_tokens(re.findall(r"\b[A-Za-z_]\w*\b", context))


def _rank_with_symbol_bonus(
    query_vectors: torch.Tensor,
    documents: dict,
    functions: list[dict],
    query_symbols: set[str],
    entry_symbols: dict[int, set[str]],
    *,
    limit: int = SOURCE_TEST_LIMIT,
) -> list[dict]:
    """Keep top-K embedding matches and append a few symbol-overlap bonus candidates."""
    similarities = (query_vectors @ documents["vectors"].T).amax(dim=0)
    scores: dict[int, float] = {}
    for score, owner in zip(similarities.tolist(), documents["owners"], strict=True):
        scores[owner] = max(scores.get(owner, -1.0), score)
    ordered = sorted(
        scores,
        key=lambda i: (
            -scores[i],
            functions[i]["key"]["filePath"],
            functions[i]["key"]["startLine"],
            functions[i]["key"]["name"],
        ),
    )
    selected = ordered[:limit]
    if query_symbols:
        picked = set(selected)
        bonus = [i for i in ordered[limit:] if i not in picked and (entry_symbols.get(i, set()) & query_symbols)]
        selected.extend(bonus[:SYMBOL_BONUS_LIMIT])
    return [{**functions[i]["key"], "score": round(scores[i], 6)} for i in selected]


def _business_symbol_tokens(record: dict) -> set[str]:
    """Extract symbol tokens from a business entry's name and qualified name."""
    qualified = record["node"].get("qualifiedName") or ""
    parts = re.split(r"::|\.", qualified) if qualified else []
    return _extract_symbol_tokens([record["key"]["name"], *parts])
