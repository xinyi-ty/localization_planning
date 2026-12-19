"""全批次翻译结束后调用 Harbor Verifier（离线容器执行 tests/test.sh）进行私有测试验收。"""

import argparse
import json
from pathlib import Path
import shlex
import shutil
import subprocess
import tempfile

from localization.config import HarborTask, load_harbor_task

from .file_tools import SOURCE_LAYOUTS, _READONLY_DIRS


def _stage_business_overlay(
    translated_target: Path,
    overlay_dir: Path,
    language: str,
    business_files: set[str] | None,
) -> list[str]:
    """仅收集业务源码文件到只读覆盖层，避免批次构建文件或公测目录污染 Harbor 基线。"""
    skip_dirs = _READONLY_DIRS | {".git", ".codegraph"}
    layout = SOURCE_LAYOUTS[language]
    staged: list[str] = []

    if business_files is not None:
        candidates = [Path(rel) for rel in sorted(business_files)]
    else:
        candidates = []
        for root_name, suffixes in layout.items():
            base = translated_target if root_name == "." else translated_target / root_name
            if not base.is_dir():
                continue
            for path in sorted(base.rglob("*")):
                if path.is_file() and path.suffix in suffixes:
                    candidates.append(path.relative_to(translated_target))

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
    """在离线 Harbor 基础镜像中复现基线提交、覆盖译文并执行 tests/test.sh（不回喂 LLM）。"""
    test_script = task.root / "tests" / "test.sh"
    if not test_script.is_file():
        raise ValueError(f"Harbor 任务缺少评测脚本：{test_script}")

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
        "if [ -n \"$(ls -A /translated_target 2>/dev/null)\" ]; then\n"
        "    cp -r /translated_target/. /workspace/target_project/\n"
        "fi\n"
        "bash /tests/test.sh\n"
    )

    with tempfile.TemporaryDirectory(prefix="harbor-overlay-") as tmp_overlay:
        overlay_dir = Path(tmp_overlay)
        staged_files = _stage_business_overlay(
            translated_root, overlay_dir, task.target_language, business_files,
        )
        command = [
            "docker", "run", "--rm", "--pull", "never", "--network", "none",
            "--mount", f"type=bind,source={task.target_dir.resolve()},target=/baseline_target,readonly",
            "--mount", f"type=bind,source={overlay_dir.resolve()},target=/translated_target,readonly",
            "--mount", f"type=bind,source={(task.root / 'tests').resolve()},target=/tests,readonly",
            "--mount", f"type=bind,source={eval_logs.resolve()},target=/logs",
            task.base_image,
            "bash", "-c", bootstrap,
        ]
        with runner_log.open("w", encoding="utf-8") as stream:
            stream.write(f"$ {shlex.join(command)}\n")
            stream.write(f"# staged_files={staged_files}\n")
            stream.flush()
            try:
                subprocess.run(
                    command, stdout=stream, stderr=subprocess.STDOUT,
                    timeout=timeout_seconds, check=False,
                )
            except (OSError, subprocess.TimeoutExpired) as exc:
                raise RuntimeError(f"Harbor Verifier 容器执行失败，详见 {runner_log}") from exc

    reward_txt = eval_logs / "verifier" / "reward.txt"
    if not reward_txt.is_file():
        raise RuntimeError(f"Harbor Verifier 未生成 reward.txt，详见 {runner_log}")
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


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dataset", required=True, help="Harbor 数据集根目录")
    parser.add_argument("--pair", required=True, help="翻译对名称，例如 Python_to_Rust")
    parser.add_argument("--repo", required=True, help="仓库任务目录名")
    parser.add_argument("--target", required=True, help="已完成翻译的目标工程目录")
    parser.add_argument("--output", required=True, help="验收日志输出目录")
    parser.add_argument("--timeout", type=int, default=300, help="容器超时秒数")
    args = parser.parse_args()

    task = load_harbor_task(Path(args.dataset).expanduser().resolve(), args.pair, args.repo)
    result = run_harbor_verifier(
        task,
        Path(args.target).expanduser().resolve(),
        Path(args.output).expanduser().resolve(),
        timeout_seconds=args.timeout,
    )
    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
