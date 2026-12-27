"""Run the offline Harbor verifier (tests/test.sh) after all batches pass public tests."""

import json
import shlex
import shutil
import subprocess
import tempfile
from pathlib import Path

from localization.config import HarborTask

from .file_tools import READONLY_DIRS, SOURCE_LAYOUTS, iter_business_files


def _stage_business_overlay(
    translated_target: Path,
    overlay_dir: Path,
    language: str,
    business_files: set[str] | None,
) -> list[str]:
    """Copy only business source files into the read-only overlay so build/test files stay untouched."""
    skip_dirs = READONLY_DIRS | {".git", ".codegraph"}
    layout = SOURCE_LAYOUTS[language]
    staged: list[str] = []
    candidates = (
        [Path(rel) for rel in sorted(business_files)]
        if business_files is not None
        else iter_business_files(translated_target, language)
    )

    for rel in candidates:
        if any(part in skip_dirs or part.startswith(".") for part in rel.parts):
            continue
        if not any(rel.is_relative_to(root) and rel.suffix in suffixes for root, suffixes in layout.items()):
            continue
        src = (translated_target / rel).resolve()
        if not src.is_file() or not src.is_relative_to(translated_target.resolve()):
            continue
        dst = overlay_dir / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src, dst)
        staged.append(rel.as_posix())
    return staged


def run_harbor_verifier(
    task: HarborTask,
    translated_target: Path,
    logs_dir: Path,
    *,
    business_files: set[str] | None = None,
    timeout_seconds: int = 300,
) -> dict:
    """Reconstruct baseline commit, overlay translated code, and execute tests/test.sh offline."""
    test_script = task.root / "tests" / "test.sh"
    if not test_script.is_file():
        raise ValueError(f"Harbor task is missing evaluation script: {test_script}")

    eval_logs = logs_dir / "harbor_verifier"
    (eval_logs / "verifier").mkdir(parents=True, exist_ok=True)
    (eval_logs / "artifacts").mkdir(parents=True, exist_ok=True)
    runner_log = eval_logs / "verifier_runner.log"

    translated_root = translated_target.resolve()
    bootstrap = (
        "set -euo pipefail\n"
        "mkdir -p /workspace/target_project\n"
        "cp -r /baseline_target/. /workspace/target_project/\n"
        "cd /workspace/target_project\n"
        "if [ -f run_tests.sh ]; then sed -i 's/\\r$//' run_tests.sh && chmod +x run_tests.sh; fi\n"
        "git init -q\n"
        "git config user.email eval@harbor.local\n"
        "git config user.name Harbor\n"
        "git add -A\n"
        "git commit -q -m 'Initial empty translation state'\n"
        'if [ -n "$(ls -A /translated_target 2>/dev/null)" ]; then\n'
        "    cp -r /translated_target/. /workspace/target_project/\n"
        "fi\n"
        "bash /tests/test.sh\n"
    )

    with tempfile.TemporaryDirectory(prefix="harbor-overlay-") as tmp_overlay:
        overlay_dir = Path(tmp_overlay)
        staged_files = _stage_business_overlay(
            translated_root,
            overlay_dir,
            task.target_language,
            business_files,
        )
        command = [
            "docker",
            "run",
            "--rm",
            "--pull",
            "never",
            "--network",
            "none",
            "--mount",
            f"type=bind,source={task.target_dir.resolve()},target=/baseline_target,readonly",
            "--mount",
            f"type=bind,source={overlay_dir.resolve()},target=/translated_target,readonly",
            "--mount",
            f"type=bind,source={(task.root / 'tests').resolve()},target=/tests,readonly",
            "--mount",
            f"type=bind,source={eval_logs.resolve()},target=/logs",
            task.base_image,
            "bash",
            "-c",
            bootstrap,
        ]
        with runner_log.open("w", encoding="utf-8") as stream:
            stream.write(f"$ {shlex.join(command)}\n")
            stream.write(f"# staged_files={staged_files}\n")
            stream.flush()
            try:
                subprocess.run(
                    command,
                    stdout=stream,
                    stderr=subprocess.STDOUT,
                    timeout=timeout_seconds,
                    check=False,
                )
            except (OSError, subprocess.TimeoutExpired) as exc:
                raise RuntimeError(f"Harbor verifier container failed; see {runner_log}") from exc

    reward_txt = eval_logs / "verifier" / "reward.txt"
    if not reward_txt.is_file():
        raise RuntimeError(f"Harbor verifier did not produce reward.txt; see {runner_log}")
    reward = float(reward_txt.read_text(encoding="utf-8").strip())

    reward_json = eval_logs / "verifier" / "reward.json"
    metrics = json.loads(reward_json.read_text(encoding="utf-8")) if reward_json.is_file() else {}
    return {
        "reward": reward,
        "passed": reward == 1.0,
        "base_image": task.base_image,
        "staged_files": staged_files,
        "verifier_dir": str(eval_logs / "verifier"),
        "metrics": metrics,
    }
