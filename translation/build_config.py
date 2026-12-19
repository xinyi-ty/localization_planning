"""从 Harbor 任务继承构建配置，并为候选工程生成运行所需的测试入口。"""

import json
from pathlib import Path
import re
import shutil


BUILD_FILES = {
    "Python": ("pytest.ini", "requirements.txt"),
    "Java": ("pom.xml",),
    "C#": ("TargetTests.csproj",),
    "C++": ("CMakeLists.txt",),
    "Rust": ("Cargo.toml", "Cargo.lock"),
}

_CARGO_TEST_TABLE_RE = re.compile(r"^\s*\[\[test\]\]\s*(?:#.*)?$")
_CARGO_HEADER_RE = re.compile(r"^\s*\[")


def rust_modules(cases: list[dict]) -> dict[str, str]:
    """用稳定的模块名把 Cargo 的报告标识对应回原测试文件。"""
    return {name: f"batch_{index}"
            for index, name in enumerate(sorted({case["filePath"] for case in cases}))}


def _strip_cargo_test_targets(text: str) -> str:
    """移除原 Cargo.toml 中的 [[test]] 段，保留 [package]、[lib]、[dependencies] 等配置。"""
    lines = text.splitlines(keepends=True)
    kept: list[str] = []
    skipping = False
    for line in lines:
        if skipping:
            if _CARGO_HEADER_RE.match(line) and not _CARGO_TEST_TABLE_RE.match(line):
                skipping = False
                kept.append(line)
            continue
        if _CARGO_TEST_TABLE_RE.match(line):
            skipping = True
            continue
        kept.append(line)
    return "".join(kept).rstrip() + "\n"


def _rust_batch_cargo_toml(raw_toml: str) -> str:
    """在去除原 [[test]] 段后挂接本批累计公测入口 public_batch。"""
    stripped = _strip_cargo_test_targets(raw_toml)
    return stripped + '\n[[test]]\nname = "public_batch"\npath = "tests/public_batch.rs"\n'


def prepare_target_test_config(
    language: str, cases: list[dict], project: Path, *, original_tests: Path,
) -> dict[str, str]:
    """从原任务继承构建文件（Rust 动态生成 public_batch 入口），返回给提示词使用的只读原文。"""
    if language not in BUILD_FILES:
        raise ValueError(f"不支持的目标语言：{language}")
    primary = BUILD_FILES[language][0]
    if not (original_tests / primary).is_file():
        raise ValueError(f"Harbor 目标工程缺少主构建文件 {primary}：{original_tests}")

    prompt_files: dict[str, str] = {}
    for filename in BUILD_FILES[language]:
        src = original_tests / filename
        if not src.is_file():
            continue
        dst = project / filename
        dst.parent.mkdir(parents=True, exist_ok=True)
        if language == "Rust" and filename == "Cargo.toml":
            content = _rust_batch_cargo_toml(src.read_text(encoding="utf-8"))
            dst.write_text(content, encoding="utf-8", newline="")
            prompt_files[filename] = content
        elif filename == "Cargo.lock":
            shutil.copy2(src, dst)
        else:
            content = src.read_text(encoding="utf-8")
            dst.write_text(content, encoding="utf-8", newline="")
            prompt_files[filename] = content

    if language == "Rust":
        modules = rust_modules(cases)
        for name in modules:
            if not (project / name).is_file():
                raise ValueError(f"Rust 公测入口文件不在本批产物中：{name}")
        batch_entry = "".join(
            f'#[path = {json.dumps(Path(name).relative_to("tests").as_posix())}]\nmod {module};\n'
            for name, module in modules.items()
        )
        entry_path = project / "tests/public_batch.rs"
        entry_path.parent.mkdir(parents=True, exist_ok=True)
        entry_path.write_text(batch_entry, encoding="utf-8", newline="")
        prompt_files["tests/public_batch.rs"] = batch_entry

    structure_file = original_tests / "project_structure.txt"
    if structure_file.is_file():
        prompt_files["project_structure.txt"] = structure_file.read_text(encoding="utf-8", errors="replace")

    return prompt_files
