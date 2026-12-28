"""Translate a repository batch by batch and run cumulative offline Docker tests."""

import argparse
import json
import logging
import shutil
import sys
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from localization import Localization, llm
from localization.config import (
    PAIRS,
    ablation_settings,
    files_under,
    list_harbor_repositories,
    load_config,
    load_harbor_task,
    pair_name,
    public_directories,
)
from localization.file_context import SourceText
from localization.llm import load_model_settings
from localization.mapping_sources import is_test_file

from .build_config import prepare_target_test_config
from .file_tools import SOURCE_LAYOUTS
from .harbor_verifier import run_harbor_verifier
from .target_dependencies import find_target_dependencies
from .target_project import PublishedTranslation, prepare_candidate, publish_project, seed_initial_business_files
from .target_verification import probe_compilation, run_target_tests
from .translate_batch import translate_batch, translate_repair


@dataclass(frozen=True)
class RepositoryPaths:
    """Isolated source repository, original public tests, and published target project."""

    source: Path
    original_tests: Path
    target: Path


# Maximum compile/runtime diagnostic repair rounds per batch before failing.
MAX_REPAIR_ROUNDS = 2
CONSOLE_FORMAT = "%(asctime)s [%(levelname)s] %(message)s"
CONSOLE_DATEFMT = "%H:%M:%S"
FILE_FORMAT = "%(asctime)s [%(levelname)s] [%(name)s] %(message)s"
FILE_DATEFMT = "%Y-%m-%d %H:%M:%S"

logger = logging.getLogger("translation.main")


def _configure_logging() -> None:
    """Keep console concise (translation INFO, localization WARNING); detailed INFO goes to run.log."""
    fmt = logging.Formatter(CONSOLE_FORMAT, CONSOLE_DATEFMT)
    for name, level in (("translation", logging.INFO), ("localization", logging.WARNING)):
        pkg_logger = logging.getLogger(name)
        pkg_logger.setLevel(level)
        pkg_logger.propagate = False
        if not any(
            isinstance(h, logging.StreamHandler) and getattr(h, "stream", None) is sys.stderr
            for h in pkg_logger.handlers
        ):
            handler = logging.StreamHandler(sys.stderr)
            handler.setLevel(level)
            handler.setFormatter(fmt)
            pkg_logger.addHandler(handler)


def write_summary(path: Path, summary: dict) -> None:
    path.write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")


def _run_metrics(started: float, usage: llm.LLMUsageTracker, repair_rounds: int) -> dict:
    return {
        "elapsed_seconds": round(time.perf_counter() - started, 3),
        "llm": usage.snapshot(),
        "repair_rounds": repair_rounds,
    }


def _is_source_test_path(rel: Path) -> bool:
    return is_test_file(rel) or rel.stem.startswith("test_") or rel.stem.endswith(("_test", "_tests", "Test", "Tests"))


def _full_source_ranges(source_root: Path, source_language: str) -> dict:
    """Collect full-file spans for all source business files when localization is disabled."""
    suffixes = {ext for exts in SOURCE_LAYOUTS[source_language].values() for ext in exts}
    project_spans: list[dict] = []
    for path in files_under(source_root):
        rel = path.relative_to(source_root)
        if path.suffix not in suffixes or _is_source_test_path(rel):
            continue
        lines = SourceText(path.read_bytes(), source_language == "Python").text.splitlines()
        if not lines:
            continue
        rel_posix = rel.as_posix()
        project_spans.append(
            {
                "filePath": rel_posix,
                "name": path.stem,
                "startLine": 1,
                "endLine": len(lines),
            }
        )
    if not project_spans:
        raise ValueError(f"No {source_language} business source files found under {source_root}")
    return {"entry_units": [], "dependencies": {"project": project_spans, "external": []}}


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
    metrics: dict,
    extra: dict | None = None,
) -> None:
    """Record a deferred batch and roll its unmapped cases into subsequent batches."""
    pending_cases.extend(new_cases)
    batch_summary.update(mode=mode, mapping="no_confirmed_functions", metrics=metrics, **(extra or {}))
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
    """Map tests and extract source slices; fail on final batch if no entries exist."""
    functions = locator.map_tests(repo_name, {number: effective_new_cases})[number]
    write_summary(
        batch_logs / "mapping.json",
        {
            "batch": number,
            "cases": effective_new_cases,
            "functions": functions,
        },
    )
    if functions:
        ranges = locator.extract_source(repo_name, functions)
        write_summary(batch_logs / "source_ranges.json", ranges)
        if not ranges.get("entry_units"):
            raise ValueError(f"{repo_name} batch {number} source extraction returned no entry units")
        return {"source_functions": functions, "source_ranges": ranges}
    if last_passed_batch is None and number == last_batch:
        raise ValueError(
            f"{repo_name} batch {number} mapping returned no source functions with no prior passing translation"
        )
    if last_passed_batch is not None:
        batch_summary.update(
            mode="reuse_previous", mapping="no_confirmed_functions", generated_files=[], implemented=[]
        )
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
    """Run compile probe, cumulative public tests, and diagnostic repair rounds."""
    has_translation = batch_input is not None
    repair_round = 0
    while True:
        if has_translation or repair_round > 0:
            set_phase("compile_probe")
            diagnostics = probe_compilation(
                locator.target, cumulative_cases, candidate, batch_logs, base_image=base_image
            )
            if diagnostics and repair_round < MAX_REPAIR_ROUNDS:
                repair_round += 1
                set_phase(f"repair_compile_{repair_round}")
                translation = translate_repair(
                    batch_input,
                    candidate,
                    test_paths,
                    build_files,
                    batch_logs,
                    published,
                    target_dependencies,
                    diagnostics,
                    repair_round,
                )
                batch_summary["repairs"] = batch_summary.get("repairs", 0) + 1
                batch_summary.update(translation)
                continue

        set_phase("public_tests")
        try:
            return run_target_tests(
                locator.target,
                cumulative_cases,
                paths.original_tests,
                candidate,
                batch_logs,
                locator.graph,
                base_image=base_image,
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
            set_phase(f"repair_tests_{repair_round}")
            translation = translate_repair(
                batch_input,
                candidate,
                test_paths,
                build_files,
                batch_logs,
                published,
                target_dependencies,
                diagnostics,
                repair_round,
            )
            batch_summary["repairs"] = batch_summary.get("repairs", 0) + 1
            batch_summary.update(translation)


def run_repository(config: dict) -> dict:
    """Plan once, then assemble, localize, translate, verify, and publish batch by batch."""
    repo_started = time.perf_counter()
    phase, repo_name, number = "config", "<unloaded>", None
    logs, batch_logs, run_log = None, None, None
    batch_started = repo_started
    batch_usage: llm.LLMUsageTracker | None = None
    prev_loc_level = logging.NOTSET
    prev_trans_level = logging.NOTSET
    batch_summary = {}
    total_repair_rounds = 0
    ablation = ablation_settings(config)
    summary = {"status": "running", "last_passed_batch": None, "batches": {}, "ablation": ablation}
    with llm.usage_scope() as repo_usage:
        try:
            # 1. Prepare isolated workspace and log directory.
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
                raise ValueError("Output directory must be outside the dataset directory")

            phase = "init_workspace"
            work_repo.mkdir(parents=True)
            log_dir.mkdir(parents=True)
            logs = log_dir
            target_directory = "input/target_project"
            paths = RepositoryPaths(
                source=work_repo / "source_project",
                original_tests=work_repo / target_directory,
                target=work_repo / "target_project",
            )
            summary.update(
                repository=repo_name,
                translation_pair=pair,
                base_image=task.base_image,
                target_project=str(paths.target),
            )

            # Attach one unified INFO file handler (run.log) to both translation and localization loggers.
            loc_logger = logging.getLogger("localization")
            trans_logger = logging.getLogger("translation")
            prev_loc_level = loc_logger.level
            prev_trans_level = trans_logger.level
            if loc_logger.level == logging.NOTSET or loc_logger.level > logging.INFO:
                loc_logger.setLevel(logging.INFO)
            if trans_logger.level == logging.NOTSET or trans_logger.level > logging.INFO:
                trans_logger.setLevel(logging.INFO)
            run_log = logging.FileHandler(logs / "run.log", encoding="utf-8")
            run_log.setLevel(logging.INFO)
            run_log.setFormatter(logging.Formatter(FILE_FORMAT, FILE_DATEFMT))
            loc_logger.addHandler(run_log)
            trans_logger.addHandler(run_log)
            total_batches = 0

            def _set_phase(name: str) -> None:
                nonlocal phase
                phase = name

            logger.info("[%s] Starting repository (%s)", repo_name, pair)
            phase = "copy_workspace"
            # Preserve original public tests for position verification; index is rebuilt inside workspace.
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

            # 2. Plan batches once; advance cumulative test assembly lazily per batch.
            phase = "planning"
            test_roots = public_directories(paths.original_tests)
            if ablation["disable_batching"]:
                batches = locator.single_batch_tests(pair, repo_name)
                assembled_rounds = locator.iter_original_tests(batches, test_roots, output_dir=assembly)
                logger.info("[%s] Batching disabled by ablation; running all cases as 1 batch", repo_name)
            else:
                batches = locator.plan_tests(pair, repo_name)
                assembled_rounds = locator.iter_assembled_tests(batches, test_roots, output_dir=assembly)
                logger.info("[%s] Planned %d batches", repo_name, len(batches))
            total_batches = len(batches)
            write_summary(logs / "plan.json", batches)
            summary["batches"] = dict.fromkeys(batches, "not_run")
            write_summary(logs / "summary.json", summary)

            # 3. Run each batch through assembly, mapping, translation, verification, and publish.
            cumulative_cases: list[dict] = []
            pending_cases: list[dict] = []
            last_batch = max(batches)
            initial_files = seed_initial_business_files(paths.original_tests, paths.target, locator.target)
            published = PublishedTranslation(files=set(initial_files))
            for number, new_cases in batches.items():
                batch_started = time.perf_counter()
                with llm.usage_scope() as active_batch_usage:
                    batch_usage = active_batch_usage
                    phase = "init_batch"
                    batch_summary = {"repository": repo_name, "translation_pair": pair, "batch": number}
                    batch_logs = logs / f"batch_{number:03d}"
                    batch_logs.mkdir()
                    summary["batches"][number] = "running"

                    phase = "assembly"
                    round_number, assembled_files = next(assembled_rounds)
                    if round_number != number:
                        raise RuntimeError(f"Assembly round {round_number} does not match batch {number}")
                    assembled = assembly / f"round_{number:03d}" / "target_project"
                    write_summary(
                        batch_logs / "assembly.json",
                        {
                            "round": number,
                            "directory": str(assembled),
                            "files": [str(f) for f in assembled_files],
                        },
                    )

                    phase = "mapping_and_extract"
                    cumulative_cases.extend(new_cases)
                    # Deferred cases are already included in cumulative public tests, so remapping
                    # must cover them together with the new batch.
                    effective_new_cases = [*pending_cases, *new_cases]
                    if pending_cases:
                        batch_summary["remapped_pending_cases"] = len(pending_cases)
                    if ablation["disable_localization"]:
                        ranges = _full_source_ranges(paths.source, locator.source)
                        write_summary(
                            batch_logs / "mapping.json",
                            {
                                "batch": number,
                                "cases": effective_new_cases,
                                "functions": [],
                                "ablation": "disable_localization",
                            },
                        )
                        write_summary(batch_logs / "source_ranges.json", ranges)
                        located = {"source_functions": [], "source_ranges": ranges}
                    else:
                        located = _locate_batch_work(
                            locator,
                            repo_name,
                            number,
                            effective_new_cases,
                            summary["last_passed_batch"],
                            last_batch,
                            batch_summary,
                            batch_logs,
                        )
                    if located is None and summary["last_passed_batch"] is None:
                        logger.info(
                            "[%s] Batch %d/%d deferred (no confirmed mapping yet)", repo_name, number, total_batches
                        )
                        _record_deferred_batch(
                            new_cases,
                            pending_cases,
                            batch_summary,
                            summary,
                            batch_logs,
                            logs,
                            number,
                            phase,
                            "defer_until_first_mapping",
                            _run_metrics(batch_started, active_batch_usage, 0),
                        )
                        batch_usage = None
                        continue

                    phase = "prepare_candidate"
                    candidate = batch_logs / "target_project"
                    test_paths = prepare_candidate(
                        assembled,
                        assembled_files,
                        candidate,
                        paths.target,
                        published.files,
                    )

                    phase = "build_config"
                    build_files = prepare_target_test_config(
                        locator.target,
                        cumulative_cases,
                        candidate,
                        original_tests=paths.original_tests,
                    )
                    batch_summary["build_config"] = {"files": list(build_files)}
                    batch_input: dict | None = None
                    target_dependencies: list[dict] = []
                    if located is not None:
                        phase = "target_dependencies"
                        target_dependencies = (
                            find_target_dependencies(
                                locator.graph,
                                locator.target,
                                paths.original_tests,
                                candidate,
                                effective_new_cases,
                                test_paths,
                                published.files,
                            )
                            if summary["last_passed_batch"] is not None
                            else []
                        )

                        # Graph index is transient candidate data; keep test reports in batch logs.
                        graph_index = candidate / ".codegraph"
                        if graph_index.is_dir():
                            shutil.rmtree(graph_index)

                        phase = "translation"
                        batch_input = {
                            "repository": repo_name,
                            "batch": number,
                            "source_root": paths.source,
                            "source_language": locator.source,
                            "target_language": locator.target,
                            "new_cases": effective_new_cases,
                            **located,
                        }
                        translation = translate_batch(
                            batch_input,
                            candidate,
                            test_paths,
                            build_files,
                            batch_logs,
                            published,
                            target_dependencies,
                        )
                        batch_summary.update(translation)

                    tested, deferred_reuse = _verify_and_repair_batch(
                        locator,
                        paths,
                        number,
                        last_batch,
                        cumulative_cases,
                        candidate,
                        test_paths,
                        build_files,
                        batch_logs,
                        published,
                        batch_input,
                        target_dependencies,
                        batch_summary,
                        _set_phase,
                        base_image=task.base_image,
                    )
                    repairs = int(batch_summary.get("repairs", 0))
                    total_repair_rounds += repairs
                    if deferred_reuse is not None:
                        logger.info(
                            "[%s] Batch %d/%d deferred (reuse_previous failed)", repo_name, number, total_batches
                        )
                        _record_deferred_batch(
                            new_cases,
                            pending_cases,
                            batch_summary,
                            summary,
                            batch_logs,
                            logs,
                            number,
                            phase,
                            "defer_reuse_failure",
                            _run_metrics(batch_started, active_batch_usage, repairs),
                            {"reuse_error": deferred_reuse},
                        )
                        batch_usage = None
                        continue
                    batch_summary.update(tested)

                    phase = "publish"
                    logger.info(
                        "[%s] Batch %d/%d passed (%d test instances)",
                        repo_name,
                        number,
                        total_batches,
                        tested.get("passed_instances", 0),
                    )
                    previous = batch_logs / "previous_target_project"
                    publish_project(candidate, paths.target, previous)
                    pending_cases.clear()
                    published.record(batch_summary)
                    summary["last_passed_batch"] = number

                    phase = "save_batch_summary"
                    batch_metrics = _run_metrics(batch_started, active_batch_usage, repairs)
                    write_summary(
                        batch_logs / "summary.json",
                        {
                            **batch_summary,
                            "status": "passed",
                            "stage": "completed",
                            "metrics": batch_metrics,
                        },
                    )
                    summary["batches"][number] = "passed"
                    write_summary(logs / "summary.json", summary)
                    batch_usage = None
                    phase = "cleanup_previous"
                    if previous.exists():
                        shutil.rmtree(previous)

            logger.info("[%s] All %d batches passed public tests", repo_name, total_batches)

            # 4. Run offline Harbor private-test verification (results are never fed back to the LLM).
            number, batch_logs = None, None
            phase = "harbor_verification"
            harbor_result = run_harbor_verifier(
                task,
                paths.target,
                logs,
                business_files=published.files,
            )
            summary["harbor_verification"] = harbor_result
            repo_metrics = _run_metrics(repo_started, repo_usage, total_repair_rounds)
            logger.info(
                "[%s] Harbor private verification finished: reward=%s (elapsed=%.1fs, tokens=%d)",
                repo_name,
                harbor_result["reward"],
                repo_metrics["elapsed_seconds"],
                repo_metrics["llm"]["total_tokens"],
            )

            # 5. Keep assembly artifacts for error analysis and write final repository summary.
            phase = "save_repo_summary"
            summary.update(status="passed", metrics=repo_metrics)
            write_summary(logs / "summary.json", summary)
            return summary
        except Exception as exc:
            # Record progress before re-raising with full traceback.
            diagnostics = batch_logs or logs
            batch_label = f"batch {number}" if number is not None else "before first batch"
            location = f"repository={repo_name}, {batch_label}, stage={phase}"
            if diagnostics is not None:
                location += f", logs={diagnostics}"
            error = "\n".join([str(exc), *getattr(exc, "__notes__", []), location])
            exc.add_note(location)
            if logs is not None:
                repo_metrics = _run_metrics(repo_started, repo_usage, total_repair_rounds)
                summary.update(status="failed", stage=phase, error=error, metrics=repo_metrics)
                batch_failed = number is not None and summary["batches"].get(number) != "passed"
                if batch_failed:
                    summary["failed_batch"] = number
                    summary["batches"][number] = "failed"
                try:
                    if batch_failed and batch_logs is not None and batch_logs.is_dir():
                        fail_batch_summary = {
                            **batch_summary,
                            "status": "failed",
                            "stage": phase,
                            "error": error,
                        }
                        if batch_usage is not None:
                            fail_batch_summary["metrics"] = _run_metrics(
                                batch_started,
                                batch_usage,
                                int(batch_summary.get("repairs", 0)),
                            )
                        write_summary(batch_logs / "summary.json", fail_batch_summary)
                    write_summary(logs / "summary.json", summary)
                except OSError as summary_error:
                    exc.add_note(f"Failed to write summary: {summary_error}")
            raise
        finally:
            if run_log is not None:
                loc_logger = logging.getLogger("localization")
                trans_logger = logging.getLogger("translation")
                loc_logger.removeHandler(run_log)
                trans_logger.removeHandler(run_log)
                loc_logger.setLevel(prev_loc_level)
                trans_logger.setLevel(prev_trans_level)
                run_log.close()


def _model_dir_name() -> str:
    """Read and validate LLM_MODEL as the output subdirectory name."""
    model = Path(load_model_settings()["model"].strip()).name
    if not model or model == "..":
        raise ValueError("LLM_MODEL does not produce a valid model directory name")
    return model


def resolve_repositories(config: dict) -> tuple[str, str, list[str], list[str]]:
    """Resolve pending repositories from all_projects / projects, skipping existing workspaces."""
    dataset = config["dataset"]
    pair = pair_name(f"{dataset['source_lang']}_to_{dataset['target_lang']}")
    dataset_root = Path(dataset["path"]).expanduser().resolve()
    all_projects = dataset.get("all_projects")
    if type(all_projects) is not bool:
        raise ValueError("dataset.all_projects must be a boolean (true or false)")
    if all_projects:
        candidates = list_harbor_repositories(dataset_root, pair)
    else:
        projects = dataset.get("projects")
        if (
            not isinstance(projects, list)
            or not projects
            or any(not isinstance(name, str) or not name.strip() for name in projects)
        ):
            raise ValueError(
                "dataset.projects must be a non-empty list of repository names when dataset.all_projects is false"
            )
        candidates = list(dict.fromkeys(name.strip() for name in projects))

    model = _model_dir_name()
    workspace_pair = (Path(config["output_dir"]).expanduser() / model).resolve() / "workspace" / pair
    pending: list[str] = []
    skipped: list[str] = []
    for name in candidates:
        if (workspace_pair / name).is_dir():
            logger.info("[%s] Workspace already exists; skipping", name)
            skipped.append(name)
        else:
            pending.append(name)
    return pair, model, pending, skipped


def _aggregate_repo_metrics(results: dict[str, dict], started: float) -> dict:
    llm_calls = prompt_tokens = completion_tokens = total_tokens = repair_rounds = 0
    for item in results.values():
        metrics = item.get("metrics") or {}
        llm_stats = metrics.get("llm") or {}
        llm_calls += int(llm_stats.get("calls") or 0)
        prompt_tokens += int(llm_stats.get("prompt_tokens") or 0)
        completion_tokens += int(llm_stats.get("completion_tokens") or 0)
        total_tokens += int(llm_stats.get("total_tokens") or 0)
        repair_rounds += int(metrics.get("repair_rounds") or 0)
    return {
        "elapsed_seconds": round(time.perf_counter() - started, 3),
        "llm_calls": llm_calls,
        "prompt_tokens": prompt_tokens,
        "completion_tokens": completion_tokens,
        "total_tokens": total_tokens,
        "repair_rounds": repair_rounds,
    }


def run_repositories(config: dict) -> dict:
    """Run all configured repositories serially, isolating per-repo failures."""
    ablation = ablation_settings(config)
    pair_started = time.perf_counter()
    pair, model, pending, skipped = resolve_repositories(config)
    logs_pair = (Path(config["output_dir"]).expanduser() / model).resolve() / "logs" / pair
    passed: list[str] = []
    failed: list[str] = []
    results: dict[str, dict] = {name: {"status": "skipped", "reason": "workspace_exists"} for name in skipped}

    total = len(pending)
    for index, repo_name in enumerate(pending, 1):
        logger.info("[%d/%d] Starting %s/%s", index, total, pair, repo_name)
        repo_config = {**config, "dataset": {**config["dataset"], "repository": repo_name}}
        repo_started = time.perf_counter()
        try:
            repo_summary = run_repository(repo_config)
        except Exception as exc:  # Isolate single-repo failures in batch runs.
            logger.error("[%d/%d] Repository %s failed: %s", index, total, repo_name, exc)
            failed.append(repo_name)
            results[repo_name] = {
                "status": "failed",
                "error": str(exc),
                "elapsed_seconds": round(time.perf_counter() - repo_started, 3),
            }
        else:
            passed.append(repo_name)
            results[repo_name] = {
                "status": "passed",
                "reward": repo_summary.get("harbor_verification", {}).get("reward"),
                "metrics": repo_summary.get("metrics"),
            }

    summary = {
        "translation_pair": pair,
        "ablation": ablation,
        "total": len(pending) + len(skipped),
        "passed": passed,
        "failed": failed,
        "skipped": skipped,
        "results": results,
        "metrics": _aggregate_repo_metrics(results, pair_started),
    }
    logs_pair.mkdir(parents=True, exist_ok=True)
    write_summary(logs_pair / "run_summary.json", summary)
    logger.info(
        "[%s] Finished pair run: passed=%d failed=%d skipped=%d (elapsed=%.1fs, tokens=%d)",
        pair,
        len(passed),
        len(failed),
        len(skipped),
        summary["metrics"]["elapsed_seconds"],
        summary["metrics"]["total_tokens"],
    )
    return summary


def run_all_pairs(config: dict) -> dict:
    """Run all supported translation pairs present in dataset.path serially and write aggregate summary."""
    ablation = ablation_settings(config)
    all_started = time.perf_counter()
    dataset = config["dataset"]
    dataset_root = Path(dataset["path"]).expanduser().resolve()
    if not dataset_root.is_dir():
        raise ValueError(f"Dataset directory does not exist: {dataset_root}")
    pairs = [pair for pair in sorted(PAIRS) if (dataset_root / pair).is_dir()]
    if not pairs:
        raise ValueError(f"No supported translation-pair directories found under: {dataset_root}")

    pair_summaries: dict[str, dict] = {}
    total = passed = failed = skipped = private_passed = 0
    llm_calls = prompt_tokens = completion_tokens = total_tokens = repair_rounds = 0
    for index, pair in enumerate(pairs, 1):
        source_lang, target_lang = pair.split("_to_")
        logger.info("[Pair %d/%d] Starting %s", index, len(pairs), pair)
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
        private_passed += sum(1 for item in pair_summary["results"].values() if item.get("reward") == 1.0)
        pm = pair_summary.get("metrics") or {}
        llm_calls += int(pm.get("llm_calls") or 0)
        prompt_tokens += int(pm.get("prompt_tokens") or 0)
        completion_tokens += int(pm.get("completion_tokens") or 0)
        total_tokens += int(pm.get("total_tokens") or 0)
        repair_rounds += int(pm.get("repair_rounds") or 0)

    summary = {
        "pairs": pairs,
        "ablation": ablation,
        "total": total,
        "passed": passed,
        "failed": failed,
        "skipped": skipped,
        "private_passed": private_passed,
        "metrics": {
            "elapsed_seconds": round(time.perf_counter() - all_started, 3),
            "llm_calls": llm_calls,
            "prompt_tokens": prompt_tokens,
            "completion_tokens": completion_tokens,
            "total_tokens": total_tokens,
            "repair_rounds": repair_rounds,
        },
        "pair_summaries": pair_summaries,
    }
    logs_root = (Path(config["output_dir"]).expanduser() / _model_dir_name()).resolve() / "logs"
    logs_root.mkdir(parents=True, exist_ok=True)
    write_summary(logs_root / "all_pairs_summary.json", summary)
    logger.info(
        "[All Pairs] Finished: total=%d passed=%d (private_passed=%d) failed=%d skipped=%d (elapsed=%.1fs, tokens=%d)",
        total,
        passed,
        private_passed,
        failed,
        skipped,
        summary["metrics"]["elapsed_seconds"],
        total_tokens,
    )
    return summary


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", default=None, help="Path to config YAML (default: default.yaml at project root)")
    parser.add_argument("--source_lang", default=None, help="Override dataset.source_lang from config")
    parser.add_argument("--target_lang", default=None, help="Override dataset.target_lang from config")
    args = parser.parse_args(argv)
    if bool(args.source_lang) != bool(args.target_lang):
        parser.error("--source_lang and --target_lang must be specified together")
    _configure_logging()
    config = load_config(args.config)
    if args.source_lang and args.target_lang:
        config["dataset"]["source_lang"] = args.source_lang
        config["dataset"]["target_lang"] = args.target_lang
        config["dataset"]["all_pairs"] = False
    all_pairs = config["dataset"].get("all_pairs", False)
    if type(all_pairs) is not bool:
        raise ValueError("dataset.all_pairs must be a boolean (true or false)")
    summary = run_all_pairs(config) if all_pairs else run_repositories(config)
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    if summary["failed"]:
        sys.exit(1)


if __name__ == "__main__":
    main()
