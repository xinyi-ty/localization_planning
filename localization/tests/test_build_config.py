"""Tests for Harbor build-config inheritance and assembly failure boundaries."""

import tomllib
from pathlib import Path

import pytest

from localization import assembly
from translation import build_config


def write(root: Path, name: str, source: str) -> Path:
    path = root / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(source, encoding="utf-8")
    return path


def test_iter_assembled_tests_stops_on_failed_round(tmp_path: Path, monkeypatch) -> None:
    invoked = []
    filename = "public_tests/test_calc.py"
    text = "def test_a(): assert True\n"
    plan = {
        1: [{"filePath": filename, "name": "test_a", "startLine": 1}],
        2: [{"filePath": filename, "name": "test_b", "startLine": 2}],
    }
    (tmp_path / "original").mkdir()
    analysis = {
        "snapshot": {"root": str(tmp_path / "original"), "files": {}},
        "cases": [{"case": c} for c in [*plan[1], *plan[2]]],
        "files": {filename: {"source": text}},
        "language": "Python",
    }

    def checked_round(batches, index, previous, analysis, graph, target):
        invoked.append(index)
        if index == 2:
            assert previous == {filename: text}
            raise ValueError("second round rejected")
        return [str(write(target, filename, text))]

    monkeypatch.setattr(assembly, "_write_checked_round", checked_round)
    generator = assembly.iter_assembled_tests(plan, analysis, None, output_dir=tmp_path / "assembled")
    assert not invoked
    number, paths = next(generator)
    assert number == 1 and invoked == [1] and Path(paths[0]).is_file()
    with pytest.raises(ValueError, match="second round rejected"):
        next(generator)
    assert invoked == [1, 2] and Path(paths[0]).is_file()
    assert not (tmp_path / "assembled/round_002").exists()


def test_prepare_target_test_config_requires_primary_build_file(tmp_path: Path) -> None:
    orig = tmp_path / "orig"
    cand = tmp_path / "cand"
    orig.mkdir()
    cand.mkdir()
    with pytest.raises(ValueError, match="missing primary build file Cargo.toml"):
        build_config.prepare_target_test_config(
            "Rust",
            [{"filePath": "tests/public_tests/a.rs"}],
            cand,
            original_tests=orig,
        )


def test_prepare_target_test_config_rejects_missing_rust_batch_file(tmp_path: Path) -> None:
    orig = tmp_path / "orig"
    cand = tmp_path / "cand"
    write(orig, "Cargo.toml", '[package]\nname = "demo"\nversion = "0.1.0"\nedition = "2021"\n')
    cand.mkdir()
    with pytest.raises(ValueError, match="Rust public test entry file is missing from this batch"):
        build_config.prepare_target_test_config(
            "Rust",
            [{"filePath": "tests/public_tests/missing.rs"}],
            cand,
            original_tests=orig,
        )


@pytest.mark.parametrize(
    "lang,filename,content",
    [
        ("Python", "pytest.ini", "[pytest]\npythonpath = . src\n"),
        ("Java", "pom.xml", "<project/>\n"),
        ("C#", "TargetTests.csproj", "<Project/>\n"),
        ("C++", "CMakeLists.txt", "cmake_minimum_required(VERSION 3.16)\n"),
    ],
)
def test_prepare_target_test_config_inherits_repo_build_files(
    tmp_path: Path,
    lang: str,
    filename: str,
    content: str,
) -> None:
    orig = tmp_path / "orig"
    cand = tmp_path / "cand"
    write(orig, filename, content)
    write(orig, "project_structure.txt", "demo/\n")
    cand.mkdir()
    prompt = build_config.prepare_target_test_config(lang, [], cand, original_tests=orig)
    assert prompt[filename] == content
    assert (cand / filename).read_text(encoding="utf-8") == content
    assert "project_structure.txt" not in prompt


def test_rust_batch_cargo_toml_replaces_test_targets(tmp_path: Path) -> None:
    orig = tmp_path / "orig"
    cand = tmp_path / "cand"
    write(
        orig,
        "Cargo.toml",
        (
            '[package]\nname = "org_calc"\nversion = "0.1.0"\nedition = "2021"\n\n'
            '[[test]]\nname = "old_test"\npath = "tests/public_tests/first.rs"\n'
        ),
    )
    write(cand, "tests/public_tests/first.rs", "#[test]\nfn ok() {}\n")
    prompt = build_config.prepare_target_test_config(
        "Rust",
        [{"filePath": "tests/public_tests/first.rs"}],
        cand,
        original_tests=orig,
    )
    parsed = tomllib.loads((cand / "Cargo.toml").read_text(encoding="utf-8"))
    assert parsed["package"]["name"] == "org_calc"
    assert parsed["test"] == [{"name": "public_batch", "path": "tests/public_batch.rs"}]
    assert "mod batch_0;" in prompt["tests/public_batch.rs"]
