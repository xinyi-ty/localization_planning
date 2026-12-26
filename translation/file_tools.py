"""增量翻译文件工具：封装新建（create_file）与局部替换/追加（edit_file）及其路径/匹配校验。"""
from pathlib import Path, PurePosixPath
import re

from localization.llm import ReplyFormatError


# 输出范围与对应的测试构建配置一致。Python 模块可以位于根目录或包目录。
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
    """按语言业务布局扫描 root 下的源码文件，跳过只读测试目录、隐藏目录及索引。"""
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
    """校验目标源码路径格式、语言布局与沙箱边界。"""
    if not isinstance(name, str) or not name:
        raise ReplyFormatError(f"业务源码路径须为非空字符串：{name!r}")
    path = PurePosixPath(name)
    if (path.is_absolute() or path.as_posix() != name
            or any(part.startswith(".") for part in path.parts)
            or any(char in name for char in "\\:\0")):
        raise ValueError(f"业务源码路径不符合 {language} 工程布局：{name!r}")
    if path.parts[0] in READONLY_DIRS:
        raise ReplyFormatError(
            f"禁止创建或修改只读测试目录 {sorted(READONLY_DIRS)} 下的文件，请仅输出 {language} 业务源码：{name!r}"
        )
    if not any(path.is_relative_to(root) and path.suffix in suffixes
               for root, suffixes in SOURCE_LAYOUTS[language].items()):
        layout_desc = "；".join(
            f"{root} 下仅允许 {sorted(suffixes)}"
            for root, suffixes in sorted(SOURCE_LAYOUTS[language].items())
        )
        raise ReplyFormatError(
            f"业务源码路径不符合 {language} 工程布局（{layout_desc}；禁止创建或修改 CMakeLists.txt、pom.xml、Cargo.toml、.csproj 等构建、脚本或测试文件）：{name!r}"
        )
    target = project / path
    if (not target.resolve().is_relative_to(project)
            or target.is_symlink()
            or any(parent.is_file() for parent in target.parents if parent != project)):
        raise ValueError(f"业务源码路径与现有工程或本批写入范围冲突：{name!r}")
    return target


def _check_source_text(name: str, source: object, language: str) -> str:
    """校验源码为合法字符串、无整段 Markdown 围栏且非空（Python __init__.py 除外）。"""
    if not isinstance(source, str):
        raise ReplyFormatError(f"业务源码须为字符串：{name!r}")
    if _FENCE_RE.fullmatch(source.strip()):
        raise ReplyFormatError(f"业务源码含 Markdown 围栏：{name!r}")
    empty_package = language == "Python" and PurePosixPath(name).name == "__init__.py"
    if not source.strip() and not empty_package:
        raise ReplyFormatError(f"业务源码为空：{name!r}")
    return source


def create_file(
    name: str,
    source: object,
    *,
    project: Path,
    language: str,
    existing_paths: set[str],
) -> tuple[Path, bytes]:
    """创建尚不存在的新目标源码文件；已存在或与只读文件冲突时显式报错。"""
    target = _validate_source_path(name, project, language)
    if name in existing_paths:
        raise ReplyFormatError(f"文件已存在，请使用 edits 修改而不是 create_files：{name!r}")
    if target.exists():
        raise ValueError(f"业务源码路径与现有工程或本批写入范围冲突：{name!r}")
    text = _check_source_text(name, source, language)
    return target, text.encode("utf-8")


def _apply_single_edit(name: str, content: str, search: str, replace: str) -> str:
    """对单文件应用一次 search/replace：精确匹配优先，未命中时尝试唯一行尾空白宽容匹配。"""
    if not isinstance(search, str) or not search or not isinstance(replace, str):
        raise ReplyFormatError(f"文件 {name!r} 的 edit 须提供非空 search 与字符串 replace")
    if search == replace:
        raise ReplyFormatError(f"文件 {name!r} 的 edit 中 replace 与 search 完全相同，未做任何有效修改")
    count = content.count(search)
    if count == 1:
        return content.replace(search, replace, 1)
    if count > 1:
        hit_lines = []
        start = 0
        while (pos := content.find(search, start)) != -1:
            hit_lines.append(f"第 {content.count(chr(10), 0, pos) + 1} 行")
            start = pos + len(search)
        raise ReplyFormatError(
            f"文件 {name!r} 中 search 片段命中 {count} 处（{'、'.join(hit_lines)}），请补充更多上下文行以唯一匹配"
        )

    # 行尾空白宽容回退：统一换行符后按行比较 rstrip() 连续切片。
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
        hit_lines = "、".join(f"第 {idx + 1} 行" for idx in hits)
        raise ReplyFormatError(
            f"文件 {name!r} 中 search 片段命中 {len(hits)} 处（{hit_lines}），请补充更多上下文行以唯一匹配"
        )
    raise ReplyFormatError(f"文件 {name!r} 中未找到匹配的 search 片段，请从 target_files 原文逐字复制 2~3 行上下文")


def edit_file(
    name: str,
    edits: list[dict],
    *,
    project: Path,
    language: str,
    target_files: dict[str, str],
) -> tuple[Path, bytes]:
    """在已有目标业务文件上按顺序执行多段局部替换或追加。"""
    target = _validate_source_path(name, project, language)
    if name not in target_files:
        if target.exists():
            raise ValueError(f"业务源码路径与现有工程或本批写入范围冲突：{name!r}")
        raise ReplyFormatError(f"文件尚未存在，请使用 create_files 新建而不是 edits：{name!r}")
    if not target.is_file():
        raise ValueError(f"业务源码路径与现有工程或本批写入范围冲突：{name!r}")
    current = target_files[name]
    for item in edits:
        current = _apply_single_edit(name, current, item["search"], item["replace"])
    _check_source_text(name, current, language)
    return target, current.encode("utf-8")
