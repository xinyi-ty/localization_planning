"""Sandboxed create_file and search/replace edit_file helpers for incremental translation."""
from pathlib import Path, PurePosixPath
import re

from localization.llm import ReplyFormatError


# Allowed production source layouts matching build configurations. Python modules may live at root or in packages.
SOURCE_LAYOUTS = {
    "Python": {".": {".py"}},
    "Java": {"src/main/java": {".java"}},
    "C#": {"src": {".cs"}},
    "C++": {"src": {".cpp", ".cc", ".cxx", ".h", ".hpp", ".hh", ".hxx"},
            "include": {".h", ".hpp", ".hh", ".hxx"}},
    "Rust": {"src": {".rs"}},
}

READONLY_DIRS = {"public_test", "public_tests", "tests"}
_FENCE_RE = re.compile(r"```[^\r\n]*\r?\n.*?\r?\n[ \t]*```", re.DOTALL)


def iter_business_files(root: Path, language: str) -> list[Path]:
    """Scan business source files under root, excluding read-only test dirs, hidden dirs, and indexes."""
    skip_dirs = READONLY_DIRS | {".git", ".codegraph"}
    found: set[Path] = set()
    for root_name, suffixes in SOURCE_LAYOUTS[language].items():
        base = root if root_name == "." else root / root_name
        if not base.is_dir():
            continue
        for path in base.rglob("*"):
            if not path.is_file() or path.suffix not in suffixes:
                continue
            rel = path.relative_to(root)
            if any(part in skip_dirs or part.startswith(".") for part in rel.parts):
                continue
            found.add(rel)
    return sorted(found)


def _validate_source_path(name: str, project: Path, language: str) -> Path:
    """Validate path format, language layout rules, and sandbox containment."""
    if not isinstance(name, str) or not name:
        raise ReplyFormatError(f"Business source path must be a non-empty string: {name!r}")
    path = PurePosixPath(name)
    if (path.is_absolute() or path.as_posix() != name
            or any(part.startswith(".") for part in path.parts)
            or any(char in name for char in "\\:\0")):
        raise ValueError(f"Business source path violates {language} project layout: {name!r}")
    if path.parts[0] in READONLY_DIRS:
        raise ReplyFormatError(
            f"Creating or editing files under read-only test directories {sorted(READONLY_DIRS)} "
            f"is forbidden; output only {language} business source files: {name!r}"
        )
    if not any(path.is_relative_to(root) and path.suffix in suffixes
               for root, suffixes in SOURCE_LAYOUTS[language].items()):
        layout_desc = "; ".join(
            f"{root}: {sorted(suffixes)}"
            for root, suffixes in sorted(SOURCE_LAYOUTS[language].items())
        )
        raise ReplyFormatError(
            f"Business source path violates {language} production layout ({layout_desc}; "
            "do not create or edit build, script, or test files such as CMakeLists.txt, "
            f"pom.xml, Cargo.toml, or .csproj): {name!r}"
        )
    target = project / path
    if (not target.resolve().is_relative_to(project)
            or target.is_symlink()
            or any(parent.is_file() for parent in target.parents if parent != project)):
        raise ValueError(f"Business source path conflicts with existing project or batch outputs: {name!r}")
    return target


def _check_source_text(name: str, source: object, language: str) -> str:
    """Ensure source is a string without surrounding Markdown fences and non-empty (except __init__.py)."""
    if not isinstance(source, str):
        raise ReplyFormatError(f"Business source must be a string: {name!r}")
    if _FENCE_RE.fullmatch(source.strip()):
        raise ReplyFormatError(f"Business source must not contain Markdown code fences: {name!r}")
    empty_package = language == "Python" and PurePosixPath(name).name == "__init__.py"
    if not source.strip() and not empty_package:
        raise ReplyFormatError(f"Business source is empty: {name!r}")
    return source


def create_file(
    name: str,
    source: object,
    *,
    project: Path,
    language: str,
    existing_paths: set[str],
) -> tuple[Path, bytes]:
    """Create a new target business source file; reject existing or conflicting paths."""
    target = _validate_source_path(name, project, language)
    if name in existing_paths:
        raise ReplyFormatError(f"File already exists; use edits instead of create_files: {name!r}")
    if target.exists():
        raise ValueError(f"Business source path conflicts with existing project or batch outputs: {name!r}")
    text = _check_source_text(name, source, language)
    return target, text.encode("utf-8")


def _apply_single_edit(name: str, content: str, search: str, replace: str) -> str:
    """Apply one search/replace edit: exact match first, then unique trailing-whitespace fallback."""
    if not isinstance(search, str) or not search or not isinstance(replace, str):
        raise ReplyFormatError(f"Edit for {name!r} must provide a non-empty search string and a replace string")
    count = content.count(search)
    if count == 1:
        return content.replace(search, replace, 1)
    if count > 1:
        hit_lines = []
        start = 0
        while (pos := content.find(search, start)) != -1:
            hit_lines.append(str(content.count(chr(10), 0, pos) + 1))
            start = pos + len(search)
        raise ReplyFormatError(
            f"search snippet in {name!r} matched {count} times (lines {', '.join(hit_lines)}); "
            "include more surrounding lines for a unique match"
        )

    # Trailing-whitespace-tolerant fallback: normalize newlines and compare rstrip()-ed slices.
    newline = "\r\n" if "\r\n" in content and "\n" not in content.replace("\r\n", "") else "\n"
    content_lines = content.replace("\r\n", "\n").split("\n")
    search_lines = search.replace("\r\n", "\n").split("\n")
    stripped_content = [line.rstrip() for line in content_lines]
    stripped_search = [line.rstrip() for line in search_lines]
    width = len(stripped_search)
    hits = [i for i in range(len(stripped_content) - width + 1)
            if stripped_content[i:i + width] == stripped_search]
    if len(hits) == 1:
        idx = hits[0]
        replace_lines = replace.replace("\r\n", "\n").split("\n")
        merged = content_lines[:idx] + replace_lines + content_lines[idx + width:]
        return newline.join(merged)
    if len(hits) > 1:
        hit_lines = ", ".join(str(idx + 1) for idx in hits)
        raise ReplyFormatError(
            f"search snippet in {name!r} matched {len(hits)} times (lines {hit_lines}); "
            "include more surrounding lines for a unique match"
        )
    raise ReplyFormatError(
        f"No matching search snippet found in {name!r}; copy 2-3 verbatim lines of context from target_files"
    )


def edit_file(
    name: str,
    edits: list[dict],
    *,
    project: Path,
    language: str,
    target_files: dict[str, str],
) -> tuple[Path, bytes]:
    """Apply an ordered sequence of search/replace edits to an existing business file."""
    target = _validate_source_path(name, project, language)
    if name not in target_files:
        if target.exists():
            raise ValueError(f"Business source path conflicts with existing project or batch outputs: {name!r}")
        raise ReplyFormatError(f"File does not exist yet; use create_files instead of edits: {name!r}")
    if not target.is_file():
        raise ValueError(f"Business source path conflicts with existing project or batch outputs: {name!r}")
    current = target_files[name]
    for item in edits:
        current = _apply_single_edit(name, current, item["search"], item["replace"])
    _check_source_text(name, current, language)
    return target, current.encode("utf-8")
