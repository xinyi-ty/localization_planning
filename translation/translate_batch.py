"""Build batch translation/repair prompts, dispatch LLM calls, and write validated outputs."""

import json
from pathlib import Path
from urllib.error import HTTPError

from localization.codegraph import symbol_identity
from localization.file_context import SourceText
from localization.llm import _call_model, request_with_feedback

from .batch_contracts import SOURCE_LAYOUTS, source_blocks, test_texts, validated_files
from .file_tools import iter_business_files
from .system_prompt import build_repair_messages, build_translation_messages
from .target_project import PublishedTranslation


def _batch_context(
    batch: dict,
    project: Path,
    test_paths: list[Path],
    previous: PublishedTranslation,
    target_dependencies: list[dict],
) -> tuple[dict, list[dict], dict[str, str]]:
    """Assemble shared request context, pending entries, and previously published files."""
    source_language = batch["source_language"]
    target_language = batch["target_language"]
    case_paths = {row["filePath"] for row in batch["new_cases"]}
    ranges = batch["source_ranges"]
    blocks = source_blocks(batch["source_root"], ranges, source_language)
    entries = [key for key in batch["source_functions"] if symbol_identity(key) not in previous.implemented]
    reference_entries = [key for key in batch["source_functions"] if symbol_identity(key) in previous.implemented]

    target_files = {
        name: SourceText((project / name).read_bytes(), target_language == "Python").text
        for name in sorted(previous.files)
    }
    context = {
        "repository": batch["repository"],
        "batch": batch["batch"],
        "source_language": source_language,
        "target_language": target_language,
        "source_entries": entries,
        "previously_implemented_entries": reference_entries,
        "source_blocks": blocks,
        "external_dependencies": ranges["dependencies"]["external"],
        "new_cases": batch["new_cases"],
        "public_test_files": test_texts(project, test_paths, target_language, case_paths),
        "target_files": target_files,
        "target_dependencies": target_dependencies,
        "existing_paths": sorted(previous.files),
        "production_layout": {path: sorted(suffixes) for path, suffixes in SOURCE_LAYOUTS[target_language].items()},
    }
    return context, entries, target_files


def _request_files(
    messages: list[dict[str, str]],
    project: Path,
    target_language: str,
    entries: list[dict],
    target_files: dict[str, str],
    logs: Path,
    prefix: str,
    stage: str,
) -> dict:
    """Call the model with unified feedback retries and write validated business files."""
    attempt = 0

    def send(request_messages: list[dict[str, str]]) -> dict:
        nonlocal attempt
        attempt += 1
        # Store initial and retry request/response pairs under distinct filenames.
        if prefix == "translation":
            name = (
                "translation"
                if attempt == 1
                else ("translation_repair" if attempt == 2 else f"translation_repair_{attempt}")
            )
        else:
            name = prefix if attempt == 1 else (f"{prefix}_format" if attempt == 2 else f"{prefix}_format_{attempt}")
        request = json.dumps(request_messages, ensure_ascii=False, indent=2).encode("utf-8")
        (logs / f"{name}_request.json").write_bytes(request)
        try:
            response = _call_model(request_messages)
        except OSError as exc:
            exc.add_note(f"Translation request size {len(request)} bytes; see {name}_request.json")
            if isinstance(exc, HTTPError):
                try:
                    (logs / f"{name}_response.txt").write_bytes(exc.read())
                except OSError as log_error:
                    exc.add_note(f"Failed to save model error response: {log_error}")
            raise
        (logs / f"{name}_response.json").write_text(
            json.dumps(response, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        return response

    def validate(response: dict) -> tuple[dict[Path, bytes], list[dict]]:
        return validated_files(
            response,
            project,
            target_language,
            entries,
            target_files,
        )

    (files, implemented), _ = request_with_feedback(messages, validate, stage, max_retries=2, send=send)
    for path, raw in files.items():
        path.parent.mkdir(parents=True, exist_ok=True)
        mode = "wb" if path.relative_to(project).as_posix() in target_files else "xb"
        with path.open(mode) as stream:
            stream.write(raw)
    return {"generated_files": [path.relative_to(project).as_posix() for path in files], "implemented": implemented}


def translate_batch(
    batch: dict,
    project: Path,
    test_paths: list[Path],
    build_files: dict[str, str],
    logs: Path,
    previous: PublishedTranslation,
    target_dependencies: list[dict],
) -> dict:
    """Translate a single batch, restricting edits to files already provided in target_files."""
    context, entries, target_files = _batch_context(batch, project, test_paths, previous, target_dependencies)
    messages = build_translation_messages(context, build_files)
    return _request_files(
        messages,
        project,
        batch["target_language"],
        entries,
        target_files,
        logs,
        "translation",
        "translation",
    )


def translate_repair(
    batch: dict,
    project: Path,
    test_paths: list[Path],
    build_files: dict[str, str],
    logs: Path,
    previous: PublishedTranslation,
    target_dependencies: list[dict],
    diagnostics: list[str],
    round_number: int,
) -> dict:
    """Send compile or runtime contract diagnostics back to the model for targeted fixes."""
    context, entries, _ = _batch_context(batch, project, test_paths, previous, target_dependencies)
    # Current batch outputs are not yet published, so repair edits across all files in candidate.
    produced = {
        rel.as_posix(): SourceText((project / rel).read_bytes(), batch["target_language"] == "Python").text
        for rel in iter_business_files(project, batch["target_language"])
    }
    if not produced:
        raise ValueError("No business source files found before repair")
    context["existing_paths"] = sorted(produced)
    context["target_files"] = produced
    messages = build_repair_messages(context, build_files, diagnostics)
    return _request_files(
        messages,
        project,
        batch["target_language"],
        entries,
        produced,
        logs,
        f"translation_repair_{round_number:03d}",
        "repair",
    )
