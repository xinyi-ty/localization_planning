"""批次源码与测试文本切片（含预算裁剪）及产出文件格式/安全合同校验。"""
import logging
from pathlib import Path, PurePosixPath
import re

from localization.codegraph import symbol_identity, symbol_key
from localization.file_context import SourceText
from localization.llm import ReplyFormatError, json_response


logger = logging.getLogger(__name__)
MAX_RESOURCE_TEXT_BYTES = 16_384
MAX_SOURCE_CONTEXT_CHARS = 60_000

# 输出范围与对应的测试构建配置一致。Python 模块可以位于根目录或包目录。
SOURCE_LAYOUTS = {
    "Python": {".": {".py"}},
    "Java": {"src/main/java": {".java"}},
    "C#": {"src": {".cs"}},
    "C++": {"src": {".cpp", ".cc", ".cxx", ".h", ".hpp", ".hh", ".hxx"},
            "include": {".h", ".hpp", ".hh", ".hxx"}},
    "Rust": {"src": {".rs"}},
}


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
    """检查完整回复与文件写入范围，再交给写入阶段。"""
    payload = json_response(response)
    if set(payload) != {"files", "missing", "implemented"}:
        raise ReplyFormatError("翻译回复须且仅含 files、missing 和 implemented")
    missing, files = payload["missing"], payload["files"]
    if not isinstance(missing, list) or any(not isinstance(v, str) or not v.strip() for v in missing):
        raise ReplyFormatError("missing 必须是非空字符串组成的列表或空列表")
    if missing:
        raise ValueError("模型声明缺少实现：" + "、".join(missing))
    if not isinstance(files, dict):
        raise ReplyFormatError("files 须为目标路径到完整源代码的字典")

    produced = {}
    for name, source in files.items():
        if not isinstance(source, str):
            raise ReplyFormatError(f"业务源码须为字符串：{name!r}")
        if re.fullmatch(r"```[^\r\n]*\r?\n.*?\r?\n[ \t]*```", source.strip(), re.DOTALL):
            raise ReplyFormatError(f"业务源码含 Markdown 围栏：{name!r}")
        path = PurePosixPath(name)
        if (path.is_absolute() or path.as_posix() != name
                or any(part.startswith(".") for part in path.parts)
                or any(char in name for char in "\\:\0")
                or path.parts[0] in {"public_test", "public_tests", "tests"}):
            raise ValueError(f"业务源码路径不符合 {language} 工程布局：{name!r}")
        if not any(path.is_relative_to(root) and path.suffix in suffixes
                   for root, suffixes in SOURCE_LAYOUTS[language].items()):
            raise ReplyFormatError(
                f"业务源码路径不符合 {language} 工程布局，须位于 {sorted(SOURCE_LAYOUTS[language])} 下：{name!r}"
            )
        target = project / path
        if (not target.resolve().is_relative_to(project)
                or target.is_symlink()
                or (target.exists() and (name not in target_files or not target.is_file()))
                or any(parent.is_file() for parent in target.parents if parent != project)):
            raise ValueError(f"业务源码路径与现有工程或本批写入范围冲突：{name!r}")
        # Python 包标记允许为空，首批须包含实际业务实现。
        empty_package = language == "Python" and path.name == "__init__.py"
        if not source.strip() and not empty_package:
            raise ReplyFormatError(f"业务源码为空：{name!r}")
        produced[target] = source.encode("utf-8")
    if not target_files and not any(source.strip() for source in files.values()):
        raise ReplyFormatError("首批未返回非空业务源码文件")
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
