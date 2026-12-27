"""Batch source/test context slicing (with budget check) and output contract validation."""

from pathlib import Path

from localization.codegraph import symbol_identity, symbol_key
from localization.file_context import SourceText
from localization.llm import ReplyFormatError, json_response

from .file_tools import SOURCE_LAYOUTS, create_file, edit_file

MAX_RESOURCE_TEXT_BYTES = 16_384
MAX_SOURCE_CONTEXT_CHARS = 60_000


def _validated_span(
    row: dict,
    source_root: Path,
    language: str,
    file_lines: dict[str, list[str]],
) -> tuple[str, int, int]:
    """Validate one source range and cache its file's line list."""
    key = symbol_key(row)
    name, first, last = key["filePath"], key["startLine"], row["endLine"]
    if type(last) is not int or last < first:
        raise ValueError(f"Invalid source line range: {row}")
    if name not in file_lines:
        path = (source_root / name).resolve(strict=True)
        if not path.is_relative_to(source_root):
            raise ValueError(f"Source path escapes source repository root: {name}")
        file_lines[name] = SourceText(path.read_bytes(), language == "Python").text.splitlines(keepends=True)
    if last > len(file_lines[name]):
        raise ValueError(f"Source line range out of bounds: {name}:{first}-{last}")
    return name, first, last


def _merge_spans(spans: list[tuple[int, int]]) -> list[list[int]]:
    """Sort spans by start line and merge overlapping ranges."""
    merged: list[list[int]] = []
    for first, last in sorted(spans):
        if merged and first <= merged[-1][1]:
            merged[-1][1] = max(merged[-1][1], last)
        else:
            merged.append([first, last])
    return merged


def source_blocks(
    source_root: Path,
    ranges: dict,
    language: str,
    *,
    max_chars: int = MAX_SOURCE_CONTEXT_CHARS,
) -> list[dict]:
    """Extract source blocks for entries and project dependencies; fail when over character budget."""
    file_lines: dict[str, list[str]] = {}
    spans_by_file: dict[str, list[tuple[int, int]]] = {}
    for row in (*ranges["entry_units"], *ranges["dependencies"]["project"]):
        name, first, last = _validated_span(row, source_root, language, file_lines)
        spans_by_file.setdefault(name, []).append((first, last))

    blocks = []
    total_chars = 0
    for name in sorted(spans_by_file):
        lines = file_lines[name]
        for first, last in _merge_spans(spans_by_file[name]):
            text = "".join(lines[first - 1 : last])
            total_chars += len(text)
            blocks.append({"filePath": name, "startLine": first, "endLine": last, "source": text})
    if total_chars > max_chars:
        raise ValueError(
            f"Source context exceeds the {max_chars}-character budget (actual {total_chars} characters); "
            "split batches more finely or inspect dependency slices"
        )
    return blocks


def test_texts(
    project: Path,
    test_paths: list[Path],
    language: str,
    case_paths: set[str],
) -> dict[str, str]:
    """Collect assembled test sources and small decodable UTF-8 resource files for the prompt."""
    source_extensions = {
        extension for layout in SOURCE_LAYOUTS.values() for suffixes in layout.values() for extension in suffixes
    }
    texts = {}
    for path in test_paths:
        name = path.relative_to(project).as_posix()
        raw = path.read_bytes()
        if path.suffix.lower() in source_extensions or name in case_paths:
            texts[name] = SourceText(raw, language == "Python" and path.suffix == ".py").text
        elif b"\0" not in raw and len(raw) <= MAX_RESOURCE_TEXT_BYTES:
            try:
                texts[name] = raw.decode("utf-8")
            except UnicodeDecodeError:
                # Binary resources remain copied verbatim in the target project.
                continue
    return texts


def validated_files(
    response: dict,
    project: Path,
    language: str,
    entries: list[dict],
    target_files: dict[str, str],
) -> tuple[dict[Path, bytes], list[dict]]:
    """Validate the incremental protocol (create_files + edits) and produce final file bytes."""
    payload = json_response(response)
    if set(payload) != {"create_files", "edits", "implemented"}:
        raise ReplyFormatError("Reply must contain exactly create_files, edits, and implemented")
    create_files_arg, edits_arg = payload["create_files"], payload["edits"]
    if not isinstance(create_files_arg, dict):
        raise ReplyFormatError("create_files must be a dict mapping target paths to complete source strings")
    if not isinstance(edits_arg, list):
        raise ReplyFormatError("edits must be a list of search/replace objects")

    grouped_edits: dict[str, list[dict]] = {}
    for item in edits_arg:
        if (
            not isinstance(item, dict)
            or set(item) != {"path", "search", "replace"}
            or not isinstance(item["path"], str)
            or not item["path"]
        ):
            raise ReplyFormatError(
                "Each item in edits must contain exactly path, search, and replace, with a non-empty string path"
            )
        grouped_edits.setdefault(item["path"], []).append(item)

    overlap = set(create_files_arg) & set(grouped_edits)
    if overlap:
        raise ReplyFormatError(f"Same path cannot appear in both create_files and edits: {sorted(overlap)}")

    if not target_files:
        if grouped_edits:
            raise ReplyFormatError("No existing business files exist in the first batch; edits must be []")
        if not any(isinstance(source, str) and source.strip() for source in create_files_arg.values()):
            raise ReplyFormatError("First batch must return at least one non-empty business source file")

    produced: dict[Path, bytes] = {}
    existing_paths = set(target_files)
    for name, source in create_files_arg.items():
        target, raw = create_file(name, source, project=project, language=language, existing_paths=existing_paths)
        produced[target] = raw
    for name, path_edits in grouped_edits.items():
        target, raw = edit_file(name, path_edits, project=project, language=language, target_files=target_files)
        produced[target] = raw
    if any(parent in produced for target in produced for parent in target.parents):
        raise ReplyFormatError("A returned business path is used as both a file and a directory")

    implemented = payload["implemented"]
    if not isinstance(implemented, list):
        raise ReplyFormatError("implemented must be a list of source symbol keys")
    known_entries = {symbol_identity(key) for key in entries}
    confirmed, valid_implemented = set(), []
    for item in implemented:
        if (
            not isinstance(item, dict)
            or set(item) != {"name", "filePath", "startLine"}
            or not isinstance(item["name"], str)
            or not isinstance(item["filePath"], str)
            or type(item["startLine"]) is not int
        ):
            raise ReplyFormatError(
                f"Each implemented item must be a source key containing name, filePath, and startLine: {item!r}"
            )
        try:
            key = symbol_key(item)
        except ValueError as exc:
            raise ReplyFormatError(f"Invalid implemented symbol key: {exc}") from exc
        identity = symbol_identity(key)
        if identity not in known_entries:
            raise ReplyFormatError(f"implemented contains an entry not in this batch's source_entries: {key}")
        if identity in confirmed:
            raise ReplyFormatError(f"implemented contains duplicate entry: {key}")
        confirmed.add(identity)
        valid_implemented.append(key)
    return produced, valid_implemented
