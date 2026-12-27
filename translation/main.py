"""从项目配置逐批翻译一个仓库，运行累计 Docker 公测。"""

import argparse
from collections.abc import Callable
from dataclasses import dataclass
import json
import logging
from pathlib import Path
import shutil
import sys

from localization import Localization
from localization.config import PAIRS, list_harbor_repositories, load_config, load_harbor_task, pair_name, public_directories
from localization.llm import load_model_settings

from .build_config import prepare_target_test_config
from .harbor_verifier import run_harbor_verifier
from .target_dependencies import find_target_dependencies
from .target_project import PublishedTranslation, prepare_candidate, publish_project, seed_initial_business_files
from .target_verification import probe_compilation, run_target_tests
from .translate_batch import translate_batch, translate_repair


@dataclass(frozen=True)
class RepositoryPaths:
    """仓库工作区内的源工程、原公测和正式目标工程。"""

    source: Path
    original_tests: Path
    target: Path


# 编译或运行期契约诊断的回灌次数上限，超过后按原流程报告失败。
MAX_REPAIR_ROUNDS = 2


logger = logging.getLogger("translation.main")


def _configure_logging() -> None:
    """在终端仅输出主流程精简进度与告警；定位模块的 INFO 详细日志保留在 localization.log。"""
    fmt = logging.Formatter("%(asctime)s [%(levelname)s] %(message)s", "%H:%M:%S")
    for name, level in (("translation", logging.INFO), ("localization", logging.WARNING)):
        pkg_logger = logging.getLogger(name)
        pkg_logger.setLevel(level)
        pkg_logger.propagate = False
        if not any(isinstance(h, logging.StreamHandler) and getattr(h, "stream", None) is sys.stderr
                   for h in pkg_logger.handlers):
            handler = logging.StreamHandler(sys.stderr)
            handler.setLevel(level)
            handler.setFormatter(fmt)
            pkg_logger.addHandler(handler)


def write_summary(path: Path, summary: dict) -> None:
    path.write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")


def _record_deferred_batch(
    new_cases: list[dict],
    pending_cases: list[dict],
    batch_summary: dict,
    summary: dict,
    batch_logs: Path,
    logs: Path,
    number: int,
    phase: str,
    mode: str,
    extra: dict | None = None,
) -> None:
    """登记推迟批次并把未确认用例并入后续批次的累计映射清单。"""
    pending_cases.extend(new_cases)
    batch_summary.update(mode=mode, mapping="no_confirmed_functions", **(extra or {}))
    write_summary(batch_logs / "summary.json", {**batch_summary, "status": "deferred", "stage": phase})
    summary["batches"][number] = "deferred"
    write_summary(logs / "summary.json", summary)


def _locate_batch_work(
    locator: Localization,
    repo_name: str,
    number: int,
    effective_new_cases: list[dict],
    last_passed_batch: int | None,
    last_batch: int,
    batch_summary: dict,
    batch_logs: Path,
) -> dict | None:
    """执行本批映射与源码切片并落盘记录；无确认入口时在末批显式失败，其余交由上层推迟或复用。"""
    functions = locator.map_tests(repo_name, {number: effective_new_cases})[number]
    write_summary(batch_logs / "mapping.json", {
        "batch": number, "cases": effective_new_cases, "functions": functions,
    })
    if functions:
        ranges = locator.extract_source(repo_name, functions)
        write_summary(batch_logs / "source_ranges.json", ranges)
        if not ranges.get("entry_units"):
            raise ValueError(f"{repo_name} 第 {number} 批源码获取未返回入口范围")
        return {"source_functions": functions, "source_ranges": ranges}
    if last_passed_batch is None and number == last_batch:
        raise ValueError(f"{repo_name} 第 {number} 批映射未返回源函数，尚无已通过的译文")
    if last_passed_batch is not None:
        batch_summary.update(mode="reuse_previous", mapping="no_confirmed_functions",
                             generated_files=[], implemented=[])
    return None


def _verify_and_repair_batch(
    locator: Localization,
    paths: RepositoryPaths,
    number: int,
    last_batch: int,
    cumulative_cases: list[dict],
    candidate: Path,
    test_paths: list[Path],
    build_files: dict[str, str],
    batch_logs: Path,
    published: PublishedTranslation,
    batch_input: dict | None,
    target_dependencies: list[dict],
    batch_summary: dict,
    set_phase: Callable[[str], None],
    *,
    base_image: str,
) -> tuple[dict | None, str | None]:
    """执行编译探测、累计公测与诊断修复循环；中间批复用失败时返回推迟原因。"""
    has_translation = batch_input is not None
    repair_round = 0
    while True:
        if has_translation or repair_round > 0:
            set_phase("编译探测")
            diagnostics = probe_compilation(locator.target, cumulative_cases, candidate, batch_logs, base_image=base_image)
            if diagnostics and repair_round < MAX_REPAIR_ROUNDS:
                repair_round += 1
                set_phase(f"编译诊断修正 {repair_round}")
                translation = translate_repair(
                    batch_input, candidate, test_paths, build_files, batch_logs,
                    published, target_dependencies, diagnostics, repair_round,
                )
                batch_summary["repairs"] = batch_summary.get("repairs", 0) + 1
                batch_summary.update(translation)
                continue

        set_phase("累计公测验证")
        try:
            return run_target_tests(
                locator.target, cumulative_cases, paths.original_tests, candidate,
                batch_logs, locator.graph, base_image=base_image,
            ), None
        except RuntimeError as exc:
            if not has_translation:
                if number < last_batch:
                    return None, str(exc)
                raise
            diagnostics = getattr(exc, "repair_diagnostics", None)
            if not diagnostics or repair_round >= MAX_REPAIR_ROUNDS:
                raise
            repair_round += 1
            set_phase(f"测试诊断修正 {repair_round}")
            translation = translate_repair(
                batch_input, candidate, test_paths, build_files, batch_logs,
                published, target_dependencies, diagnostics, repair_round,
            )
            batch_summary["repairs"] = batch_summary.get("repairs", 0) + 1
            batch_summary.update(translation)


def run_repository(config: dict) -> dict:
    """一次分批，再逐批组装、定位、翻译、测试和发布。"""
    phase, repo_name, number = "配置", "<未读取>", None
    logs, batch_logs, graph_log = None, None, None
    batch_summary = {}
    summary = {"status": "running", "last_passed_batch": None, "batches": {}}
    try:
        # 1. 准备隔离的工作区和日志目录。
        dataset = config["dataset"]
        repo_name = dataset["repository"]
        pair = pair_name(f"{dataset['source_lang']}_to_{dataset['target_lang']}")
        dataset_root = Path(dataset["path"]).expanduser().resolve()
        task = load_harbor_task(dataset_root, pair, repo_name)
        model = _model_dir_name()
        root = (Path(config["output_dir"]).expanduser() / model).resolve()
        workspace = root / "workspace"
        work_repo = workspace / pair / repo_name
        log_dir = root / "logs" / pair / repo_name
        if any(path.resolve().is_relative_to(dataset_root) for path in (root, work_repo, log_dir)):
            raise ValueError("运行目录须位于数据集之外")

        phase = "初始化运行目录"
        work_repo.mkdir(parents=True)
        log_dir.mkdir(parents=True)
        logs = log_dir
        target_directory = "input/target_project"
        paths = RepositoryPaths(
            source=work_repo / "source_project",
            original_tests=work_repo / target_directory,
            target=work_repo / "target_project",
        )
        summary.update(repository=repo_name, translation_pair=pair, base_image=task.base_image, target_project=str(paths.target))

        # 开启 INFO 级记录以便终端与 localization.log 同步看到定位和模型进度。
        loc_logger = logging.getLogger("localization")
        prev_loc_level = loc_logger.level
        if loc_logger.level == logging.NOTSET or loc_logger.level > logging.INFO:
            loc_logger.setLevel(logging.INFO)
        graph_log = logging.FileHandler(logs / "localization.log", encoding="utf-8")
        loc_logger.addHandler(graph_log)
        total_batches = 0

        def _set_phase(name: str) -> None:
            nonlocal phase
            phase = name

        logger.info("[%s] 开始处理（%s）", repo_name, pair)
        phase = "复制仓库到工作区"
        # 原公测供后续批次核对位置，索引始终在工作区重建。
        ignore_artifacts = shutil.ignore_patterns(".codegraph", ".git")
        shutil.copytree(task.source_dir, paths.source, ignore=ignore_artifacts)
        shutil.copytree(task.target_dir, paths.original_tests, ignore=ignore_artifacts)
        locator = Localization(
            {**config, "dataset": {**dataset, "path": str(workspace)}},
            source_directory="source_project",
            target_directory=target_directory,
            validate_harbor=False,
        )
        assembly = logs / "assembly"

        # 2. 确定全仓分批，组装迭代器由批次循环按需推进。
        phase = "分批"
        batches = locator.plan_tests(pair, repo_name)
        total_batches = len(batches)
        write_summary(logs / "plan.json", batches)
        logger.info("[%s] 共 %d 批", repo_name, total_batches)
        test_roots = public_directories(paths.original_tests)
        assembled_rounds = locator.iter_assembled_tests(batches, test_roots, output_dir=assembly)
        summary["batches"] = dict.fromkeys(batches, "not_run")
        write_summary(logs / "summary.json", summary)

        # 3. 按批准备输入、翻译、验收和发布。
        cumulative_cases: list[dict] = []
        pending_cases: list[dict] = []
        last_batch = max(batches)
        initial_files = seed_initial_business_files(paths.original_tests, paths.target, locator.target)
        published = PublishedTranslation(files=set(initial_files))
        for number, new_cases in batches.items():
            phase = "准备批次日志"
            batch_summary = {"repository": repo_name, "translation_pair": pair, "batch": number}
            batch_logs = logs / f"batch_{number:03d}"
            batch_logs.mkdir()
            summary["batches"][number] = "running"

            phase = "本批累计公测组装"
            round_number, assembled_files = next(assembled_rounds)
            if round_number != number:
                raise RuntimeError(f"组装轮次 {round_number} 与当前批次 {number} 不一致")
            assembled = assembly / f"round_{number:03d}" / "target_project"
            write_summary(batch_logs / "assembly.json", {
                "round": number, "directory": str(assembled), "files": [str(f) for f in assembled_files],
            })

            phase = "本批映射和源码获取"
            cumulative_cases.extend(new_cases)
            # 被推迟批次的用例早已进入累计公测，映射与源码提取必须一并覆盖，
            # 否则它们的源函数永远不会被切片和翻译，累计公测必然缺少符号。
            effective_new_cases = [*pending_cases, *new_cases]
            if pending_cases:
                batch_summary["remapped_pending_cases"] = len(pending_cases)
            located = _locate_batch_work(
                locator, repo_name, number, effective_new_cases,
                summary["last_passed_batch"], last_batch, batch_summary, batch_logs,
            )
            if located is None and summary["last_passed_batch"] is None:
                logger.info("[%s] %d/%d 批已推迟", repo_name, number, total_batches)
                _record_deferred_batch(
                    new_cases, pending_cases, batch_summary, summary, batch_logs, logs,
                    number, phase, "defer_until_first_mapping",
                )
                continue

            phase = "准备候选工程"
            candidate = batch_logs / "target_project"
            test_paths = prepare_candidate(
                assembled, assembled_files, candidate, paths.target, published.files,
            )

            phase = "准备构建配置"
            build_files = prepare_target_test_config(
                locator.target, cumulative_cases, candidate, original_tests=paths.original_tests,
            )
            batch_summary["build_config"] = {"files": list(build_files)}
            batch_input: dict | None = None
            target_dependencies: list[dict] = []
            if located is not None:
                phase = "查询已有目标依赖"
                target_dependencies = (
                    find_target_dependencies(
                        locator.graph, locator.target, paths.original_tests, candidate,
                        effective_new_cases, test_paths, published.files,
                    )
                    if summary["last_passed_batch"] is not None else []
                )

                # 索引是候选工程的临时数据，测试报告留在批次日志目录。
                graph_index = candidate / ".codegraph"
                if graph_index.is_dir():
                    shutil.rmtree(graph_index)

                phase = "翻译"
                batch_input = {
                    "repository": repo_name, "batch": number, "source_root": paths.source,
                    "source_language": locator.source, "target_language": locator.target,
                    "new_cases": effective_new_cases, **located,
                }
                translation = translate_batch(
                    batch_input, candidate, test_paths, build_files, batch_logs,
                    published, target_dependencies,
                )
                batch_summary.update(translation)

            tested, deferred_reuse = _verify_and_repair_batch(
                locator, paths, number, last_batch, cumulative_cases,
                candidate, test_paths, build_files, batch_logs, published,
                batch_input, target_dependencies, batch_summary, _set_phase,
                base_image=task.base_image,
            )
            if deferred_reuse is not None:
                logger.info("[%s] %d/%d 批已推迟（复用前批未通过）", repo_name, number, total_batches)
                _record_deferred_batch(
                    new_cases, pending_cases, batch_summary, summary, batch_logs, logs,
                    number, phase, "defer_reuse_failure", {"reuse_error": deferred_reuse},
                )
                continue
            batch_summary.update(tested)

            phase = "发布本批结果"
            logger.info("[%s] %d/%d 批已完成（通过 %d 个测试实例）",
                        repo_name, number, total_batches, tested.get("passed_instances", 0))
            previous = batch_logs / "previous_target_project"
            publish_project(candidate, paths.target, previous)
            pending_cases.clear()
            published.record(batch_summary)
            summary["last_passed_batch"] = number

            phase = "保存批次结果"
            write_summary(batch_logs / "summary.json", {**batch_summary, "status": "passed", "stage": "完成"})
            summary["batches"][number] = "passed"
            write_summary(logs / "summary.json", summary)
            phase = "清理上一批目录"
            if previous.exists():
                shutil.rmtree(previous)

        # 4. 全部批次结束后执行 Harbor 私有测试验收（结果不回喂 LLM）。
        number, batch_logs = None, None
        phase = "Harbor 私测验收"
        harbor_result = run_harbor_verifier(
            task, paths.target, logs, business_files=published.files,
        )
        summary["harbor_verification"] = harbor_result
        logger.info("[%s] Harbor 私测验收完成：reward=%s", repo_name, harbor_result["reward"])

        # 5. 保留各轮组装产物供排查，写入最终仓库结果。
        phase = "保存仓库结果"
        summary["status"] = "passed"
        write_summary(logs / "summary.json", summary)
        logger.info("[%s] 全部 %d 批已完成", repo_name, total_batches)
        return summary
    except Exception as exc:
        # 仓库入口记录当前进度，再保留原异常和堆栈交给调用者。
        diagnostics = batch_logs or logs
        batch_label = f"第 {number} 批" if number is not None else "批次未开始"
        location = f"仓库 {repo_name}，{batch_label}，阶段：{phase}"
        if diagnostics is not None:
            location += f"，日志目录：{diagnostics}"
        error = "\n".join([str(exc), *getattr(exc, "__notes__", []), location])
        exc.add_note(location)
        if logs is not None:
            summary.update(status="failed", stage=phase, error=error)
            batch_failed = number is not None and summary["batches"].get(number) != "passed"
            if batch_failed:
                summary["failed_batch"] = number
                summary["batches"][number] = "failed"
            try:
                if batch_failed and batch_logs is not None and batch_logs.is_dir():
                    write_summary(batch_logs / "summary.json", {
                        **batch_summary, "status": "failed", "stage": phase, "error": error,
                    })
                write_summary(logs / "summary.json", summary)
            except OSError as summary_error:
                exc.add_note(f"运行摘要写入失败：{summary_error}")
        raise
    finally:
        if graph_log is not None:
            loc_logger = logging.getLogger("localization")
            loc_logger.removeHandler(graph_log)
            loc_logger.setLevel(prev_loc_level)
            graph_log.close()


def _model_dir_name() -> str:
    """读取并校验 LLM_MODEL 作为输出子目录名。"""
    model = Path(load_model_settings()["model"].strip()).name
    if not model or model == "..":
        raise ValueError("LLM_MODEL缺少可用的模型目录名")
    return model


def resolve_repositories(config: dict) -> tuple[str, str, list[str], list[str]]:
    """根据 all_projects / projects 解析待运行仓库列表，跳过已存在工作区的仓库。"""
    dataset = config["dataset"]
    pair = pair_name(f"{dataset['source_lang']}_to_{dataset['target_lang']}")
    dataset_root = Path(dataset["path"]).expanduser().resolve()
    all_projects = dataset.get("all_projects")
    if type(all_projects) is not bool:
        raise ValueError("dataset.all_projects 须为布尔值（true 或 false）")
    if all_projects:
        candidates = list_harbor_repositories(dataset_root, pair)
    else:
        projects = dataset.get("projects")
        if not isinstance(projects, list) or not projects or any(
            not isinstance(name, str) or not name.strip() for name in projects
        ):
            raise ValueError("dataset.all_projects 为 false 时，dataset.projects 须为非空仓库名列表")
        candidates = list(dict.fromkeys(name.strip() for name in projects))

    model = _model_dir_name()
    workspace_pair = (Path(config["output_dir"]).expanduser() / model).resolve() / "workspace" / pair
    pending: list[str] = []
    skipped: list[str] = []
    for name in candidates:
        if (workspace_pair / name).is_dir():
            logger.info("[%s] 已存在工作区，跳过", name)
            skipped.append(name)
        else:
            pending.append(name)
    return pair, model, pending, skipped


def run_repositories(config: dict) -> dict:
    """串行执行配置的全部目标仓库，单仓失败不中断后续仓库并输出翻译对级汇总。"""
    pair, model, pending, skipped = resolve_repositories(config)
    logs_pair = (Path(config["output_dir"]).expanduser() / model).resolve() / "logs" / pair
    passed: list[str] = []
    failed: list[str] = []
    results: dict[str, dict] = {name: {"status": "skipped", "reason": "workspace_exists"} for name in skipped}

    total = len(pending)
    for index, repo_name in enumerate(pending, 1):
        logger.info("[%d/%d] 开始处理仓库 %s/%s", index, total, pair, repo_name)
        repo_config = {**config, "dataset": {**config["dataset"], "repository": repo_name}}
        try:
            repo_summary = run_repository(repo_config)
        except Exception as exc:  # noqa: BLE001 - 单仓失败记入汇总后继续执行后续仓库
            logger.error("[%d/%d] 仓库 %s 失败：%s", index, total, repo_name, exc)
            failed.append(repo_name)
            results[repo_name] = {"status": "failed", "error": str(exc)}
        else:
            passed.append(repo_name)
            results[repo_name] = {
                "status": "passed",
                "reward": repo_summary.get("harbor_verification", {}).get("reward"),
            }

    summary = {
        "translation_pair": pair,
        "total": len(pending) + len(skipped),
        "passed": passed,
        "failed": failed,
        "skipped": skipped,
        "results": results,
    }
    logs_pair.mkdir(parents=True, exist_ok=True)
    write_summary(logs_pair / "run_summary.json", summary)
    logger.info("[%s] 串行任务结束：成功 %d，失败 %d，跳过 %d", pair, len(passed), len(failed), len(skipped))
    return summary


def run_all_pairs(config: dict) -> dict:
    """按翻译对名称顺序串行运行数据集下全部可用翻译对及其仓库，并输出总汇总。"""
    dataset = config["dataset"]
    dataset_root = Path(dataset["path"]).expanduser().resolve()
    if not dataset_root.is_dir():
        raise ValueError(f"数据集目录不存在：{dataset_root}")
    pairs = [pair for pair in sorted(PAIRS) if (dataset_root / pair).is_dir()]
    if not pairs:
        raise ValueError(f"数据集目录下未找到支持的翻译对目录：{dataset_root}")

    pair_summaries: dict[str, dict] = {}
    total = passed = failed = skipped = private_passed = 0
    for index, pair in enumerate(pairs, 1):
        source_lang, target_lang = pair.split("_to_")
        logger.info("[翻译对 %d/%d] 开始运行 %s", index, len(pairs), pair)
        pair_config = {
            **config,
            "dataset": {
                **dataset,
                "source_lang": source_lang,
                "target_lang": target_lang,
                "all_projects": True,
                "all_pairs": False,
            },
        }
        pair_summary = run_repositories(pair_config)
        pair_summaries[pair] = pair_summary
        total += pair_summary["total"]
        passed += len(pair_summary["passed"])
        failed += len(pair_summary["failed"])
        skipped += len(pair_summary["skipped"])
        private_passed += sum(
            1 for item in pair_summary["results"].values() if item.get("reward") == 1.0
        )

    summary = {
        "pairs": pairs,
        "total": total,
        "passed": passed,
        "failed": failed,
        "skipped": skipped,
        "private_passed": private_passed,
        "pair_summaries": pair_summaries,
    }
    logs_root = (Path(config["output_dir"]).expanduser() / _model_dir_name()).resolve() / "logs"
    logs_root.mkdir(parents=True, exist_ok=True)
    write_summary(logs_root / "all_pairs_summary.json", summary)
    logger.info(
        "[全部翻译对] 串行任务结束：总计 %d，成功 %d（私测通过 %d），失败 %d，跳过 %d",
        total, passed, private_passed, failed, skipped,
    )
    return summary


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", default=None, help="配置文件路径（默认读取项目根目录 default.yaml）")
    parser.add_argument("--source_lang", default=None, help="覆盖配置中的 dataset.source_lang")
    parser.add_argument("--target_lang", default=None, help="覆盖配置中的 dataset.target_lang")
    args = parser.parse_args(argv)
    if bool(args.source_lang) != bool(args.target_lang):
        parser.error("--source_lang 和 --target_lang 必须成对指定")
    _configure_logging()
    config = load_config(args.config)
    if args.source_lang and args.target_lang:
        config["dataset"]["source_lang"] = args.source_lang
        config["dataset"]["target_lang"] = args.target_lang
        config["dataset"]["all_pairs"] = False
    all_pairs = config["dataset"].get("all_pairs", False)
    if type(all_pairs) is not bool:
        raise ValueError("dataset.all_pairs 须为布尔值（true 或 false）")
    summary = run_all_pairs(config) if all_pairs else run_repositories(config)
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    if summary["failed"]:
        sys.exit(1)


if __name__ == "__main__":
    main()
