"""Stage target candidate directories and atomically publish verified batches."""

import shutil
from dataclasses import dataclass, field
from pathlib import Path

from localization.codegraph import SymbolIdentity, symbol_identity

from .file_tools import iter_business_files


@dataclass
class PublishedTranslation:
    """Business files and implemented entries already published to the target project."""

    files: set[str] = field(default_factory=set)
    implemented: set[SymbolIdentity] = field(default_factory=set)

    def record(self, result: dict) -> None:
        """Record files and entries from a batch that passed cumulative public tests."""
        self.files.update(result["generated_files"])
        self.implemented.update(symbol_identity(key) for key in result["implemented"])


def prepare_candidate(
    assembled: Path,
    assembled_tests: list[str],
    candidate: Path,
    project: Path,
    business_files: set[str],
) -> list[Path]:
    """Copy assembled public tests/resources and overlay previously published business files."""
    if not assembled_tests:
        raise ValueError("Assembly produced no public test files for this batch")
    for filename in assembled_tests:
        path = Path(filename).resolve(strict=True)
        if not path.is_file() or not path.is_relative_to(assembled):
            raise ValueError(f"Invalid public test file path: {filename}")
    shutil.copytree(assembled, candidate)
    test_paths = sorted(path for path in candidate.rglob("*") if path.is_file())
    for filename in sorted(business_files):
        destination = candidate / filename
        if destination.exists():
            raise ValueError(f"Business file conflicts with public test or resource: {filename}")
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(project / filename, destination)
    return test_paths


def publish_project(candidate: Path, project: Path, previous: Path) -> None:
    """Swap verified candidate into the published project directory, rolling back on failure."""
    if project.exists():
        project.rename(previous)
    try:
        candidate.rename(project)
    except OSError as exc:
        if previous.exists():
            try:
                previous.rename(project)
            except OSError as restore_error:
                exc.add_note(
                    f"Failed to restore published directory; previous batch remains at {previous}: {restore_error}"
                )
        raise


def seed_initial_business_files(original_tests: Path, target: Path, language: str) -> set[str]:
    """Copy initial business scaffold files (e.g., Rust src/*.rs) into the target project."""
    seeded: set[str] = set()
    for rel in iter_business_files(original_tests, language):
        dst = target / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(original_tests / rel, dst)
        seeded.add(rel.as_posix())
    return seeded
