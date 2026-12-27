"""Unit tests for Harbor task metadata loading and workspace path isolation."""

from pathlib import Path

import pytest

from localization.api import Localization
from localization.config import HarborTask, load_harbor_task


def _write_harbor_task(
    root: Path,
    pair: str = "Java_to_Python",
    name: str = "sample_repo",
    *,
    toml_text: str | None = None,
    with_source: bool = True,
    with_target: bool = True,
    with_private_tests: bool = True,
) -> Path:
    task_dir = root / pair / name
    task_dir.mkdir(parents=True, exist_ok=True)
    if toml_text is not None:
        (task_dir / "task.toml").write_text(toml_text, encoding="utf-8")
    if with_source:
        (task_dir / "environment" / "source_project").mkdir(parents=True, exist_ok=True)
    if with_target:
        (task_dir / "environment" / "target_project" / "public_tests").mkdir(parents=True, exist_ok=True)
    if with_private_tests:
        (task_dir / "tests").mkdir(parents=True, exist_ok=True)
        (task_dir / "tests" / "test.sh").write_text("#!/usr/bin/env bash\n", encoding="utf-8")
    return task_dir


def _valid_toml(
    pair: str = "Java_to_Python",
    src: str = "Java",
    tgt: str = "Python",
    base_image: str = "repo-trans-base-python:latest",
    has_public_tests: bool = True,
) -> str:
    flag = "true" if has_public_tests else "false"
    return (
        'version = "1.0"\n\n'
        "[metadata]\n"
        'project = "sample_repo"\n'
        'task_name = "sample_repo"\n'
        f'translation_pair = "{pair}"\n'
        f'source_language = "{src}"\n'
        f'target_language = "{tgt}"\n'
        f'base_image = "{base_image}"\n'
        f"has_public_tests = {flag}\n"
    )


def _config(root: Path, src: str = "Java", tgt: str = "Python") -> dict:
    return {
        "dataset": {"path": str(root), "source_lang": src, "target_lang": tgt},
        "codegraph": {"base_url": "http://127.0.0.1:3000", "timeout_seconds": 30},
    }


def test_load_valid_harbor_task(tmp_path: Path) -> None:
    task_dir = _write_harbor_task(tmp_path, toml_text=_valid_toml())
    task = load_harbor_task(tmp_path, "Java_to_Python", "sample_repo")
    assert isinstance(task, HarborTask)
    assert task.root == task_dir.resolve()
    assert task.pair == "Java_to_Python"
    assert task.repository == "sample_repo"
    assert task.source_language == "Java"
    assert task.target_language == "Python"
    assert task.base_image == "repo-trans-base-python:latest"
    assert task.has_public_tests is True
    assert task.source_dir == (task_dir / "environment" / "source_project").resolve()
    assert task.target_dir == (task_dir / "environment" / "target_project").resolve()


def test_missing_task_toml_raises(tmp_path: Path) -> None:
    _write_harbor_task(tmp_path, toml_text=None)
    with pytest.raises(ValueError, match="missing task.toml"):
        load_harbor_task(tmp_path, "Java_to_Python", "sample_repo")


def test_language_pair_mismatch_raises(tmp_path: Path) -> None:
    _write_harbor_task(
        tmp_path,
        pair="Java_to_Python",
        toml_text=_valid_toml(pair="Python_to_Java", src="Python", tgt="Java"),
    )
    with pytest.raises(ValueError, match="language pair mismatch"):
        load_harbor_task(tmp_path, "Java_to_Python", "sample_repo")


def test_no_public_tests_raises(tmp_path: Path) -> None:
    _write_harbor_task(tmp_path, toml_text=_valid_toml(has_public_tests=False))
    with pytest.raises(ValueError, match="has_public_tests=False"):
        load_harbor_task(tmp_path, "Java_to_Python", "sample_repo")


@pytest.mark.parametrize("with_source,with_target", [(False, True), (True, False)])
def test_missing_environment_project_dirs_raises(tmp_path: Path, with_source: bool, with_target: bool) -> None:
    _write_harbor_task(
        tmp_path,
        toml_text=_valid_toml(),
        with_source=with_source,
        with_target=with_target,
    )
    with pytest.raises(ValueError, match="environment/source_project"):
        load_harbor_task(tmp_path, "Java_to_Python", "sample_repo")


def test_localization_project_resolution_modes(tmp_path: Path) -> None:
    task_dir = _write_harbor_task(tmp_path, toml_text=_valid_toml())
    harbor_loc = Localization(_config(tmp_path))
    project = harbor_loc._project("sample_repo")
    assert project["source_root"] == (task_dir / "environment" / "source_project").resolve()
    assert project["target_root"] == (task_dir / "environment" / "target_project").resolve()

    workspace = tmp_path / "ws"
    ws_repo = workspace / "Java_to_Python" / "sample_repo"
    (ws_repo / "source_project").mkdir(parents=True)
    (ws_repo / "input" / "target_project").mkdir(parents=True)
    ws_loc = Localization(
        _config(workspace),
        source_directory="source_project",
        target_directory="input/target_project",
        validate_harbor=False,
    )
    ws_project = ws_loc._project("sample_repo")
    assert ws_project["source_root"] == (ws_repo / "source_project").resolve()
    assert ws_project["target_root"] == (ws_repo / "input" / "target_project").resolve()
    assert not (ws_repo / "tests").exists()


def test_list_harbor_repositories_skips_known_issues_and_no_public_tests(tmp_path: Path) -> None:
    from localization.config import list_harbor_repositories

    pair_dir = tmp_path / "C++_to_Python"
    for name, has_pub, known in [
        ("clean_repo", "true", "false"),
        ("bad_issue_repo", "true", "true"),
        ("no_public_repo", "false", "false"),
    ]:
        d = pair_dir / name
        d.mkdir(parents=True)
        (d / "task.toml").write_text(
            f'version = "1.0"\n\n[metadata]\nhas_public_tests = {has_pub}\nknown_dataset_issue = {known}\n',
            encoding="utf-8",
        )
    assert list_harbor_repositories(tmp_path, "C++_to_Python") == ["clean_repo"]
