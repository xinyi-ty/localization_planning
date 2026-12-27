"""Shared source decoding, lexical masking, and file snapshots across pipeline stages."""

from __future__ import annotations

import hashlib
import io
import re
import tokenize
from collections.abc import Iterable
from pathlib import Path

from .config import files_under


class SourceText:
    """Decode raw bytes while preserving original encoding for prompts and write-back."""

    def __init__(self, raw: bytes, python=False):
        # Detect Python encoding cookies and UTF-8 BOM consistently to preserve byte offsets.
        self.encoding = tokenize.detect_encoding(io.BytesIO(raw).readline)[0] if python else "utf-8"
        self.text = raw.decode(self.encoding)


def create_snapshot(root: str | Path, roots: Iterable[str | Path]) -> dict:
    """Snapshot files under roots (relative to root) using SHA-256 digests."""
    root = Path(root).resolve(strict=True)
    roots = [Path(p).resolve(strict=True) for p in roots]
    if any(not p.is_dir() or not p.is_relative_to(root) for p in roots):
        raise ValueError("Snapshot directory does not exist or escapes root")
    return {
        "root": str(root),
        "roots": [p.relative_to(root).as_posix() for p in roots],
        "files": {
            p.relative_to(root).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest()
            for directory in roots
            for p in files_under(directory)
        },
    }


def snapshot_roots(snapshot: dict) -> list[Path]:
    root = Path(snapshot["root"]).resolve()
    return [(root / p).resolve() for p in snapshot.get("roots", ["."])]


def check_snapshot(snapshot: dict, *, roots: Iterable[Path] | None = None) -> None:
    """Verify file inventory and SHA-256 hashes; abort if inputs changed."""
    root = Path(snapshot["root"])
    roots = roots or snapshot_roots(snapshot)
    if any(not p.is_dir() or not p.is_relative_to(root) for p in roots):
        raise ValueError("SOURCE_CHANGED: snapshot directory missing or escapes root")
    current = {p.relative_to(root).as_posix(): p for public in roots for p in files_under(public)}
    if set(current) != set(snapshot["files"]):
        raise ValueError("SOURCE_CHANGED: input file inventory changed")
    for name, digest in snapshot["files"].items():
        if hashlib.sha256(current[name].read_bytes()).hexdigest() != digest:
            raise ValueError("SOURCE_CHANGED: input file modified: " + name)


def prompt_files(analysis: dict, paths: Iterable[str]) -> list[dict]:
    """Build full-file prompt views anchored at line 1 of the original project."""
    names = list(dict.fromkeys(paths))
    if any(name not in analysis["files"] or "source" not in analysis["files"][name] for name in names):
        raise ValueError("Requested prompt source file is not in the current analysis snapshot")
    return [{"filePath": name, "startLine": 1, "source": analysis["files"][name]["source"]} for name in names]


def python_statements(text: str) -> list[list[tokenize.TokenInfo]]:
    """Group Python tokens into logical statements to preserve multi-line headers."""
    result, current = [], []
    for token in tokenize.generate_tokens(io.StringIO(text).readline):
        if token.type == tokenize.NEWLINE:
            if current:
                result.append(current)
                current = []
        elif token.type not in {tokenize.COMMENT, tokenize.NL, tokenize.INDENT, tokenize.DEDENT, tokenize.ENDMARKER}:
            current.append(token)
    return result


_CODE_MASKS = {
    "Python": (
        r'(?:[rRbBuUfF]{0,2})(?:"""[\s\S]*?"""|\x27\x27\x27[\s\S]*?\x27\x27\x27'
        r'|"(?:\\.|[^"\\\n])*"|\x27(?:\\.|[^\x27\\\n])*\x27)|\#[^\n]*'
    ),
    "Rust": (
        r'/\*[\s\S]*?\*/|//[^\n]*|b?r(#*)"[\s\S]*?"\1'
        r'|b?"(?:\\.|[^"\\])*"|b?\x27(?:\\[^\x27\n]+|[^\x27\\\n])\x27'
    ),
    "C++": (
        r'/\*[\s\S]*?\*/|//[^\n]*|R"([^(]*)\([\s\S]*?\)\1"'
        r'|"(?:\\.|[^"\\\n])*"|(?<![0-9A-Za-z_])\x27(?:\\[^\x27\n]+|[^\x27\\\n])\x27'
    ),
    "C#": (
        r'/\*[\s\S]*?\*/|//[^\n]*|@"(?:""|[^"])*"'
        r'|"(?:\\.|[^"\\\n])*"|\x27(?:\\.|[^\x27\\\n])*\x27'
    ),
    "Java": (
        r'/\*[\s\S]*?\*/|//[^\n]*|"""[\s\S]*?"""'
        r'|"(?:\\.|[^"\\\n])*"|\x27(?:\\.|[^\x27\\\n])*\x27'
    ),
}


def code_text(source: str, language: str) -> str:
    """Blank comments and string literals while preserving line numbers and Rust lifetimes / C++ digit separators."""
    pattern = _CODE_MASKS.get(language, _CODE_MASKS["Java"])
    return re.sub(pattern, lambda match: re.sub(r"[^\n]", " ", match[0]), source)
