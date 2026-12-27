"""Tests for Stage 3 Harbor verifier overlay filtering and offline verification."""

from pathlib import Path

from localization.config import HarborTask
from translation.harbor_verifier import _stage_business_overlay, run_harbor_verifier


def test_stage_business_overlay_filters_readonly_and_build_files(tmp_path: Path) -> None:
    translated = tmp_path / "translated"
    overlay = tmp_path / "overlay"
    (translated / "src").mkdir(parents=True)
    (translated / "tests" / "public_tests").mkdir(parents=True)
    (translated / "src" / "lib.rs").write_text("pub fn ok() -> i32 { 1 }\n", encoding="utf-8")
    (translated / "Cargo.toml").write_text("[package]\nname='x'\n", encoding="utf-8")
    (translated / "tests" / "public_batch.rs").write_text("mod batch_0;\n", encoding="utf-8")
    (translated / "tests" / "public_tests" / "t.rs").write_text("#[test] fn a() {}\n", encoding="utf-8")

    staged = _stage_business_overlay(
        translated,
        overlay,
        "Rust",
        {"src/lib.rs", "Cargo.toml", "tests/public_batch.rs", "tests/public_tests/t.rs"},
    )
    assert staged == ["src/lib.rs"]
    assert (overlay / "src" / "lib.rs").is_file()
    assert not (overlay / "Cargo.toml").exists()
    assert not (overlay / "tests").exists()

    # Standalone mode (business_files=None) also stages only business source files
    overlay_auto = tmp_path / "overlay_auto"
    staged_auto = _stage_business_overlay(translated, overlay_auto, "Rust", None)
    assert staged_auto == ["src/lib.rs"]


def test_run_harbor_verifier_offline_reward_zero_and_one(tmp_path: Path) -> None:
    task_root = tmp_path / "harbor" / "C++_to_Python" / "mini_repo"
    target_dir = task_root / "environment" / "target_project"
    tests_dir = task_root / "tests"
    (target_dir / "public_tests").mkdir(parents=True)
    tests_dir.mkdir(parents=True)
    (target_dir / "run_tests.sh").write_text("#!/usr/bin/env bash\nexit 0\n", encoding="utf-8")
    (target_dir / "public_tests" / "test_pub.py").write_text("def test_pub(): assert True\n", encoding="utf-8")
    (tests_dir / "test.sh").write_text(
        "#!/usr/bin/env bash\n"
        "mkdir -p /logs/verifier /logs/artifacts\n"
        "if python3 -c \"import sys; sys.path.insert(0, '/workspace/target_project'); import calc; assert calc.add(2, 3) == 5\" 2>/dev/null; then\n"
        "  echo 1 > /logs/verifier/reward.txt\n"
        "  echo '{\"reward\": 1.0}' > /logs/verifier/reward.json\n"
        "else\n"
        "  echo 0 > /logs/verifier/reward.txt\n"
        "  echo '{\"reward\": 0.0}' > /logs/verifier/reward.json\n"
        "fi\n",
        encoding="utf-8",
    )
    task = HarborTask(
        root=task_root,
        pair="C++_to_Python",
        repository="mini_repo",
        source_language="C++",
        target_language="Python",
        base_image="repo-trans-base-python:latest",
        has_public_tests=True,
        source_dir=task_root / "environment" / "source_project",
        target_dir=target_dir,
    )

    empty_translated = tmp_path / "empty_out"
    empty_translated.mkdir()
    res_zero = run_harbor_verifier(task, empty_translated, tmp_path / "logs_zero")
    assert res_zero["reward"] == 0.0
    assert res_zero["passed"] is False

    good_translated = tmp_path / "good_out"
    good_translated.mkdir()
    (good_translated / "calc.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
    res_one = run_harbor_verifier(
        task,
        good_translated,
        tmp_path / "logs_one",
        business_files={"calc.py"},
    )
    assert res_one["reward"] == 1.0
    assert res_one["passed"] is True
    assert res_one["staged_files"] == ["calc.py"]
