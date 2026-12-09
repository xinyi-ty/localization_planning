"""批次源码与测试文本切片（含预算裁剪）及产出文件格式/安全合同校验。"""
import logging
from pathlib import Path

from localization.codegraph import symbol_identity, symbol_key
from localization.file_context import SourceText
from localization.llm import ReplyFormatError, json_response

from .file_tools import SOURCE_LAYOUTS, create_file, edit_file


logger = logging.getLogger(__name__)
MAX_RESOURCE_TEXT_BYTES = 16_384
MAX_SOURCE_CONTEXT_CHARS = 60_000


def _validated_span(
    row: dict, source_root: Path, language: str, file_lines: dict[str, list[str]],
) -> tuple[str, int, int]:
    """校验单条源码范围并缓存对应文件行序列。"""
    key = symbol_key(row)
    name, first, last = key["filePath"], key["startLine"], row["endLine"]
    if type(last) is not int or last < first:
        raise ValueError(f"源码行范围无效：{row}")
    if name not in file_lines:
        path = (source_root / name).resolve(strict=True)
        if not path.is_relative_to(source_root):
            raise ValueError(f"源码路径越过源工程：{name}")
        file_lines[name] = SourceText(path.read_bytes(), language == "Python").text.splitlines(keepends=True)
    if last > len(file_lines[name]):
        raise ValueError(f"源码行范围越界：{name}:{first}-{last}")
    return name, first, last


def _merge_spans(spans: list[tuple[int, int]]) -> list[list[int]]:
    """按起始行排序并合并重叠区间。"""
    merged: list[list[int]] = []
    for first, last in sorted(spans):
        if merged and first <= merged[-1][1]:
            merged[-1][1] = max(merged[-1][1], last)
        else:
            merged.append([first, last])
    return merged


def source_blocks(
    source_root: Path, ranges: dict, language: str, *, max_chars: int = MAX_SOURCE_CONTEXT_CHARS,
) -> list[dict]:
    """按文件、行号带出入口与项目内依赖原文；超预算时优先保留入口并裁剪依赖。"""
    file_lines: dict[str, list[str]] = {}
    entry_spans = [_validated_span(row, source_root, language, file_lines) for row in ranges["entry_units"]]
    dep_spans = [_validated_span(row, source_root, language, file_lines) for row in ranges["dependencies"]["project"]]

    kept_by_file: dict[str, list[tuple[int, int]]] = {}
    for name, first, last in entry_spans:
        kept_by_file.setdefault(name, []).append((first, last))
    for name, spans in list(kept_by_file.items()):
        kept_by_file[name] = [tuple(pair) for pair in _merge_spans(spans)]

    used_chars = sum(
        len("".join(file_lines[name][first - 1:last]))
        for name, spans in kept_by_file.items()
        for first, last in spans
    )
    dropped = 0
    for name, first, last in dep_spans:
        existing = kept_by_file.get(name, [])
        if any(s <= first and last <= e for s, e in existing):
            continue
        added_chars = sum(
            len(file_lines[name][line - 1])
            for line in range(first, last + 1)
            if not any(s <= line <= e for s, e in existing)
        )
        if used_chars + added_chars > max_chars:
            dropped += 1
            continue
        kept_by_file[name] = [tuple(pair) for pair in _merge_spans([*existing, (first, last)])]
        used_chars += added_chars

    if dropped:
        logger.warning("源码上下文超出 %d 字符预算，已裁剪 %d 个项目依赖片段", max_chars, dropped)

    blocks = []
    for name, spans in sorted(kept_by_file.items()):
        lines = file_lines[name]
        for first, last in spans:
            blocks.append({"filePath": name, "startLine": first, "endLine": last,
                           "source": "".join(lines[first - 1:last])})
    return blocks


def test_texts(
    project: Path, test_paths: list[Path], language: str, case_paths: set[str],
) -> dict[str, str]:
    """收集组装文本。资源已复制到工程，能解码的辅助文本也交给模型。"""
    source_extensions = {
        extension for layout in SOURCE_LAYOUTS.values() for suffixes in layout.values()
        for extension in suffixes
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
                # 二进制资源仍按原样保存在目标工程中。
                continue
    return texts


def validated_files(
    response: dict, project: Path, language: str, number: int,
    entries: list[dict], target_files: dict[str, str],
) -> tuple[dict[Path, bytes], list[dict]]:
    """校验增量协议（create_files + edits）并生成最终待写入的业务源码字节流。"""
    payload = json_response(response)
    if set(payload) != {"create_files", "edits", "missing", "implemented"}:
        raise ReplyFormatError("翻译回复须且仅含 create_files、edits、missing 和 implemented")
    missing = payload["missing"]
    create_files_arg, edits_arg = payload["create_files"], payload["edits"]
    if not isinstance(missing, list) or any(not isinstance(v, str) or not v.strip() for v in missing):
        raise ReplyFormatError("missing 必须是非空字符串组成的列表或空列表")
    if missing:
        raise ValueError("模型声明缺少实现：" + "、".join(missing))
    if not isinstance(create_files_arg, dict):
        raise ReplyFormatError("create_files 须为目标路径到完整源代码的字典")
    if not isinstance(edits_arg, list):
        raise ReplyFormatError("edits 须为替换操作字典列表")

    grouped_edits: dict[str, list[dict]] = {}
    for item in edits_arg:
        if (not isinstance(item, dict) or set(item) != {"path", "search", "replace"}
                or not isinstance(item["path"], str) or not item["path"]):
            raise ReplyFormatError("edits 中每项须且仅含 path、search 和 replace，且 path 为非空字符串")
        grouped_edits.setdefault(item["path"], []).append(item)

    overlap = set(create_files_arg) & set(grouped_edits)
    if overlap:
        raise ReplyFormatError(f"同一路径不能同时出现在 create_files 和 edits 中：{sorted(overlap)}")

    if not target_files:
        if grouped_edits:
            raise ReplyFormatError("首批尚无已有业务文件，edits 必须为空列表 []")
        if not any(isinstance(source, str) and source.strip() for source in create_files_arg.values()):
            raise ReplyFormatError("首批未返回非空业务源码文件")

    produced: dict[Path, bytes] = {}
    existing_paths = set(target_files)
    for name, source in create_files_arg.items():
        target, raw = create_file(name, source, project=project, language=language, existing_paths=existing_paths)
        produced[target] = raw
    for name, path_edits in grouped_edits.items():
        target, raw = edit_file(name, path_edits, project=project, language=language, target_files=target_files)
        produced[target] = raw
    if any(parent in produced for target in produced for parent in target.parents):
        raise ReplyFormatError("模型返回的业务路径同时用作文件和目录")

    implemented = payload["implemented"]
    if not isinstance(implemented, list):
        raise ReplyFormatError("implemented 须为源函数定位键列表")
    known_entries = {symbol_identity(key) for key in entries}
    confirmed, valid_implemented, ignored = set(), [], []
    for item in implemented:
        if (not isinstance(item, dict) or set(item) != {"name", "filePath", "startLine"}
                or not isinstance(item["name"], str) or not isinstance(item["filePath"], str)
                or type(item["startLine"]) is not int):
            ignored.append(item)
            continue
        key = symbol_key(item)
        identity = symbol_identity(key)
        if identity not in known_entries or identity in confirmed:
            ignored.append(item)
            continue
        confirmed.add(identity)
        valid_implemented.append(key)
    if ignored:
        logger.warning("第 %s 批翻译回复包含无效或重复 implemented 项，已忽略：%s", number, ignored)
    return produced, valid_implemented
