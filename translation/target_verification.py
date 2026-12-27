"""Execute offline Docker public tests and verify reported test-case outcomes."""

import re
import shlex
import subprocess
import xml.etree.ElementTree as ET
from collections import Counter
from collections.abc import Iterator
from pathlib import Path

from localization.codegraph import CodeGraph, request_scope
from localization.config import SDK_LANGUAGES, public_directories
from localization.public_test_analysis import indexed_test_key

from .build_config import rust_modules
from .diagnostics import extract_diagnostics, test_failure_diagnostics

TestIdentity = tuple[str, str]


def _java_classname(qualified_name: str, package: str | None) -> str:
    """Convert Java qualifiedName to Surefire binary class name ('.' for package, '$' for nested)."""
    parts = qualified_name.split("::")[:-1]
    if not parts:
        return ""
    if package and parts[0] == package:
        return f"{package}.{'$'.join(parts[1:])}" if len(parts) > 1 else package
    return "$".join(parts)


def _python_scope(file: Path, classname: str) -> str:
    """Strip module prefix from pytest XML classname to match file::Class scope."""
    file_posix = file.as_posix()
    if not classname:
        return file_posix
    mod_parts = file.with_suffix("").parts
    for index in range(len(mod_parts)):
        module = ".".join(mod_parts[index:])
        if classname == module:
            return file_posix
        if classname.startswith(module + "."):
            owner = classname[len(module) + 1 :]
            return f"{file_posix}::{owner}"
    return file_posix


@request_scope
def expected_tests(
    language: str,
    cases: list[dict],
    original_tests: Path,
    graph: CodeGraph,
) -> Counter[TestIdentity]:
    """Build expected test-case multiset aligned with each target runner's report format."""
    modules = rust_modules(cases) if language == "Rust" else {}
    if language in {"Python", "C++", "Java", "C#"}:
        for directory in public_directories(original_tests):
            graph.prepare(directory, SDK_LANGUAGES[language])
    expected: Counter[TestIdentity] = Counter()
    for case in cases:
        file, name, line = case["filePath"], case["name"], case["startLine"]
        if language == "Rust":
            key: TestIdentity = (modules[file], name)
        else:
            origin, indexed_key = indexed_test_key(graph, original_tests, case)
            if language == "C++":
                identity = indexed_key["testIdentity"]
                key = (identity["suite"], identity["name"])
            else:
                node = graph.content(origin, node=indexed_key)["node"]
                qualified = node.get("qualifiedName") or ""
                parts = qualified.split("::")[:-1]
                if language == "Python":
                    owner = ".".join(parts)
                    key = (f"{file}::{owner}" if owner else file, name)
                elif not parts:
                    raise ValueError(f"Upstream did not return qualifiedName for test class: {file}:{line}")
                elif language == "Java":
                    containers = graph.location(origin, indexed_key)["containers"]
                    package = next((c["name"] for c in containers if c["kind"] == "namespace"), None)
                    key = (_java_classname(qualified, package), name)
                else:
                    # C#: normalize nested CLR class separator '+' in TRX reports to '.'.
                    key = (".".join(parts), name)
            if key in expected:
                raise ValueError(f"Test report cannot distinguish duplicate cumulative test: {file}:{line} {key}")
        expected[key] += 1
    if not expected:
        raise ValueError("Expected cumulative test set is empty")
    return expected


def normalized_name(name: str) -> str:
    """Strip parameterization suffixes from reported test names."""
    return re.split(r"[\[(]", name, maxsplit=1)[0].strip()


def xml_results(language: str, reports: list[Path], project: Path) -> Iterator[tuple[TestIdentity, bool]]:
    """Yield every test instance outcome so skipped, failed, and extra cases remain visible."""
    for report in reports:
        root = ET.parse(report).getroot()
        if language == "C#":
            definitions = {
                node.attrib["id"]: node.find("{*}TestMethod").attrib for node in root.findall(".//{*}UnitTest")
            }
            for row in root.findall(".//{*}UnitTestResult"):
                method = definitions[row.attrib["testId"]]
                classname = method["className"].split(",", 1)[0].replace("+", ".")
                key = (classname, normalized_name(method["name"]))
                yield key, row.attrib["outcome"] == "Passed"
            continue

        for row in root.iter("testcase"):
            name = row.attrib["name"]
            if language == "Python":
                path = Path(row.attrib["file"])
                if path.is_absolute():
                    path = (
                        path.relative_to("/workspace")
                        if path.is_relative_to("/workspace")
                        else path.relative_to(project)
                    )
                scope = _python_scope(path, row.attrib.get("classname", ""))
                key = (scope, normalized_name(name))
            elif language == "Java":
                key = (row.attrib["classname"], normalized_name(name))
            else:
                suite = row.attrib["classname"].split("/")
                # Parameterized suites appear as Prefix/Suite, optionally with a trailing numeric type index.
                suite_name = suite[-2] if suite[-1].isdigit() and len(suite) > 1 else suite[-1]
                key = (suite_name, name.split("/", 1)[0])
            passed = (
                not any(row.find(status) is not None for status in ("failure", "error", "skipped"))
                and row.attrib.get("status") not in {"notrun", "disabled"}
                and row.attrib.get("result") not in {"skipped", "suppressed"}
            )
            yield key, passed


def _rust_results(list_file: Path, log: Path) -> list[tuple[TestIdentity, bool]]:
    """Verify Cargo test output against `cargo test --list --format=terse`."""
    if not list_file.is_file():
        raise RuntimeError(f"Cargo test list file is missing; see {log}")
    listed = re.findall(r"(?m)^(batch_\d+::\S+): test$", list_file.read_text(encoding="utf-8", errors="replace"))
    if not listed or len(set(listed)) != len(listed):
        raise RuntimeError(f"Cargo test list is empty or contains duplicate paths; see {log}")

    output = log.read_text(encoding="utf-8", errors="replace")
    summaries = re.findall(
        r"(?m)^test result: (?:ok|FAILED)\. (\d+) passed; (\d+) failed; (\d+) ignored;",
        output,
    )
    if len(summaries) != 1:
        raise RuntimeError(f"Cargo test result summary is missing or ambiguous; see {log}")
    passed_count, failed_count, ignored_count = (int(value) for value in summaries[0])
    if passed_count + failed_count + ignored_count != len(listed):
        raise RuntimeError(f"Cargo executed test count does not match listed tests; see {log}")

    results: list[tuple[TestIdentity, bool]] = []
    for full_path in listed:
        statuses = re.findall(
            rf"(?m)^test {re.escape(full_path)}(?: - [^\r\n]+)? \.\.\. (ok|FAILED|ignored)\s*$",
            output,
        )
        if len(statuses) != 1:
            raise RuntimeError(f"Cargo test report is missing or duplicates {full_path}; see {log}")
        key = (full_path.split("::", 1)[0], full_path.rsplit("::", 1)[-1])
        results.append((key, statuses[0] == "ok"))
    return results


def _docker_run_tests(
    language: str,
    case_files: list[str],
    project: Path,
    log: Path,
    *,
    base_image: str,
    extra_mounts: tuple[str, ...] = (),
    extra_args: tuple[str, ...] = (),
    label: str,
) -> subprocess.CalledProcessError | subprocess.TimeoutExpired | None:
    """Execute docker/run_tests.sh in an offline base image and log stdout/stderr."""
    script = Path(__file__).resolve().parents[1] / "docker" / "run_tests.sh"
    command = [
        "docker",
        "run",
        "--rm",
        "--pull",
        "never",
        "--network",
        "none",
        "--mount",
        f"type=bind,source={project},target=/target_project,readonly",
        *extra_mounts,
        "--mount",
        f"type=bind,source={script},target=/run_tests.sh,readonly",
        "--workdir",
        "/workspace",
        base_image,
        "bash",
        "/run_tests.sh",
        language,
        *extra_args,
        *case_files,
    ]
    with log.open("w", encoding="utf-8") as stream:
        stream.write(f"$ {shlex.join(command)}\n")
        stream.flush()
        try:
            subprocess.run(command, stdout=stream, stderr=subprocess.STDOUT, timeout=240, check=True)
        except (subprocess.CalledProcessError, subprocess.TimeoutExpired) as exc:
            return exc
        except OSError as exc:
            raise RuntimeError(f"{label} could not complete; see {log}") from exc
    return None


def probe_compilation(
    language: str,
    cases: list[dict],
    project: Path,
    logs: Path,
    *,
    base_image: str,
) -> list[str]:
    """Run compile/collect probe only; return extracted diagnostics or empty list on success."""
    log = logs / "probe.log"
    exc = _docker_run_tests(
        language,
        sorted({case["filePath"] for case in cases}),
        project,
        log,
        base_image=base_image,
        extra_args=("probe",),
        label="Compile probe",
    )
    if exc is None:
        return []
    diagnostics = extract_diagnostics(language, log, project=project)
    if isinstance(exc, subprocess.TimeoutExpired) and not diagnostics:
        return [f"Compile probe timed out ({exc.timeout}s); check for infinite recursion or macro expansion loops"]
    return diagnostics


def run_target_tests(
    language: str,
    cases: list[dict],
    original_tests: Path,
    project: Path,
    logs: Path,
    graph: CodeGraph,
    *,
    base_image: str,
) -> dict:
    """Run cumulative public tests offline and validate reported case identities."""
    expected = expected_tests(language, cases, original_tests, graph)
    log = logs / "tests.log"
    exc = _docker_run_tests(
        language,
        sorted({case["filePath"] for case in cases}),
        project,
        log,
        base_image=base_image,
        extra_mounts=("--mount", f"type=bind,source={logs},target=/test_logs"),
        label="Container public tests",
    )
    if isinstance(exc, subprocess.TimeoutExpired):
        diagnostics = test_failure_diagnostics(language, log, project=project)
        timeout_note = (
            f"Container public tests timed out ({exc.timeout}s); check for deadlocks, "
            "infinite loops, blocking waits, or non-daemon background threads"
        )
        failure = RuntimeError(f"Container public tests timed out ({exc.timeout}s); see {log}")
        failure.repair_diagnostics = [*diagnostics, timeout_note]
        raise failure from exc
    if exc is not None:
        failure = RuntimeError(f"Container public tests failed with exit code {exc.returncode}; see {log}")
        failure.repair_diagnostics = test_failure_diagnostics(language, log, project=project)
        raise failure from exc

    if language == "Rust":
        results = _rust_results(logs / ".public-list.txt", log)
    else:
        if language == "Python":
            reports = [logs / ".public-results.xml"]
        elif language == "Java":
            reports = sorted((logs / "target/surefire-reports").glob("TEST-*.xml"))
        elif language == "C#":
            reports = [logs / ".public-results/results.trx"]
        else:
            reports = [logs / "build/results.xml"]
        if not reports or any(not path.is_file() for path in reports):
            raise RuntimeError(f"Public test report is missing; see {log}")
        results = list(xml_results(language, reports, project))

    observed: Counter[TestIdentity] = Counter(key for key, _ in results)
    failed = {key for key, passed in results if not passed}
    if language == "Rust":
        missing = sorted((expected - observed).elements())
        extra = sorted((observed - expected).elements())
    else:
        # Parameterized tests in Python/C++/Java/C# emit multiple instances per key; compare identity sets.
        missing = sorted(set(expected) - set(observed))
        extra = sorted(set(observed) - set(expected))
    if not results or missing or extra or failed:
        failure = RuntimeError(
            f"Public test report failed: missing={missing}, extra={extra}, "
            f"failed_or_skipped={sorted(failed)}; see {log}"
        )
        diagnostics = test_failure_diagnostics(language, log, project=project)
        failure.repair_diagnostics = diagnostics
        raise failure
    return {"passed_cases": sorted(observed), "passed_instances": len(results)}
