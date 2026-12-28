"""Facade providing batch planning, test assembly, mapping, and source extraction."""

from collections.abc import Iterable, Iterator
from copy import deepcopy
from pathlib import Path

from .assembly import assemble_tests, iter_assembled_tests, materialize_original_tests
from .codegraph import CodeGraph, request_scope, symbol_identity, symbol_key
from .config import ablation_settings, language, load_harbor_task, pair_name, public_directories, repository
from .file_context import check_snapshot
from .mapping import map_tests
from .public_test_analysis import analyze_tests
from .public_test_plan import plan_tests
from .source_extract import analyze_source, extract_source


class Localization:
    """Bind a translation pair and CodeGraph client for planning, assembly, mapping, and slicing."""

    def __init__(
        self,
        config: dict,
        *,
        source_directory: str = "environment/source_project",
        target_directory: str = "environment/target_project",
        validate_harbor: bool = True,
    ) -> None:
        self.config = deepcopy(config)
        data = self.config["dataset"]
        # Relative dataset paths resolve against the current working directory.
        self.root = Path(data["path"]).expanduser().resolve()
        self._source_directory = source_directory
        self._target_directory = target_directory
        self._validate_harbor = validate_harbor
        self.source, self.target = language(data["source_lang"]), language(data["target_lang"])
        self.pair = pair_name(self.source + "_to_" + self.target)
        self.graph = CodeGraph(self.config["codegraph"])
        self._ablation = ablation_settings(self.config)
        self._embedding_model = None
        self._current_project = None

    def _project(self, name: str, *, fresh: bool = False) -> dict:
        if fresh or self._current_project is None or self._current_project["name"] != name:
            if self._validate_harbor:
                task = load_harbor_task(self.root, self.pair, name)
                repo, source, target = task.root, task.source_dir, task.target_dir
            else:
                repo = repository(self.root, self.pair, name)
                source = (repo / self._source_directory).resolve(strict=True)
                target = (repo / self._target_directory).resolve(strict=True)
                if any(not path.is_dir() or not path.is_relative_to(repo) for path in (source, target)):
                    raise ValueError("Project directory does not exist or escapes repository root")
            self._current_project = {
                "name": name,
                "repo": repo,
                "source_root": source,
                "target_root": target,
                "analysis": None,
                "source_analysis": None,
            }
        return self._current_project

    def _test_analysis(self, project: dict) -> dict:
        """Reuse public-test analysis for the active repository and verify its snapshot each call."""
        if project["analysis"] is None:
            project["analysis"] = analyze_tests(public_directories(project["target_root"]), self.target, self.graph)
        check_snapshot(project["analysis"]["snapshot"])
        return project["analysis"]

    def _source_analysis(self, project: dict) -> dict:
        if project["source_analysis"] is None:
            project["source_analysis"] = analyze_source(project["source_root"], self.source, self.graph)
        check_snapshot(project["source_analysis"]["snapshot"])
        return project["source_analysis"]

    @request_scope
    def map_tests(
        self,
        repository_name: str,
        batches: dict[int | str, list[dict]],
    ) -> dict[int, list[dict]]:
        """Return deduplicated, LLM-verified source symbol keys per batch."""
        return map_tests(
            self,
            self._project(repository_name),
            batches,
            use_source_test_bridge=not self._ablation["disable_source_test_bridge"],
        )

    @request_scope
    def plan_tests(
        self,
        translation_pair: str,
        repository_name: str,
    ) -> dict[int, list[dict]]:
        """Plan incremental batches mapping batch numbers to newly added test cases."""
        if pair_name(translation_pair) != self.pair:
            raise ValueError("Requested translation pair does not match this Localization instance")
        return plan_tests(self._test_analysis(self._project(repository_name, fresh=True)), self.graph)

    @request_scope
    def single_batch_tests(
        self,
        translation_pair: str,
        repository_name: str,
    ) -> dict[int, list[dict]]:
        """Return all public test cases as one batch for batching ablation."""
        if pair_name(translation_pair) != self.pair:
            raise ValueError("Requested translation pair does not match this Localization instance")
        analysis = self._test_analysis(self._project(repository_name, fresh=True))
        check_snapshot(analysis["snapshot"])
        return {1: [dict(row["case"]) for row in analysis["cases"]]}

    @request_scope
    def iter_original_tests(
        self,
        batches: dict[int | str, list[dict]],
        test_directories: str | Path | Iterable[str | Path],
        *,
        output_dir: Path,
    ) -> Iterator[tuple[int, list[str]]]:
        """Yield original public-test files untouched for single-batch ablation."""
        analysis = self._assembly_analysis(test_directories)
        return materialize_original_tests(batches, analysis, output_dir=output_dir)

    @request_scope
    def assemble_tests(
        self,
        batches: dict[int | str, list[dict]],
        test_directories: str | Path | Iterable[str | Path],
        *,
        output_dir: str | Path | None = None,
    ) -> dict[int, list[str]]:
        """Return cumulative public-test file paths assembled for each batch."""
        analysis = self._assembly_analysis(test_directories)
        return assemble_tests(batches, analysis, self.graph, output_dir=output_dir)

    @request_scope
    def iter_assembled_tests(
        self,
        batches: dict[int | str, list[dict]],
        test_directories: str | Path | Iterable[str | Path],
        *,
        output_dir: Path,
    ) -> Iterator[tuple[int, list[str]]]:
        """Yield one cumulative public-test round at a time for repository translation."""
        analysis = self._assembly_analysis(test_directories)
        return iter_assembled_tests(batches, analysis, self.graph, output_dir=output_dir)

    def _assembly_analysis(self, test_directories: str | Path | Iterable[str | Path]) -> dict:
        directories = [test_directories] if isinstance(test_directories, (str, Path)) else list(test_directories)
        directories = sorted({Path(p).resolve(strict=True) for p in directories})
        project = self._current_project
        if project is not None and directories == sorted(public_directories(project["target_root"])):
            return self._test_analysis(project)
        return analyze_tests(directories, self.target, self.graph)

    @request_scope
    def extract_source(self, repository_name: str, functions: list[dict]) -> dict:
        """Extract entry source spans plus internal and external dependencies."""
        if not isinstance(functions, list) or not functions:
            raise ValueError("functions must be a non-empty list")
        normalized = {}
        for function in functions:
            key = symbol_key(function)
            normalized[symbol_identity(key)] = key
        return extract_source(self, self._project(repository_name), list(normalized.values()))
