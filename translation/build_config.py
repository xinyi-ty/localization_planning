"""Inherit build configuration from Harbor tasks and generate Rust batch test entries."""

import json
import re
import shutil
from pathlib import Path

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
    """Map Rust test file paths to stable module names matching Cargo test output."""
    return {name: f"batch_{index}" for index, name in enumerate(sorted({case["filePath"] for case in cases}))}


def _strip_cargo_test_targets(text: str) -> str:
    """Drop original [[test]] sections while keeping [package], [lib], [dependencies], etc."""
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
    """Replace original [[test]] entries with the cumulative public_batch test target."""
    stripped = _strip_cargo_test_targets(raw_toml)
    return stripped + '\n[[test]]\nname = "public_batch"\npath = "tests/public_batch.rs"\n'


def prepare_target_test_config(
    language: str,
    cases: list[dict],
    project: Path,
    *,
    original_tests: Path,
) -> dict[str, str]:
    """Copy task build files (generating tests/public_batch.rs for Rust) and return read-only text."""
    if language not in BUILD_FILES:
        raise ValueError(f"Unsupported target language: {language}")
    primary = BUILD_FILES[language][0]
    if not (original_tests / primary).is_file():
        raise ValueError(f"Harbor target project is missing primary build file {primary}: {original_tests}")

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
                raise ValueError(f"Rust public test entry file is missing from this batch: {name}")
        batch_entry = "".join(
            f"#[path = {json.dumps(Path(name).relative_to('tests').as_posix())}]\nmod {module};\n"
            for name, module in modules.items()
        )
        entry_path = project / "tests/public_batch.rs"
        entry_path.parent.mkdir(parents=True, exist_ok=True)
        entry_path.write_text(batch_entry, encoding="utf-8", newline="")
        prompt_files["tests/public_batch.rs"] = batch_entry

    return prompt_files
