"""Unit tests for Stage 2 Harbor build inheritance, scaffolding, and offline flags."""

import json
import tomllib
from pathlib import Path

from translation.batch_contracts import validated_files
from translation.build_config import _strip_cargo_test_targets, prepare_target_test_config
from translation.target_project import seed_initial_business_files


def test_strip_cargo_test_targets_preserves_metadata_and_deps() -> None:
    raw = (
        "[package]\n"
        'name = "demo"\n'
        'version = "0.1.0"\n'
        'edition = "2021"\n\n'
        "[lib]\n"
        'name = "demo_lib"\n'
        'path = "src/lib.rs"\n\n'
        "[[test]]\n"
        'name = "public_foo"\n'
        'path = "tests/public_tests/foo.rs"\n\n'
        "[[test]]\n"
        'name = "public_bar"\n'
        'path = "tests/public_tests/bar.rs"\n\n'
        "[dependencies]\n"
        'serde = "1"\n'
    )
    cleaned = _strip_cargo_test_targets(raw)
    data = tomllib.loads(cleaned)
    assert data["package"]["name"] == "demo"
    assert data["lib"]["name"] == "demo_lib"
    assert data["dependencies"]["serde"] == "1"
    assert "test" not in data


def test_all_harbor_rust_cargo_tomls_strip_and_parse() -> None:
    root = Path(__file__).resolve().parents[2] / "harbor_dataset" / "Python_to_Rust"
    tomls = sorted(root.glob("*/environment/target_project/Cargo.toml"))
    assert len(tomls) == 34
    for path in tomls:
        cleaned = _strip_cargo_test_targets(path.read_text(encoding="utf-8"))
        data = tomllib.loads(cleaned)
        assert "package" in data
        assert "test" not in data


def test_prepare_target_test_config_inherits_files_and_hides_cargo_lock(tmp_path: Path) -> None:
    orig = tmp_path / "orig"
    cand = tmp_path / "cand"
    (orig / "tests" / "public_tests").mkdir(parents=True)
    (cand / "tests" / "public_tests").mkdir(parents=True)
    (cand / "tests" / "public_tests" / "t1.rs").write_text("#[test]\nfn a() {}\n", encoding="utf-8")
    (orig / "Cargo.toml").write_text(
        '[package]\nname = "demo"\nversion = "0.1.0"\nedition = "2021"\n\n'
        '[[test]]\nname = "old"\npath = "tests/public_tests/t1.rs"\n',
        encoding="utf-8",
    )
    (orig / "Cargo.lock").write_text("version = 3\n", encoding="utf-8")
    (orig / "project_structure.txt").write_text("demo/\n  src/lib.rs\n", encoding="utf-8")

    cases = [{"filePath": "tests/public_tests/t1.rs", "name": "a", "startLine": 2}]
    prompt = prepare_target_test_config("Rust", cases, cand, original_tests=orig)
    assert "Cargo.toml" in prompt
    assert "tests/public_batch.rs" in prompt
    assert "project_structure.txt" not in prompt
    assert "Cargo.lock" not in prompt
    assert (cand / "Cargo.lock").is_file()
    parsed = tomllib.loads((cand / "Cargo.toml").read_text(encoding="utf-8"))
    assert parsed["test"] == [{"name": "public_batch", "path": "tests/public_batch.rs"}]


def test_seed_initial_business_files_and_first_batch_edit(tmp_path: Path) -> None:
    orig = tmp_path / "orig"
    target = tmp_path / "target"
    (orig / "src").mkdir(parents=True)
    (orig / "tests" / "public_tests").mkdir(parents=True)
    (orig / "src" / "lib.rs").write_text(
        "pub fn add(a: i32, b: i32) -> i32 {\n    unimplemented!()\n}\n", encoding="utf-8"
    )
    (orig / "tests" / "public_tests" / "t.rs").write_text("fn t() {}\n", encoding="utf-8")

    seeded = seed_initial_business_files(orig, target, "Rust")
    assert seeded == {"src/lib.rs"}
    assert (target / "src" / "lib.rs").is_file()
    assert not (target / "tests").exists()

    # Empty language returns an empty set
    py_orig = tmp_path / "py_orig"
    (py_orig / "public_tests").mkdir(parents=True)
    (py_orig / "public_tests" / "test_a.py").write_text("def test_a(): pass\n", encoding="utf-8")
    assert seed_initial_business_files(py_orig, tmp_path / "py_target", "Python") == set()

    # Allow edits directly on the first batch when scaffold files already exist
    target_files = {"src/lib.rs": (target / "src" / "lib.rs").read_text(encoding="utf-8")}
    response = {
        "content": json.dumps(
            {
                "create_files": {},
                "edits": [
                    {
                        "path": "src/lib.rs",
                        "search": "    unimplemented!()",
                        "replace": "    a + b",
                    }
                ],
                "implemented": [],
            }
        )
    }
    produced, implemented = validated_files(response, target, "Rust", [], target_files)
    assert implemented == []
    assert b"a + b" in produced[(target / "src" / "lib.rs")]
