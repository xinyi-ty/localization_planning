"""Public-test assembly isomorphism checks, feedback retries, and sandboxed publishing."""

import logging
import os
import shutil
import tempfile
from collections import Counter
from collections.abc import Iterator
from pathlib import Path

from . import llm
from .assembly_constraints import prepare_round
from .assembly_render import render_ranges
from .codegraph import CodeGraph, GraphError, request_scope
from .file_context import SourceText, check_snapshot, snapshot_roots
from .prompts import RANGE_ASSEMBLY_PROMPT, build_messages
from .public_test_analysis import analyze_tests, test_label, unit_identity
from .public_test_plan import finalize_batches

logger = logging.getLogger(__name__)


def _validate_files(
    files: dict[str, str],
    constraints: dict,
    analysis: dict,
    graph: CodeGraph,
) -> None:
    """Re-index assembled files in isolation and verify exact test and definition fidelity."""
    originals = {name: row for name, row in analysis["files"].items() if "source" in row}
    # Always validate in a fresh directory to avoid overwriting the source index or reusing stale cache.
    with tempfile.TemporaryDirectory(prefix="localization-check-") as temporary:
        target = Path(temporary) / "target_project"
        roots = [target / name for name in constraints["target_layout"]]
        for root in roots:
            root.mkdir(parents=True, exist_ok=True)
        for name, text in files.items():
            path = target / name
            path.parent.mkdir(parents=True, exist_ok=True)
            raw = text.encode(originals[name]["encoding"])
            if constraints["language"] == "Python":
                compile(raw, name, "exec", dont_inherit=True)
            path.write_bytes(raw)
        observed = analyze_tests(roots, constraints["language"], graph)

    # Line numbers shift in assembled files, so match cases by path, owner, name, and source text.
    def case_signature(result, row):
        unit = next(unit for unit in result["units"] if unit_identity(unit) == unit_identity(row["unit"]))
        return row["case"]["filePath"], row["container"], test_label(row), unit["source"].strip()

    expected = Counter(
        case_signature(analysis, row) for row in analysis["cases"] if row["case"] in constraints["cases"]
    )
    actual = Counter(case_signature(observed, row) for row in observed["cases"])
    if actual != expected:
        missing = [f"{file} {owner}.{name}" for file, owner, name, _ in (expected - actual).elements()]
        extra = [f"{file} {owner}.{name}" for file, owner, name, _ in (actual - expected).elements()]
        raise ValueError(
            f"Assembled suite mismatch (missing, modified, future, or duplicate tests): "
            f"missing_or_changed={missing}, extra={extra}"
        )
    # Verify exact body text for required test and helper definitions.
    required = {unit_identity(ref) for ref in constraints["required_units"]}
    present = Counter((unit["filePath"], unit["source"].strip()) for unit in observed["units"])
    required_counts = Counter(
        (unit["filePath"], unit["source"].strip()) for unit in analysis["units"] if unit_identity(unit) in required
    )
    if required_counts - present:
        raise ValueError("Assembly modified or omitted a required test or helper definition")
    for declaration in constraints.get("required_declarations", ()):
        name = declaration["filePath"]
        original_lines = originals[name]["source"].splitlines(keepends=True)
        text = "".join(original_lines[declaration["startLine"] - 1 : declaration["endLine"]])
        if text not in files.get(name, ""):
            raise ValueError(
                f"Assembly omitted or modified a type declaration referenced by public tests: "
                f"{name} {declaration['qualifiedName']} "
                f"(original lines {declaration['startLine']}-{declaration['endLine']})"
            )
    original_helpers = Counter(
        (unit["filePath"], unit["source"].strip()) for unit in analysis["units"] if unit["kind"] != "test"
    )
    actual_helpers = Counter(
        (unit["filePath"], unit["source"].strip()) for unit in observed["units"] if unit["kind"] != "test"
    )
    if actual_helpers - original_helpers:
        raise ValueError("Assembly altered the original implementation of a helper definition")


def _assemble_round(stage: dict, analysis: dict, graph: CodeGraph, number: int) -> dict[str, str]:
    """Request line-range selections from the LLM and retry via feedback on validation failure."""
    constraints = stage["constraints"]
    payload = {**stage["context"], "constraints": constraints}

    def validate_round(response: dict) -> dict[str, str]:
        selection = llm.json_response(response)
        try:
            files = render_ranges(
                selection,
                analysis,
                constraints["fixed_lines"],
                declarations=stage.get("file_declarations"),
                blocked_lines=stage.get("blocked_lines"),
            )
            logger.info("Assembly LLM call finished for round %d (usage=%s)", number, response.get("usage"))
            _validate_files(files, constraints, analysis, graph)
        except (ValueError, SyntaxError) as exc:
            if isinstance(exc, llm.FeedbackError) or str(exc).startswith("SOURCE_CHANGED"):
                raise
            feedback = llm.FeedbackError(str(exc))
            for note in getattr(exc, "__notes__", ()):
                feedback.add_note(note)
            raise feedback from exc
        return files

    def rebuild_with_error(
        _messages: list[dict[str, str]],
        response: dict,
        exc: llm.FeedbackError,
        _attempt: int,
    ) -> list[dict[str, str]]:
        updated = {
            **payload,
            "previous_selection": str(response.get("content", ""))[: llm.FEEDBACK_REPLY_LIMIT],
            "validation_error": "\n".join([str(exc), *getattr(exc, "__notes__", ())]),
        }
        return build_messages(RANGE_ASSEMBLY_PROMPT, updated)

    files, _ = llm.request_with_feedback(
        build_messages(RANGE_ASSEMBLY_PROMPT, payload),
        validate_round,
        f"assembly_round_{number}",
        max_retries=2,
        build_feedback=rebuild_with_error,
    )
    return files


def _write_round(
    candidate_files: dict[str, str],
    constraints: dict,
    analysis: dict,
    round_dir: Path,
) -> list[str]:
    """Write validated test files and copy original public-test resource files."""
    target = Path(round_dir)
    target.mkdir(parents=True, exist_ok=True)
    for name, text in candidate_files.items():
        path = target / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(text.encode(analysis["files"][name]["encoding"]))
    root = Path(analysis["snapshot"]["root"])
    for name, row in analysis["files"].items():
        if row.get("resource"):
            path = target / name
            path.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(root / name, path)
    names = sorted({ref["filePath"] for ref in constraints["cases"]})
    return [str(target / name) for name in names]


def _assembly_output(output: Path, analysis: dict) -> Path:
    """Validate output directory for standalone and iterative assembly modes."""
    if not output.is_absolute():
        raise ValueError("Output directory must be an absolute path")
    if output.is_symlink():
        raise FileExistsError("Refusing to overwrite existing output directory: " + str(output))
    output = output.resolve()
    roots = snapshot_roots(analysis["snapshot"])
    if any(output.is_relative_to(p) or p.is_relative_to(output) for p in roots):
        raise ValueError("Output directory must not overlap original test directories")
    if output.exists():
        raise FileExistsError("Refusing to overwrite existing output directory: " + str(output))
    output.parent.mkdir(parents=True, exist_ok=True)
    return output


@request_scope
def _write_checked_round(
    batches: dict[int, list[dict]],
    index: int,
    previous: dict[str, str],
    analysis: dict,
    graph: CodeGraph,
    target: Path,
) -> list[str]:
    """Prepare, assemble, validate, and materialize one cumulative round."""
    stage = prepare_round(batches, index, previous, analysis, graph)
    candidate = _assemble_round(stage, analysis, graph, index)
    return _write_round(candidate, stage["constraints"], analysis, target)


def iter_assembled_tests(
    batches: dict[int | str, list[dict]],
    analysis: dict,
    graph: CodeGraph,
    *,
    output_dir: Path,
) -> Iterator[tuple[int, list[str]]]:
    """Lazily materialize the next cumulative public-test suite when requested."""
    check_snapshot(analysis["snapshot"])
    batches = finalize_batches(batches, analysis, require_all=True)
    output = _assembly_output(output_dir, analysis)
    output.mkdir()
    previous: dict[str, str] = {}
    for index in batches:
        round_dir = output / f"round_{index:03d}"
        try:
            with tempfile.TemporaryDirectory(prefix=".assemble-", dir=output) as temporary:
                staging = Path(temporary) / "round"
                target = staging / "target_project"
                paths = _write_checked_round(batches, index, previous, analysis, graph, target)
                previous = {
                    path.relative_to(target).as_posix(): SourceText(
                        path.read_bytes(), analysis["language"] == "Python"
                    ).text
                    for path in target.rglob("*")
                    if path.is_file() and "source" in analysis["files"].get(path.relative_to(target).as_posix(), {})
                }
                staging.rename(round_dir)
        except (ValueError, SyntaxError, GraphError, OSError) as exc:
            logger.error("Assembly round %s failed: %s", index, exc)
            exc.add_note(f"Cumulative public-test assembly failed for round {index}")
            raise
        yield index, [str(round_dir / Path(path).relative_to(staging)) for path in paths]


def materialize_original_tests(
    batches: dict[int | str, list[dict]],
    analysis: dict,
    *,
    output_dir: Path,
) -> Iterator[tuple[int, list[str]]]:
    """Materialize original public-test files untouched for single-batch ablation."""
    check_snapshot(analysis["snapshot"])
    batches = finalize_batches(batches, analysis, require_all=True)
    if len(batches) != 1:
        raise ValueError("Original-test materialization requires a single batch")
    output = _assembly_output(output_dir, analysis)
    output.mkdir()
    index = next(iter(batches))
    round_dir = output / f"round_{index:03d}"
    source_root = Path(analysis["snapshot"]["root"])
    with tempfile.TemporaryDirectory(prefix=".assemble-", dir=output) as temporary:
        staging = Path(temporary) / "round"
        target = staging / "target_project"
        target.mkdir(parents=True)
        for name in sorted(analysis["files"]):
            destination = target / name
            destination.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(source_root / name, destination)
        staging.rename(round_dir)
    names = sorted({ref["filePath"] for ref in batches[index]})
    yield index, [str(round_dir / "target_project" / name) for name in names]


def assemble_tests(
    batches: dict[int | str, list[dict]],
    analysis: dict,
    graph: CodeGraph,
    *,
    output_dir: str | Path | None = None,
) -> dict[int, list[str]]:
    """Standalone assembly entry point that publishes only after all rounds pass."""
    output = (
        Path(output_dir)
        if output_dir is not None
        else Path(tempfile.gettempdir()) / ("localization-rounds-" + os.urandom(8).hex())
    )
    output = _assembly_output(output, analysis)
    with tempfile.TemporaryDirectory(prefix=".assemble-", dir=output.parent) as temporary:
        staging = Path(temporary) / "result"
        rounds = dict(iter_assembled_tests(batches, analysis, graph, output_dir=staging))
        staging.rename(output)
    return {
        number: [str(output / Path(path).relative_to(staging)) for path in paths] for number, paths in rounds.items()
    }
