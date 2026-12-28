"""Integration tests for batch orchestration, incremental edits, failures, and target deps."""

import json
from pathlib import Path
from unittest.mock import Mock, call

import pytest

from localization import Localization
from translation import main, translate_batch
from translation import target_verification as validation
from translation.diagnostics import extract_diagnostics
from translation.diagnostics import test_failure_diagnostics as failure_diagnostics
from translation.target_dependencies import find_target_dependencies


def _make_harbor_demo(
    repo: Path,
    pair: str = "Java_to_Python",
    source_lang: str = "Java",
    target_lang: str = "Python",
    base_image: str = "repo-trans-base-python:latest",
    *,
    build_file: tuple[str, str] | None = ("pytest.ini", "[pytest]\npythonpath = . src\n"),
    extra_files: dict[str, str] | None = None,
) -> tuple[Path, Path]:
    """Create a minimal valid Harbor task directory and return (source_dir, target_dir)."""
    repo.mkdir(parents=True, exist_ok=True)
    (repo / "task.toml").write_text(
        'version = "1.0"\n\n[metadata]\n'
        f'project = "{repo.name}"\ntask_name = "{repo.name}"\n'
        f'translation_pair = "{pair}"\n'
        f'source_language = "{source_lang}"\n'
        f'target_language = "{target_lang}"\n'
        f'base_image = "{base_image}"\n'
        "has_public_tests = true\n",
        encoding="utf-8",
    )
    src = repo / "environment/source_project"
    tgt = repo / "environment/target_project"
    src.mkdir(parents=True, exist_ok=True)
    tgt.mkdir(parents=True, exist_ok=True)
    if build_file is not None:
        (tgt / build_file[0]).write_text(build_file[1], encoding="utf-8")
    for rel, content in (extra_files or {}).items():
        path = tgt / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
    return src, tgt


_FAKE_HARBOR_RESULT = {
    "reward": 1.0,
    "passed": True,
    "base_image": "repo-trans-base-python:latest",
    "verifier_dir": "",
    "metrics": {},
}


@pytest.mark.parametrize(
    "failure,reuse",
    [
        (None, False),
        ("mapping", False),
        ("assembly", False),
        ("tests", False),
        ("write_scope", False),
        (None, True),
        ("reuse_tests", True),
        ("empty_first", False),
        ("empty_all", False),
    ],
)
def test_publish_batches_only_after_cumulative_tests(tmp_path, monkeypatch, failure, reuse):
    repo = tmp_path / "dataset/Java_to_Python/demo"
    source, target_root = _make_harbor_demo(repo, extra_files={"requirements.txt": "pytest==9.2.0\n"})
    (source / "Calc.java").write_text("int add() {return 7;}\nint multiply() {return 14;}\n")
    original = target_root / "public_tests"
    original.mkdir(parents=True)
    cases, keys = {}, {}
    for number, name in enumerate(("add", "multiply", "multiply_again"), 1):
        cases[number] = [{"filePath": "public_tests/test_calc.py", "name": f"test_{name}", "startLine": number}]
        keys[number] = {
            "filePath": "Calc.java",
            "name": "multiply" if number == 3 else name,
            "startLine": min(number, 2),
        }
    test_source = ["def test_add(): pass", "def test_multiply(): pass", "def test_multiply_again(): pass"]
    (original / "test_calc.py").write_text("\n".join(test_source) + "\n")
    for directory in (source, original):
        (directory / ".codegraph").mkdir()
        (directory / ".codegraph/previous").write_text("dataset index")
    out = tmp_path / "results/test-model"
    work_repo = out / "workspace/Java_to_Python/demo"
    source_copy = work_repo / "source_project"
    test_copy = work_repo / "input/target_project"
    settings = {
        "dataset": {
            "path": str(tmp_path / "dataset"),
            "source_lang": "Java",
            "target_lang": "Python",
            "repository": "demo",
        },
        "output_dir": str(tmp_path / "results"),
        "codegraph": {"base_url": "http://127.0.0.1:3000", "timeout_seconds": 20},
    }
    api = Mock(source="Java", target="Python")
    api.plan_tests.return_value = cases

    assembled = []

    def assemble(plan, directories, *, output_dir):
        assert directories == [test_copy / "public_tests"]
        for number in plan:
            if failure not in {"empty_first", "empty_all"}:
                assert len(tested) == number - 1
            assembled.append(number)
            if number == 2 and failure == "assembly":
                raise ValueError("assembly failed")
            target = output_dir / f"round_{number:03d}/target_project/public_tests"
            target.mkdir(parents=True)
            path = target / "test_calc.py"
            path.write_text("\n".join(test_source[:number]) + "\n")
            (target / "resource.dat").write_bytes(bytes([number]))
            yield number, [str(path)]

    def mapped(repo_name, batches):
        number, _ = next(iter(batches.items()))
        # Deferred cases must be remapped together with subsequent batches.
        expected = cases[number]
        if failure == "empty_first" and number == 2:
            expected = [*cases[1], *cases[2]]
        elif failure == "empty_all" and number > 1:
            expected = [case for earlier in range(1, number + 1) for case in cases[earlier]]
        assert batches == {number: expected}
        if number == 2 and failure == "mapping":
            raise RuntimeError("mapping failed")
        if (reuse and number == 3) or (number == 1 and failure == "empty_first") or failure == "empty_all":
            return {number: []}
        return {number: [keys[number]]}

    def ranges(repo_name, functions):
        unit = {**functions[0], "startLine": 1, "endLine": 2}
        return {"entry_units": [unit], "dependencies": {"project": [], "external": []}}

    api.iter_assembled_tests.side_effect = assemble
    api.map_tests.side_effect = mapped
    api.extract_source.side_effect = ranges

    def create_locator(config, *, source_directory="source_project", target_directory, validate_harbor=True):
        project = Localization(
            config,
            source_directory=source_directory,
            target_directory=target_directory,
            validate_harbor=validate_harbor,
        )._project("demo")
        assert project["source_root"] == source_copy
        assert project["target_root"] == test_copy
        return api

    monkeypatch.setattr(main, "Localization", create_locator)
    monkeypatch.setattr(main, "run_harbor_verifier", lambda *a, **k: dict(_FAKE_HARBOR_RESULT))
    monkeypatch.setattr(main, "load_model_settings", lambda: {"model": "provider/test-model"})
    dependency = {"filePath": "calc.py", "name": "add", "startLine": 1}
    deps = Mock(
        side_effect=lambda graph, language, original, candidate, new, test_paths, business: [
            {"case": new[0], "dependencies": [dependency]}
        ]
    )
    monkeypatch.setattr(main, "find_target_dependencies", deps)
    requirements = "pytest==9.2.0\n"
    tested = []

    def test_batch(language, cumulative, original, candidate, logs, graph, *, base_image):
        assert original == test_copy
        number = len(cumulative)
        tested.append(cumulative[:])
        assert candidate.joinpath("public_tests/resource.dat").read_bytes() == bytes([number])
        assert candidate.joinpath("requirements.txt").read_text() == requirements
        if (number == 2 and failure == "tests") or (number == 3 and failure == "reuse_tests"):
            raise RuntimeError("missing test")
        return {"passed_cases": [case["name"] for case in cumulative], "passed_instances": number}

    monkeypatch.setattr(main, "run_target_tests", test_batch)
    add = "def add(): return 7\n"
    multiply = add + "def multiply(): return 14\n"

    def reply(messages):
        system, user, *_ = messages
        context = json.loads(user["content"])
        number = context["batch"]
        assert "features unrelated to the supplied public tests" in system["content"]
        assert f"File: requirements.txt\n{requirements}" in system["content"]
        assert context["public_test_files"]["public_tests/test_calc.py"].splitlines() == test_source[:number]
        if number == 1 or (failure == "empty_first" and number == 2):
            assert not context["target_files"] and not context["target_dependencies"]
            assert "INCREMENTAL UPDATE" not in system["content"]
            assert "Public tests and build files remain read-only." not in system["content"]
        else:
            assert context["target_files"] == {"calc.py": add if number == 2 else multiply}
            assert context["target_dependencies"][0]["dependencies"] == [dependency]
            assert "INCREMENTAL UPDATE" in system["content"]
            assert "all previously passed business files" in system["content"]
        if number == 3:
            assert context["source_entries"] == []
            assert context["previously_implemented_entries"] == [keys[2]]
        if failure == "empty_first" and number == 2:
            assert context["new_cases"] == [*cases[1], *cases[2]]
        if number == 1 or not context["target_files"]:
            create_files = {"calc.py": add if number == 1 else multiply}
            edits = []
        else:
            create_files = {}
            edits = [{"path": "calc.py", "search": add.strip(), "replace": multiply.strip()}] if number == 2 else []
        if number == 2 and failure == "write_scope":
            create_files["public_tests/test_calc.py"] = "def test_fake(): pass\n"
        assert "source_to_target" not in context
        if number == 1 and not failure and not reuse and len(messages) == 2:
            create_files["calc.py"] = "```python\n" + add + "```"
        payload = {"create_files": create_files, "edits": edits, "implemented": [keys[number]] if number < 3 else []}
        return {"content": "```json\n" + json.dumps(payload) + "\n```", "finish_reason": "stop"}

    model = Mock(side_effect=reply)
    monkeypatch.setattr(translate_batch, "_call_model", model)
    if failure and failure != "empty_first":
        with pytest.raises((RuntimeError, ValueError)):
            main.run_repository(settings)
    else:
        main.run_repository(settings)

    api.plan_tests.assert_called_once_with("Java_to_Python", "demo")
    assert (source_copy / "Calc.java").read_bytes() == (source / "Calc.java").read_bytes()
    public_copy = test_copy / "public_tests"
    assert (public_copy / "test_calc.py").read_bytes() == (original / "test_calc.py").read_bytes()
    for copied, dataset_input in ((source_copy, source), (public_copy, original)):
        assert not (copied / ".codegraph").exists()
        assert (dataset_input / ".codegraph/previous").read_text() == "dataset index"
    project = work_repo / "target_project"
    logs = out / "logs/Java_to_Python/demo"
    summary = json.loads((logs / "summary.json").read_text())
    if failure == "empty_first":
        assert summary["status"] == "passed" and summary["last_passed_batch"] == 3
        assert summary["batches"] == {"1": "deferred", "2": "passed", "3": "passed"}
        assert assembled == [1, 2, 3] and len(tested) == 2 and len(tested[0]) == 2
        assert (project / "calc.py").read_text() == multiply
        return
    if failure == "empty_all":
        assert summary["last_passed_batch"] is None and summary["failed_batch"] == 3
        assert summary["batches"] == {"1": "deferred", "2": "deferred", "3": "failed"}
        model.assert_not_called()
        api.extract_source.assert_not_called()
        assert assembled == [1, 2, 3] and not tested and not project.exists()
        return
    if reuse:
        batch = json.loads((logs / "batch_003/summary.json").read_text())
        assert batch["mode"] == "reuse_previous" and batch["mapping"] == "no_confirmed_functions"
        assert batch["status"] == ("failed" if failure else "passed")
        assert batch["generated_files"] == [] and len(tested[-1]) == 3
        assert model.call_count == api.extract_source.call_count == 2
        assert not (logs / "batch_003/translation_request.json").exists()
    last_passed = 2 if failure == "reuse_tests" else 1 if failure else 3
    assert summary["last_passed_batch"] == last_passed
    assert (project / "calc.py").read_text() == (add if last_passed == 1 else multiply)
    assert (project / "public_tests/test_calc.py").read_text().splitlines() == test_source[:last_passed]
    if failure == "reuse_tests":
        assert summary["failed_batch"] == 3
        assert "missing test" in batch["error"]
    elif failure:
        assert summary["failed_batch"] == 2 and summary["batches"]["3"] == "not_run"
        assert assembled == [1, 2]
        assert model.call_count == (1 if failure in {"mapping", "assembly"} else 4 if failure == "write_scope" else 2)
        if failure in {"tests", "write_scope"}:
            candidate = logs / "batch_002/target_project"
            assert (candidate / "calc.py").read_text() == (multiply if failure == "tests" else add)
    else:
        assert len(tested[-1]) == 3 and model.call_count == (2 if reuse else 4)
        if not reuse:
            first = logs / "batch_001"
            assert "```python" in json.loads((first / "translation_response.json").read_text())["content"]
            correction = json.loads((first / "translation_repair_request.json").read_text())
            assert "calc.py" in correction[-1]["content"]
            assert (first / "translation_repair_response.json").is_file()
        batch = json.loads((logs / "batch_003/summary.json").read_text())
        assert batch["generated_files"] == []
        with pytest.raises(FileExistsError):
            main.run_repository(settings)
        assert json.loads((logs / "summary.json").read_text()) == summary


def test_target_dependencies_from_assembled_positions(tmp_path):
    project = tmp_path / "candidate"
    test = project / "public_tests/test_calc.py"
    key = {"filePath": "public_tests/test_calc.py", "name": "test_multiply", "startLine": 4}
    original = {**key, "startLine": 10}
    helper = {**key, "name": "helper", "startLine": 2}
    existing = {"filePath": "calc.py", "name": "add", "startLine": 1}
    graph = Mock()
    graph.function_keys.return_value = [key, helper, existing]
    graph.callees.side_effect = lambda _, node: {"functions": [helper] if node == key else [existing, key]}
    rows = find_target_dependencies(graph, "Python", tmp_path / "original", project, [original], [test], {"calc.py"})
    assert rows == [{"case": original, "dependencies": [existing]}]
    assert graph.callees.call_args_list == [call(project, key), call(project, helper)]


def test_report_rejects_missing_cumulative_case(tmp_path, monkeypatch):
    public_dir = tmp_path / "public_tests"
    public_dir.mkdir()
    (public_dir / "test_calc.py").write_text("def test_add(): pass\ndef test_multiply(): pass\n", encoding="utf-8")
    from localization.codegraph import CodeGraph
    from localization.public_test_analysis import analyze_tests

    graph = CodeGraph({"base_url": "http://127.0.0.1:3000", "timeout_seconds": 30})
    cases = [row["case"] for row in analyze_tests([public_dir], "Python", graph)["cases"]]

    def incomplete_report(*args, **kwargs):
        (tmp_path / ".public-results.xml").write_text(
            '<testsuite><testcase classname="public_tests.test_calc" '
            'file="public_tests/test_calc.py" name="test_multiply"/></testsuite>',
            encoding="utf-8",
        )

    monkeypatch.setattr(validation.subprocess, "run", incomplete_report)
    with pytest.raises(RuntimeError, match=r"missing=.*test_add"):
        validation.run_target_tests(
            "Python", cases, tmp_path, tmp_path, tmp_path, graph, base_image="repo-trans-base-python:latest"
        )


def test_expected_tests_and_reports_cover_all_five_languages(tmp_path, monkeypatch):
    from collections import Counter

    from localization.codegraph import CodeGraph
    from localization.public_test_analysis import analyze_tests

    graph = CodeGraph({"base_url": "http://127.0.0.1:3000", "timeout_seconds": 30})

    # 1. Java: multi-segment package top-level class + @Nested class + Surefire XML
    java_dir = tmp_path / "java/target_project/src/test/java/com/example/public_tests"
    java_dir.mkdir(parents=True)
    (java_dir / "OuterTest.java").write_text(
        "package com.example.public_tests;\n"
        "import org.junit.jupiter.api.Nested;\n"
        "import org.junit.jupiter.api.Test;\n"
        "class OuterTest {\n"
        "  @Test void top() {}\n"
        "  @Nested class Inner { @Test void checks() {} }\n"
        "}\n",
        encoding="utf-8",
    )
    java_cases = [row["case"] for row in analyze_tests([java_dir], "Java", graph)["cases"]]
    assert validation.expected_tests("Java", java_cases, tmp_path / "java/target_project", graph) == Counter(
        {
            ("com.example.public_tests.OuterTest", "top"): 1,
            ("com.example.public_tests.OuterTest$Inner", "checks"): 1,
        }
    )

    # 2. C#: nested class + helper noise + TRX '+' normalization
    cs_dir = tmp_path / "cs/public_tests"
    cs_dir.mkdir(parents=True)
    (cs_dir / "SampleTest.cs").write_text(
        "using Xunit;\nnamespace Demo {\n"
        "  public class SampleTest { [Fact] public void First() {}\n"
        "    public class Inner { [Fact] public void Nested() {} }\n"
        "  }\n  class Dummy {}\n}\n",
        encoding="utf-8",
    )
    cs_cases = [row["case"] for row in analyze_tests([cs_dir], "C#", graph)["cases"]]
    cs_expected = validation.expected_tests("C#", cs_cases, tmp_path / "cs", graph)
    assert cs_expected == Counter(
        {
            ("Demo.SampleTest", "First"): 1,
            ("Demo.SampleTest.Inner", "Nested"): 1,
        }
    )
    trx = tmp_path / "results.trx"
    trx.write_text(
        '<TestRun xmlns="http://microsoft.com/schemas/VisualStudio/TeamTest/2010">'
        "<TestDefinitions>"
        '<UnitTest id="1"><TestMethod className="Demo.SampleTest, TargetTests" name="First"/></UnitTest>'
        '<UnitTest id="2"><TestMethod className="Demo.SampleTest+Inner" name="Nested"/></UnitTest>'
        "</TestDefinitions><Results>"
        '<UnitTestResult testId="1" outcome="Passed"/>'
        '<UnitTestResult testId="2" outcome="Passed"/>'
        "</Results></TestRun>",
        encoding="utf-8",
    )
    assert Counter(k for k, ok in validation.xml_results("C#", [trx], tmp_path) if ok) == cs_expected

    # 3. Python: multiple classes sharing method names + nested class + parameterization
    py_dir = tmp_path / "py/public_tests"
    py_dir.mkdir(parents=True)
    (py_dir / "test_dup.py").write_text(
        "def test_top(): assert True\n"
        "class TestA:\n"
        "  def test_same(self): assert True\n"
        "  class TestInner:\n"
        "    def test_inner(self): assert True\n"
        "class TestB:\n"
        "  def test_same(self): assert True\n",
        encoding="utf-8",
    )
    py_cases = [row["case"] for row in analyze_tests([py_dir], "Python", graph)["cases"]]
    py_expected = validation.expected_tests("Python", py_cases, tmp_path / "py", graph)
    assert py_expected == Counter(
        {
            ("public_tests/test_dup.py", "test_top"): 1,
            ("public_tests/test_dup.py::TestA", "test_same"): 1,
            ("public_tests/test_dup.py::TestA.TestInner", "test_inner"): 1,
            ("public_tests/test_dup.py::TestB", "test_same"): 1,
        }
    )
    py_xml = tmp_path / "py.xml"
    py_xml.write_text(
        "<testsuite>"
        '<testcase classname="public_tests.test_dup" file="public_tests/test_dup.py" name="test_top[1]"/>'
        '<testcase classname="public_tests.test_dup" file="public_tests/test_dup.py" name="test_top[2]"/>'
        '<testcase classname="public_tests.test_dup.TestA" file="public_tests/test_dup.py" name="test_same"/>'
        '<testcase classname="public_tests.test_dup.TestA.TestInner" file="public_tests/test_dup.py" name="test_inner"/>'
        '<testcase classname="public_tests.test_dup.TestB" file="public_tests/test_dup.py" name="test_same"/>'
        "</testsuite>",
        encoding="utf-8",
    )
    assert {k for k, ok in validation.xml_results("Python", [py_xml], tmp_path) if ok} == set(py_expected)

    # 4. Rust: should_panic and same-named submodule tests verified via --list + log
    rs_cases = [
        {"filePath": "tests/public_tests/a.rs", "name": "works", "startLine": 1},
        {"filePath": "tests/public_tests/a.rs", "name": "works", "startLine": 4},
        {"filePath": "tests/public_tests/b.rs", "name": "panics", "startLine": 1},
    ]
    rs_logs = tmp_path / "rs_logs"
    rs_logs.mkdir()

    def fake_rust_run(*args, **kwargs):
        (rs_logs / ".public-list.txt").write_text(
            "batch_0::sub_a::works: test\nbatch_0::sub_b::works: test\nbatch_1::panics: test\n",
            encoding="utf-8",
        )
        stdout = kwargs["stdout"]
        stdout.write(
            "running 3 tests\n"
            "test batch_0::sub_a::works ... ok\n"
            "test batch_0::sub_b::works ... ok\n"
            "test batch_1::panics - should panic ... ok\n"
            "test result: ok. 3 passed; 0 failed; 0 ignored; 0 measured; 0 filtered out\n"
        )

    monkeypatch.setattr(validation.subprocess, "run", fake_rust_run)
    rs_summary = validation.run_target_tests(
        "Rust", rs_cases, tmp_path, tmp_path, rs_logs, graph, base_image="repo-trans-base-rust:latest"
    )
    assert rs_summary["passed_instances"] == 3


def test_translate_batch_repairs_invalid_layout_path_once(tmp_path, monkeypatch):
    from translation.system_prompt import LANGUAGE_GUIDANCE

    assert "src" in LANGUAGE_GUIDANCE["C++"] and "include" in LANGUAGE_GUIDANCE["C++"]
    assert "src/main/java" in LANGUAGE_GUIDANCE["Java"]
    assert "src/lib.rs" in LANGUAGE_GUIDANCE["Rust"]

    source_root = tmp_path / "source_project"
    source_root.mkdir()
    (source_root / "alias_tips.py").write_text("def suggest_alias(cmd):\n    return None\n", encoding="utf-8")
    project = tmp_path / "target_project"
    project.mkdir()
    test_file = project / "public_tests/test_alias.cpp"
    test_file.parent.mkdir(parents=True)
    test_file.write_text('#include "alias_tips.h"\n', encoding="utf-8")
    logs = tmp_path / "logs"
    logs.mkdir()

    entry = {"filePath": "alias_tips.py", "name": "suggest_alias", "startLine": 1}
    batch = {
        "repository": "alias_tips",
        "batch": 1,
        "source_root": source_root,
        "source_language": "Python",
        "target_language": "C++",
        "new_cases": [{"filePath": "public_tests/test_alias.cpp", "name": "TestCase", "startLine": 1}],
        "source_functions": [entry],
        "source_ranges": {"entry_units": [{**entry, "endLine": 2}], "dependencies": {"project": [], "external": []}},
    }

    calls = []

    def fake_call(messages):
        calls.append(messages)
        if len(calls) == 1:
            payload = {
                "create_files": {"alias_tips.h": "#pragma once\n"},
                "edits": [],
                "implemented": [entry],
            }
        else:
            assert "alias_tips.h" in messages[-1]["content"]
            payload = {
                "create_files": {"src/alias_tips.h": "#pragma once\n"},
                "edits": [],
                "implemented": [entry],
            }
        return {"content": json.dumps(payload), "finish_reason": "stop"}

    monkeypatch.setattr(translate_batch, "_call_model", fake_call)
    result = translate_batch.translate_batch(
        batch,
        project,
        [test_file],
        {"CMakeLists.txt": ""},
        logs,
        translate_batch.PublishedTranslation(),
        [],
    )
    assert len(calls) == 2
    assert result["generated_files"] == ["src/alias_tips.h"]
    assert (project / "src/alias_tips.h").is_file()


def test_validated_files_allows_java_package_named_public_tests_under_src_main_java(tmp_path):
    project = tmp_path / "target_project"
    project.mkdir()
    entry = {"filePath": "adblockparser/parser.py", "name": "AdblockRule", "startLine": 1}
    response = {
        "content": json.dumps(
            {
                "create_files": {
                    "src/main/java/com/example/public_tests/AdblockRule.java": "package com.example.public_tests;\npublic class AdblockRule {}\n",
                },
                "edits": [],
                "implemented": [entry],
            }
        ),
        "finish_reason": "stop",
    }
    produced, _ = translate_batch.validated_files(
        response,
        project,
        "Java",
        [entry],
        {},
    )
    assert (project / "src/main/java/com/example/public_tests/AdblockRule.java") in produced


def test_run_target_tests_accepts_parameterized_instances_and_rejects_partial_failure(tmp_path, monkeypatch):
    from localization.codegraph import CodeGraph
    from localization.public_test_analysis import analyze_tests

    graph = CodeGraph({"base_url": "http://127.0.0.1:3000", "timeout_seconds": 30})

    # 1. Java @ParameterizedTest passes when all instances pass and fails if any fails.
    java_root = tmp_path / "java_repo"
    java_test = java_root / "public_tests/MathPublicTest.java"
    java_test.parent.mkdir(parents=True)
    java_test.write_text(
        "package com.example.public_tests;\n"
        "import org.junit.jupiter.params.ParameterizedTest;\n"
        "import org.junit.jupiter.params.provider.CsvSource;\n"
        "public class MathPublicTest {\n"
        '    @ParameterizedTest @CsvSource({"1,2", "3,4"})\n'
        "    void checkEven(int a, int b) {}\n"
        "}\n",
        encoding="utf-8",
    )
    java_cases = [row["case"] for row in analyze_tests([java_test.parent], "Java", graph)["cases"]]
    java_logs = tmp_path / "java_logs"
    (java_logs / "target/surefire-reports").mkdir(parents=True)

    def fake_java_pass(*args, **kwargs):
        (java_logs / "target/surefire-reports/TEST-com.example.public_tests.MathPublicTest.xml").write_text(
            "<testsuite>"
            '<testcase classname="com.example.public_tests.MathPublicTest" name="checkEven(int, int)[1]"/>'
            '<testcase classname="com.example.public_tests.MathPublicTest" name="checkEven(int, int)[2]"/>'
            "</testsuite>",
            encoding="utf-8",
        )

    monkeypatch.setattr(validation.subprocess, "run", fake_java_pass)
    java_summary = validation.run_target_tests(
        "Java", java_cases, java_root, java_root, java_logs, graph, base_image="repo-trans-base-java:latest"
    )
    assert java_summary == {
        "passed_cases": [("com.example.public_tests.MathPublicTest", "checkEven")],
        "passed_instances": 2,
    }

    def fake_java_partial_fail(*args, **kwargs):
        (java_logs / "target/surefire-reports/TEST-com.example.public_tests.MathPublicTest.xml").write_text(
            "<testsuite>"
            '<testcase classname="com.example.public_tests.MathPublicTest" name="checkEven(int, int)[1]"/>'
            '<testcase classname="com.example.public_tests.MathPublicTest" name="checkEven(int, int)[2]"><failure/></testcase>'
            "</testsuite>",
            encoding="utf-8",
        )

    monkeypatch.setattr(validation.subprocess, "run", fake_java_partial_fail)
    with pytest.raises(RuntimeError, match=r"failed_or_skipped=.*checkEven"):
        validation.run_target_tests(
            "Java", java_cases, java_root, java_root, java_logs, graph, base_image="repo-trans-base-java:latest"
        )

    # 2. C++ TEST_P expanding to /0 and /1 instances should pass.
    cpp_root = tmp_path / "cpp_repo"
    cpp_test = cpp_root / "public_tests/test_param.cpp"
    cpp_test.parent.mkdir(parents=True)
    cpp_test.write_text(
        "#include <gtest/gtest.h>\n"
        "class ParamSuite : public ::testing::TestWithParam<int> {};\n"
        "TEST_P(ParamSuite, Checks) {}\n"
        "INSTANTIATE_TEST_SUITE_P(Inst, ParamSuite, ::testing::Values(1, 2));\n",
        encoding="utf-8",
    )
    cpp_cases = [row["case"] for row in analyze_tests([cpp_test.parent], "C++", graph)["cases"]]
    cpp_logs = tmp_path / "cpp_logs"
    (cpp_logs / "build").mkdir(parents=True)

    def fake_cpp_pass(*args, **kwargs):
        (cpp_logs / "build/results.xml").write_text(
            '<testsuites><testsuite name="Inst/ParamSuite">'
            '<testcase classname="Inst/ParamSuite" name="Checks/0"/>'
            '<testcase classname="Inst/ParamSuite" name="Checks/1"/>'
            "</testsuite></testsuites>",
            encoding="utf-8",
        )

    monkeypatch.setattr(validation.subprocess, "run", fake_cpp_pass)
    cpp_summary = validation.run_target_tests(
        "C++", cpp_cases, cpp_root, cpp_root, cpp_logs, graph, base_image="repo-trans-base-cpp:latest"
    )
    assert cpp_summary == {"passed_cases": [("ParamSuite", "Checks")], "passed_instances": 2}


def test_middle_empty_batch_defers_when_reuse_previous_fails(tmp_path, monkeypatch):
    dataset = tmp_path / "dataset"
    source, target_root = _make_harbor_demo(dataset / "Java_to_Python/demo")
    original = target_root / "public_tests"
    original.mkdir(parents=True)
    (source / "Calc.java").write_text("class Calc { int add(int a, int b) { return a + b; } }\n", encoding="utf-8")
    test_lines = [
        "def test_add(): pass",
        "def test_noop_import_future(): pass",
        "def test_mul(): pass",
    ]
    (original / "test_calc.py").write_text("\n".join(test_lines) + "\n", encoding="utf-8")

    cases = [
        {"filePath": "public_tests/test_calc.py", "name": name, "startLine": line}
        for line, name in ((1, "test_add"), (2, "test_noop_import_future"), (3, "test_mul"))
    ]
    keys = {
        1: {"filePath": "Calc.java", "name": "add", "startLine": 1},
        3: {"filePath": "Calc.java", "name": "mul", "startLine": 1},
    }
    api = Mock()
    api.source, api.target = "Java", "Python"
    api.graph = Mock()
    api.plan_tests.return_value = {1: [cases[0]], 2: [cases[1]], 3: [cases[2]]}

    def fake_rounds(batches, test_roots, *, output_dir):
        for number in batches:
            target = output_dir / f"round_{number:03d}/target_project/public_tests/test_calc.py"
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text("\n".join(test_lines[:number]) + "\n", encoding="utf-8")
            yield number, [str(target)]

    api.iter_assembled_tests.side_effect = fake_rounds
    api.map_tests.side_effect = lambda repo, batch: {n: {1: [keys[1]], 2: [], 3: [keys[3]]}[n] for n in batch}
    api.extract_source.side_effect = lambda repo, funcs: {
        "entry_units": [{**funcs[0], "endLine": 1}],
        "dependencies": {"project": [], "external": []},
    }
    monkeypatch.setattr(main, "Localization", lambda cfg, **_: api)
    monkeypatch.setattr(main, "find_target_dependencies", lambda *args, **kwargs: [])

    tested = []

    def fake_tests(language, cum_cases, *args, **kwargs):
        tested.append(len(cum_cases))
        if len(cum_cases) == 2:
            raise RuntimeError("missing future symbol")
        return {"passed_cases": [(c["filePath"], c["name"]) for c in cum_cases], "passed_instances": len(cum_cases)}

    monkeypatch.setattr(main, "run_target_tests", fake_tests)
    monkeypatch.setattr(main, "run_harbor_verifier", lambda *a, **k: dict(_FAKE_HARBOR_RESULT))
    monkeypatch.setattr(
        translate_batch,
        "_call_model",
        lambda messages: {
            "content": json.dumps(
                {
                    "create_files": {"calc.py": "def add(a, b): return a + b\ndef mul(a, b): return a * b\n"}
                    if len(tested) == 0
                    else {},
                    "edits": [],
                    "implemented": [keys[1]] if len(tested) == 0 else [keys[3]],
                }
            ),
            "finish_reason": "stop",
        },
    )

    out = tmp_path / "out"
    settings = {
        "dataset": {"path": str(dataset), "source_lang": "Java", "target_lang": "Python", "repository": "demo"},
        "codegraph": {"base_url": "http://127.0.0.1:3000", "timeout_seconds": 30},
        "output_dir": str(out),
    }
    summary = main.run_repository(settings)
    assert summary["status"] == "passed"
    assert summary["batches"] == {1: "passed", 2: "deferred", 3: "passed"}
    assert tested == [1, 2, 3]
    logs_dir = Path(summary["target_project"]).parents[3] / "logs/Java_to_Python/demo"
    assert json.loads((logs_dir / "plan.json").read_text(encoding="utf-8")) == {
        "1": [cases[0]],
        "2": [cases[1]],
        "3": [cases[2]],
    }
    assert (logs_dir / "assembly/round_001/target_project/public_tests/test_calc.py").is_file()
    assert (logs_dir / "batch_001/assembly.json").is_file()
    assert json.loads((logs_dir / "batch_001/mapping.json").read_text(encoding="utf-8"))["functions"] == [keys[1]]
    assert "entry_units" in json.loads((logs_dir / "batch_001/source_ranges.json").read_text(encoding="utf-8"))
    assert json.loads((logs_dir / "batch_002/mapping.json").read_text(encoding="utf-8"))["functions"] == []


def test_deferred_cases_are_remapped_and_sliced_with_the_next_batch(tmp_path, monkeypatch):
    """Deferred cases must be mapped and sliced together with subsequent batches."""
    dataset = tmp_path / "dataset"
    source, target_root = _make_harbor_demo(dataset / "Java_to_Python/demo")
    original = target_root / "public_tests"
    original.mkdir(parents=True)
    (source / "Calc.java").write_text("class Calc { int add(int a, int b) { return a + b; } }\n", encoding="utf-8")
    test_lines = ["def test_add(): pass", "def test_mul(): pass"]
    (original / "test_calc.py").write_text("\n".join(test_lines) + "\n", encoding="utf-8")

    cases = [
        {"filePath": "public_tests/test_calc.py", "name": name, "startLine": line}
        for line, name in ((1, "test_add"), (2, "test_mul"))
    ]
    keys = {
        1: {"filePath": "Calc.java", "name": "add", "startLine": 1},
        2: {"filePath": "Calc.java", "name": "mul", "startLine": 1},
    }
    api = Mock()
    api.source, api.target = "Java", "Python"
    api.graph = Mock()
    api.plan_tests.return_value = {1: [cases[0]], 2: [cases[1]]}

    def fake_rounds(batches, test_roots, *, output_dir):
        for number in batches:
            target = output_dir / f"round_{number:03d}/target_project/public_tests/test_calc.py"
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text("\n".join(test_lines[:number]) + "\n", encoding="utf-8")
            yield number, [str(target)]

    api.iter_assembled_tests.side_effect = fake_rounds
    mapped_calls = []

    def fake_map(repo, batch):
        number, refs = next(iter(batch.items()))
        mapped_calls.append((number, [ref["name"] for ref in refs]))
        # Batch 1 mapping is empty and deferred; batch 2 remaps the deferred case too.
        return {number: [] if number == 1 else [keys[1], keys[2]]}

    api.map_tests.side_effect = fake_map
    api.extract_source.side_effect = lambda repo, funcs: {
        "entry_units": [{**func, "endLine": 1} for func in funcs],
        "dependencies": {"project": [], "external": []},
    }
    monkeypatch.setattr(main, "Localization", lambda cfg, **_: api)
    monkeypatch.setattr(main, "find_target_dependencies", lambda *args, **kwargs: [])
    monkeypatch.setattr(main, "load_model_settings", lambda: {"model": "provider/test-model"})
    monkeypatch.setattr(main, "probe_compilation", lambda *args, **kwargs: [])
    monkeypatch.setattr(
        main,
        "run_target_tests",
        lambda language, cumulative, *a, **k: {
            "passed_cases": [(c["filePath"], c["name"]) for c in cumulative],
            "passed_instances": len(cumulative),
        },
    )
    monkeypatch.setattr(main, "run_harbor_verifier", lambda *a, **k: dict(_FAKE_HARBOR_RESULT))

    contexts = []

    def respond(messages):
        contexts.append(json.loads(messages[-1]["content"]))
        return {
            "content": json.dumps(
                {
                    "create_files": {"calc.py": "def add(a, b): return a + b\ndef mul(a, b): return a * b\n"},
                    "edits": [],
                    "implemented": [keys[1], keys[2]],
                }
            ),
            "finish_reason": "stop",
        }

    monkeypatch.setattr(translate_batch, "_call_model", respond)

    out = tmp_path / "out"
    settings = {
        "dataset": {"path": str(dataset), "source_lang": "Java", "target_lang": "Python", "repository": "demo"},
        "codegraph": {"base_url": "http://127.0.0.1:3000", "timeout_seconds": 30},
        "output_dir": str(out),
    }
    summary = main.run_repository(settings)

    assert summary["status"] == "passed"
    assert summary["batches"] == {1: "deferred", 2: "passed"}
    # Batch 2 mapping must include the deferred batch 1 case.
    assert mapped_calls == [(1, ["test_add"]), (2, ["test_add", "test_mul"])]
    # Deferred source entries flow into slicing and translation alongside batch 2.
    assert api.extract_source.call_args.args[1] == [keys[1], keys[2]]
    assert contexts[0]["new_cases"] == [cases[0], cases[1]]
    assert contexts[0]["source_entries"] == [keys[1], keys[2]]
    batch = json.loads((out / "test-model/logs/Java_to_Python/demo/batch_002/summary.json").read_text())
    assert batch["remapped_pending_cases"] == 1


def _single_batch_fixture(tmp_path):
    """Create a single-batch Java-to-Python repository fixture."""
    dataset = tmp_path / "dataset"
    source, target_root = _make_harbor_demo(dataset / "Java_to_Python/demo")
    original = target_root / "public_tests"
    original.mkdir(parents=True)
    (source / "Calc.java").write_text("class Calc { int add(int a, int b) { return a + b; } }\n", encoding="utf-8")
    (original / "test_calc.py").write_text("def test_add(): pass\n", encoding="utf-8")
    case = {"filePath": "public_tests/test_calc.py", "name": "test_add", "startLine": 1}
    key = {"filePath": "Calc.java", "name": "add", "startLine": 1}
    api = Mock()
    api.source, api.target = "Java", "Python"
    api.graph = Mock()
    api.plan_tests.return_value = {1: [case]}

    def fake_rounds(batches, test_roots, *, output_dir):
        for number in batches:
            target = output_dir / f"round_{number:03d}/target_project/public_tests/test_calc.py"
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text("def test_add(): pass\n", encoding="utf-8")
            yield number, [str(target)]

    api.iter_assembled_tests.side_effect = fake_rounds
    api.map_tests.return_value = {1: [key]}
    api.extract_source.return_value = {
        "entry_units": [{**key, "endLine": 1}],
        "dependencies": {"project": [], "external": []},
    }
    settings = {
        "dataset": {"path": str(dataset), "source_lang": "Java", "target_lang": "Python", "repository": "demo"},
        "codegraph": {"base_url": "http://127.0.0.1:3000", "timeout_seconds": 30},
        "output_dir": str(tmp_path / "out"),
    }
    return settings, api, key


def test_compile_diagnostics_are_fed_back_until_the_probe_passes(tmp_path, monkeypatch):
    """Feed compile-probe diagnostics back to repair before running cumulative public tests."""
    settings, api, key = _single_batch_fixture(tmp_path)
    monkeypatch.setattr(main, "Localization", lambda cfg, **_: api)
    monkeypatch.setattr(main, "find_target_dependencies", lambda *args, **kwargs: [])
    monkeypatch.setattr(main, "load_model_settings", lambda: {"model": "provider/test-model"})

    probes, repairs, requests = [], [], []

    def fake_probe(language, cases, project, logs, *, base_image):
        probes.append(language)
        # First probe fails; passes after repair.
        return ["src/calc.py:3:1: error: 'add' was not declared"] if len(probes) == 1 else []

    monkeypatch.setattr(main, "probe_compilation", fake_probe)
    monkeypatch.setattr(main, "run_harbor_verifier", lambda *a, **k: dict(_FAKE_HARBOR_RESULT))
    monkeypatch.setattr(
        main,
        "run_target_tests",
        lambda *args, **kwargs: {"passed_cases": [("public_tests/test_calc.py", "test_add")], "passed_instances": 1},
    )

    def respond(messages):
        requests.append(messages)
        if len(requests) > 1:
            repairs.append(messages[0]["content"])
        if len(requests) == 1:
            return {
                "content": json.dumps(
                    {
                        "create_files": {"calc.py": "def add(a, b): return a + b\n"},
                        "edits": [],
                        "implemented": [key],
                    }
                ),
                "finish_reason": "stop",
            }
        return {
            "content": json.dumps(
                {
                    "create_files": {},
                    "edits": [
                        {
                            "path": "calc.py",
                            "search": "def add(a, b): return a + b",
                            "replace": "def add(a, b):\n    return a + b",
                        }
                    ],
                    "implemented": [key],
                }
            ),
            "finish_reason": "stop",
        }

    monkeypatch.setattr(translate_batch, "_call_model", respond)
    summary = main.run_repository(settings)

    assert summary["status"] == "passed"
    assert len(probes) == 2
    assert len(repairs) == 1 and "src/calc.py:3:1: error: 'add' was not declared" in repairs[0]
    assert "diagnostics" not in json.loads(requests[1][1]["content"])
    # Repair requests must include business source files already written in this batch.
    repair_payload = json.loads(requests[1][1]["content"])
    assert repair_payload["target_files"] == {"calc.py": "def add(a, b): return a + b\n"}
    assert "previous_attempt_files" not in repair_payload


def test_probe_failure_within_budget_stops_after_max_rounds(tmp_path, monkeypatch):
    """Stop repairing once MAX_REPAIR_ROUNDS is exhausted and let public tests report failure."""
    settings, api, key = _single_batch_fixture(tmp_path)
    monkeypatch.setattr(main, "Localization", lambda cfg, **_: api)
    monkeypatch.setattr(main, "find_target_dependencies", lambda *args, **kwargs: [])
    monkeypatch.setattr(main, "load_model_settings", lambda: {"model": "provider/test-model"})

    probes = []

    def always_failing(language, cases, project, logs, *, base_image):
        probes.append(language)
        return ["src/calc.py:1:1: error: syntax error"]

    monkeypatch.setattr(main, "probe_compilation", always_failing)
    monkeypatch.setattr(main, "run_harbor_verifier", lambda *a, **k: dict(_FAKE_HARBOR_RESULT))
    monkeypatch.setattr(
        main,
        "run_target_tests",
        lambda *args, **kwargs: {"passed_cases": [("public_tests/test_calc.py", "test_add")], "passed_instances": 1},
    )
    monkeypatch.setattr(
        translate_batch,
        "_call_model",
        lambda messages: {
            "content": json.dumps(
                {
                    "create_files": {}
                    if "REPAIR REQUEST" in messages[0]["content"]
                    else {"calc.py": "def add(a, b): return a + b\n"},
                    "edits": [],
                    "implemented": [key],
                }
            ),
            "finish_reason": "stop",
        },
    )

    summary = main.run_repository(settings)
    assert summary["status"] == "passed"
    # Probe once more after exhausting repair rounds, then stop retrying.
    assert len(probes) == main.MAX_REPAIR_ROUNDS + 1


def test_runtime_contract_error_is_repaired_but_assertion_failure_is_not(tmp_path, monkeypatch):
    """Repair runtime contract failures; fail immediately on plain assertion failures."""
    settings, api, key = _single_batch_fixture(tmp_path)
    monkeypatch.setattr(main, "Localization", lambda cfg, **_: api)
    monkeypatch.setattr(main, "find_target_dependencies", lambda *args, **kwargs: [])
    monkeypatch.setattr(main, "load_model_settings", lambda: {"model": "provider/test-model"})
    monkeypatch.setattr(main, "probe_compilation", lambda *args, **kwargs: [])

    attempts = []

    def fake_tests(language, cum_cases, *args, **kwargs):
        attempts.append(len(cum_cases))
        if len(attempts) == 1:
            failure = RuntimeError("Container public tests failed with exit code 1")
            failure.repair_diagnostics = ["E   AttributeError: 'Calc' object has no attribute 'add'"]
            raise failure
        return {"passed_cases": [("public_tests/test_calc.py", "test_add")], "passed_instances": 1}

    monkeypatch.setattr(main, "run_target_tests", fake_tests)
    monkeypatch.setattr(main, "run_harbor_verifier", lambda *a, **k: dict(_FAKE_HARBOR_RESULT))
    monkeypatch.setattr(
        translate_batch,
        "_call_model",
        lambda messages: {
            "content": json.dumps(
                {
                    "create_files": {}
                    if "REPAIR REQUEST" in messages[0]["content"]
                    else {"calc.py": "def add(a, b): return a + b\n"},
                    "edits": [],
                    "implemented": [key],
                }
            ),
            "finish_reason": "stop",
        },
    )

    assert main.run_repository(settings)["status"] == "passed"
    assert len(attempts) == 2

    # Assertion failures without repair_diagnostics must abort without repairing.
    settings2, api2, _ = _single_batch_fixture(tmp_path / "second")
    monkeypatch.setattr(main, "Localization", lambda cfg, **_: api2)

    def failing_tests(language, cum_cases, *args, **kwargs):
        raise RuntimeError("Public test report failed: missing=[], extra=[], failed_or_skipped=[('x', 'y')]")

    monkeypatch.setattr(main, "run_target_tests", failing_tests)
    with pytest.raises(RuntimeError, match="Public test report failed"):
        main.run_repository(settings2)


def test_extract_diagnostics_keeps_contract_lines_and_drops_tool_noise(tmp_path):
    """Keep symbol and location lines while dropping build-tool failure summaries."""
    log = tmp_path / "tests.log"
    log.write_text(
        "[ERROR] COMPILATION ERROR :\n"
        "[ERROR] /workspace/src/main/java/com/example/Encryptor.java:[9,25] cannot find symbol\n"
        "[ERROR]   symbol:   method reverse(char[])\n"
        "[ERROR] Failed to execute goal org.apache.maven.plugins:maven-compiler-plugin\n"
        "[ERROR] [Help 1] http://cwiki.apache.org/display/MAVEN/MojoFailureException\n"
        "[INFO] BUILD FAILURE\n",
        encoding="utf-8",
    )
    assert extract_diagnostics("Java", log) == [
        "[ERROR] /workspace/src/main/java/com/example/Encryptor.java:[9,25] cannot find symbol",
        "[ERROR]   symbol:   method reverse(char[])",
    ]

    rust = tmp_path / "rust.log"
    rust.write_text(
        "warning: unused variable: `codestring`\n"
        " --> src/lib.rs:11:46\n"
        "  |\n"
        "error[E0432]: unresolved import `snoack_python_goto::goto`\n"
        " --> tests/public_tests/test_public_goto.rs:3:5\n"
        "  |\n"
        "3 | use snoack_python_goto::goto;\n"
        "error: could not compile `translation_target` (lib) due to 1 previous error\n",
        encoding="utf-8",
    )
    diagnostics = extract_diagnostics("Rust", rust)
    assert diagnostics[0] == "error[E0432]: unresolved import `snoack_python_goto::goto`"
    assert " --> tests/public_tests/test_public_goto.rs:3:5" in diagnostics
    # Location lines under warnings are not contract diagnostics and must be dropped.
    assert not any("src/lib.rs:11:46" in row for row in diagnostics)
    assert not any("could not compile" in row for row in diagnostics)


def test_extract_diagnostics_captures_cpp_linker_errors(tmp_path):
    log = tmp_path / "cpp_link.log"
    log.write_text(
        "/usr/bin/ld: build/foo.cpp.o: in function `main':\n"
        "/usr/bin/ld: foo.cpp:(.text+0x12): undefined reference to `cssselect::parse(std::string const&)'\n"
        "/usr/bin/ld: bar.cpp.o:(.text+0x0): multiple definition of `cssselect::Token::Token()'\n"
        "collect2: error: ld returned 1 exit status\n",
        encoding="utf-8",
    )
    diagnostics = extract_diagnostics("C++", log)
    assert any("undefined reference to" in line for line in diagnostics)
    assert any("multiple definition of" in line for line in diagnostics)
    assert any("collect2: error: ld returned 1 exit status" in line for line in diagnostics)


def test_extract_diagnostics_attaches_source_context_lines(tmp_path):
    java_file = tmp_path / "src/main/java/Demo.java"
    java_file.parent.mkdir(parents=True)
    java_file.write_text("line1\nline2\nline3\nline4_bad\nline5\nline6\nline7\n", encoding="utf-8")
    cpp_file = tmp_path / "src/demo.cpp"
    cpp_file.parent.mkdir(parents=True, exist_ok=True)
    cpp_file.write_text("a\nb\nc_bad\nd\ne\n", encoding="utf-8")
    cs_file = tmp_path / "src/Demo.cs"
    cs_file.write_text("u1\nu2_bad\nu3\n", encoding="utf-8")
    py_file = tmp_path / "demo.py"
    py_file.write_text("p1\np2_bad\np3\n", encoding="utf-8")

    # Java path mapping, deduplication, and ignoring paths outside the project root
    jlog = tmp_path / "java.log"
    jlog.write_text(
        "[ERROR] /workspace/src/main/java/Demo.java:[4,10] illegal escape character\n"
        "[ERROR] /workspace/src/main/java/Demo.java:[4,12] second error same line\n"
        "[ERROR] ../../etc/passwd:[1,1] outside project\n",
        encoding="utf-8",
    )
    jdiag = extract_diagnostics("Java", jlog, project=tmp_path)
    assert sum(1 for row in jdiag if "Context (src/main/java/Demo.java:2-6):" in row) == 1
    assert "  >    4 | line4_bad" in jdiag
    assert "       2 | line2" in jdiag
    assert "       6 | line6" in jdiag
    assert not any("etc/passwd" in row and "Context" in row for row in jdiag)

    # C++
    clog = tmp_path / "cpp.log"
    clog.write_text("src/demo.cpp:3:5: error: unknown type\n", encoding="utf-8")
    cdiag = extract_diagnostics("C++", clog, project=tmp_path)
    assert "  Context (src/demo.cpp:1-5):" in cdiag
    assert "  >    3 | c_bad" in cdiag

    # C#
    sblog = tmp_path / "cs.log"
    sblog.write_text("src/Demo.cs(2,1): error CS1002: ; expected\n", encoding="utf-8")
    sbdiag = extract_diagnostics("C#", sblog, project=tmp_path)
    assert "  Context (src/Demo.cs:1-3):" in sbdiag
    assert "  >    2 | u2_bad" in sbdiag

    # Python
    plog = tmp_path / "py.log"
    plog.write_text('  File "/workspace/demo.py", line 2, in f\nNameError: x\n', encoding="utf-8")
    pdiag = extract_diagnostics("Python", plog, project=tmp_path)
    assert "  Context (demo.py:1-3):" in pdiag
    assert "  >    2 | p2_bad" in pdiag

    # Rust includes spans natively; do not duplicate context lines
    rlog = tmp_path / "rs.log"
    rlog.write_text("error[E0432]: unresolved import\n --> src/lib.rs:1:5\n", encoding="utf-8")
    rdiag = extract_diagnostics("Rust", rlog, project=tmp_path)
    assert not any("Context (" in row for row in rdiag)


def test_rust_runtime_panic_diagnostics_keep_payload_and_context(tmp_path):
    test_rs = tmp_path / "tests/public_tests/test_demo.rs"
    test_rs.parent.mkdir(parents=True)
    test_rs.write_text(
        'line 1\nline 2\nline 3\npanic!("unexpected");\nline 5\nline 6\n',
        encoding="utf-8",
    )
    lib_rs = tmp_path / "src/lib.rs"
    lib_rs.parent.mkdir(parents=True)
    lib_rs.write_text("pub fn a() {}\npub fn b() {}\n", encoding="utf-8")

    panic_log = tmp_path / "rust_panic.log"
    panic_log.write_text(
        "test batch_0::test_timer ... FAILED\n"
        "\n"
        "failures:\n"
        "\n"
        "---- batch_0::test_timer stdout ----\n"
        "thread 'batch_0::test_timer' (245) panicked at tests/public_tests/test_demo.rs:4:5:\n"
        'unexpected line: "Time spent: {0:.5f} s"\n'
        "note: run with `RUST_BACKTRACE=1` environment variable to display a backtrace\n"
        "\n"
        "test result: FAILED. 0 passed; 1 failed; 0 ignored\n",
        encoding="utf-8",
    )
    diags = failure_diagnostics("Rust", panic_log, project=tmp_path)
    assert any('unexpected line: "Time spent: {0:.5f} s"' in line for line in diags)
    assert not any("RUST_BACKTRACE" in line for line in diags)
    assert any("Context (tests/public_tests/test_demo.rs:2-6):" in line for line in diags)

    compile_log = tmp_path / "rust_compile.log"
    compile_log.write_text(
        "error[E0432]: unresolved import `missing_crate`\n"
        " --> src/lib.rs:2:5\n"
        "  |\n"
        "2 | use missing_crate;\n"
        "  |     ^^^^^^^^^^^^^\n",
        encoding="utf-8",
    )
    compile_diags = extract_diagnostics("Rust", compile_log, project=tmp_path)
    assert compile_diags[0] == "error[E0432]: unresolved import `missing_crate`"
    assert not any("Context (src/lib.rs:" in line for line in compile_diags)


def test_diagnostics_capture_python_csharp_context_and_java_generic_lines(tmp_path):
    # Python pytest path:line: AssertionError
    py_test = tmp_path / "public_tests/test_gpu.py"
    py_test.parent.mkdir(parents=True)
    py_test.write_text(
        "l1\nl2\n# Every code 1..24 is registered\nassert 'CUDA_ERROR_' in msg\nl5\nl6\n", encoding="utf-8"
    )
    py_log = tmp_path / "py_fail.log"
    py_log.write_text(
        "E   assert 'CUDA_ERROR_' in ''\n"
        "public_tests/test_gpu.py:4: AssertionError\n"
        "FAILED public_tests/test_gpu.py::test_known\n",
        encoding="utf-8",
    )
    py_diags = failure_diagnostics("Python", py_log, project=tmp_path)
    assert any("public_tests/test_gpu.py:4: AssertionError" in line for line in py_diags)
    assert any("Context (public_tests/test_gpu.py:2-6):" in line for line in py_diags)

    # C# xUnit stack frame in /workspace/...cs:line N
    cs_test = tmp_path / "public_tests/DemoTest.cs"
    cs_test.write_text("l1\nl2\nl3\nAssert.Throws<Exception>(() => {});\nl5\nl6\n", encoding="utf-8")
    cs_log = tmp_path / "cs_fail.log"
    cs_log.write_text(
        "  Failed Demo.DemoTest.TestInvalid [2 ms]\n"
        "  Error Message:\n"
        "   Assert.Throws() Failure: No exception was thrown\n"
        "  Stack Trace:\n"
        "     at Demo.DemoTest.TestInvalid() in /workspace/public_tests/DemoTest.cs:line 4\n",
        encoding="utf-8",
    )
    cs_diags = failure_diagnostics("C#", cs_log, project=tmp_path)
    assert any("DemoTest.cs:line 4" in line for line in cs_diags)
    assert any("Context (public_tests/DemoTest.cs:2-6):" in line for line in cs_diags)

    # Java Maven generic bound continuation lines
    java_log = tmp_path / "java_compile.log"
    java_log.write_text(
        "[ERROR] /workspace/src/main/java/A.java:[29,42] incompatible types: inference variable T has incompatible bounds\n"
        "    equality constraints: java.lang.Object\n"
        "    lower bounds: T,java.lang.Object\n",
        encoding="utf-8",
    )
    java_diags = extract_diagnostics("Java", java_log, project=tmp_path)
    assert any("equality constraints: java.lang.Object" in line for line in java_diags)
    assert any("lower bounds: T,java.lang.Object" in line for line in java_diags)


def test_run_target_tests_timeout_attaches_repair_diagnostics(tmp_path, monkeypatch):
    import subprocess

    project = tmp_path / "target"
    logs = tmp_path / "logs"
    project.mkdir()
    logs.mkdir()
    monkeypatch.setattr(validation, "expected_tests", lambda *args, **kwargs: {"a"})

    def fake_docker(language, case_files, proj, log, **kwargs):
        log.write_text(
            "E           AttributeError: 'Condition' object has no attribute 'notify_one'\n"
            "FAILED public_tests/test_pool.py::test_submit\n",
            encoding="utf-8",
        )
        return subprocess.TimeoutExpired(cmd=["docker", "run"], timeout=240)

    monkeypatch.setattr(validation, "_docker_run_tests", fake_docker)
    with pytest.raises(RuntimeError, match="timed out") as exc_info:
        validation.run_target_tests(
            "Python",
            [{"filePath": "public_tests/test_pool.py", "name": "test_submit", "startLine": 1}],
            tmp_path / "orig",
            project,
            logs,
            None,
            base_image="img:latest",
        )
    diags = exc_info.value.repair_diagnostics
    assert any("AttributeError" in line for line in diags)
    assert any("timed out" in line and "daemon" in line for line in diags)


def test_contract_failure_and_test_failure_diagnostics_cover_all_languages(tmp_path):
    """Extract runtime/assertion diagnostics for all five languages with tail fallback."""
    contract = tmp_path / "contract.log"
    contract.write_text(
        "E   AttributeError: 'PlayToPauseMorph' object has no attribute 'isPlaying'\n"
        "E       Did you mean: 'is_playing'?\n",
        encoding="utf-8",
    )
    assert failure_diagnostics("Python", contract) == [
        "E   AttributeError: 'PlayToPauseMorph' object has no attribute 'isPlaying'",
        "E       Did you mean: 'is_playing'?",
    ]

    assertion = tmp_path / "assertion.log"
    assertion.write_text(
        "FAILED tests/test_calc.py::test_add\nE   AssertionError: assert 3 == 4\n",
        encoding="utf-8",
    )
    assert "E   AssertionError: assert 3 == 4" in failure_diagnostics("Python", assertion)

    java_log = tmp_path / "java.log"
    java_log.write_text(
        "[ERROR] testAdd  Time elapsed: 0.01 s  <<< FAILURE!\norg.opentest4j.AssertionFailedError: expected: <3> but was: <4>\n",
        encoding="utf-8",
    )
    assert any("AssertionFailedError" in line for line in failure_diagnostics("Java", java_log))

    cs_log = tmp_path / "cs.log"
    cs_log.write_text("  Failed SampleTests.TestAdd [10 ms]\n  Expected: 3\n", encoding="utf-8")
    assert any("Failed SampleTests.TestAdd" in line for line in failure_diagnostics("C#", cs_log))

    cpp_log = tmp_path / "cpp.log"
    cpp_log.write_text("[  FAILED  ] CalcTest.Add (0 ms)\n", encoding="utf-8")
    assert failure_diagnostics("C++", cpp_log) == ["[  FAILED  ] CalcTest.Add (0 ms)"]

    rust_log = tmp_path / "rust.log"
    rust_log.write_text(
        "test tests::test_add ... FAILED\npanicked at src/lib.rs:3:5: assertion failed\n", encoding="utf-8"
    )
    assert any("test tests::test_add ... FAILED" in line for line in failure_diagnostics("Rust", rust_log))

    unknown_log = tmp_path / "unknown.log"
    unknown_log.write_text("\n".join(f"plain output line {i}" for i in range(25)), encoding="utf-8")
    tail = failure_diagnostics("Python", unknown_log)
    assert len(tail) == 20 and tail[0] == "plain output line 5"


def test_repair_rejects_missing_and_retries_instead_of_failing_the_repository(tmp_path, monkeypatch):
    """Retry replies containing the removed missing field as format errors."""
    settings, api, key = _single_batch_fixture(tmp_path)
    monkeypatch.setattr(main, "Localization", lambda cfg, **_: api)
    monkeypatch.setattr(main, "find_target_dependencies", lambda *args, **kwargs: [])
    monkeypatch.setattr(main, "load_model_settings", lambda: {"model": "provider/test-model"})

    probes = []

    def fake_probe(language, cases, project, logs, *, base_image):
        probes.append(language)
        return ["src/calc.py:1:1: error: 'xworkflows::base' has not been declared"] if len(probes) == 1 else []

    monkeypatch.setattr(main, "probe_compilation", fake_probe)
    monkeypatch.setattr(main, "run_harbor_verifier", lambda *a, **k: dict(_FAKE_HARBOR_RESULT))
    monkeypatch.setattr(
        main,
        "run_target_tests",
        lambda *args, **kwargs: {"passed_cases": [("public_tests/test_calc.py", "test_add")], "passed_instances": 1},
    )

    calls = []

    def respond(messages):
        calls.append(messages)
        # First reply is initial translation; next is repair attempt containing deprecated missing field.
        if len(calls) == 1:
            return {
                "content": json.dumps(
                    {"create_files": {"calc.py": "def add(a, b): return a + b\n"}, "edits": [], "implemented": [key]}
                ),
                "finish_reason": "stop",
            }
        if len(calls) == 2:
            return {
                "content": json.dumps(
                    {"create_files": {}, "edits": [], "missing": ["xworkflows::base"], "implemented": [key]}
                ),
                "finish_reason": "stop",
            }
        return {"content": json.dumps({"create_files": {}, "edits": [], "implemented": [key]}), "finish_reason": "stop"}

    monkeypatch.setattr(translate_batch, "_call_model", respond)

    summary = main.run_repository(settings)
    assert summary["status"] == "passed"
    assert len(probes) == 2
    # 1 initial translation + 1 rejected repair + 1 format retry.
    assert len(calls) == 3


def test_unified_monotonic_repair_round_across_compile_and_runtime_failure(tmp_path, monkeypatch):
    """Keep repair_round monotonic across compile then test failures without overwriting logs."""
    settings, api, key = _single_batch_fixture(tmp_path)
    monkeypatch.setattr(main, "Localization", lambda cfg, **_: api)
    monkeypatch.setattr(main, "find_target_dependencies", lambda *args, **kwargs: [])
    monkeypatch.setattr(main, "load_model_settings", lambda: {"model": "provider/test-model"})

    probe_calls = 0

    def fake_probe(language, cases, project, logs, *, base_image):
        nonlocal probe_calls
        probe_calls += 1
        if probe_calls == 1:
            return ["src/calc.py:1:1: error: syntax error"]
        return []

    test_calls = 0

    def fake_run_tests(language, cum_cases, *args, **kwargs):
        nonlocal test_calls
        test_calls += 1
        if test_calls == 1:
            exc = RuntimeError("Container public tests failed with exit code 1")
            exc.repair_diagnostics = ["E   AssertionError: assert 1 == 2"]
            raise exc
        return {"passed_cases": [("public_tests/test_calc.py", "test_add")], "passed_instances": 1}

    monkeypatch.setattr(main, "probe_compilation", fake_probe)
    monkeypatch.setattr(main, "run_target_tests", fake_run_tests)
    monkeypatch.setattr(main, "run_harbor_verifier", lambda *a, **k: dict(_FAKE_HARBOR_RESULT))

    calls = []

    def respond(messages):
        calls.append(messages)
        return {
            "content": json.dumps(
                {
                    "create_files": {"calc.py": "def add(a, b): return a + b\n"} if len(calls) == 1 else {},
                    "edits": [],
                    "implemented": [key],
                }
            ),
            "finish_reason": "stop",
        }

    monkeypatch.setattr(translate_batch, "_call_model", respond)

    summary = main.run_repository(settings)
    assert summary["status"] == "passed"
    assert len(calls) == 3
    out_dir = Path(settings["output_dir"])
    assert list(out_dir.rglob("translation_repair_001_request.json"))
    assert list(out_dir.rglob("translation_repair_002_request.json"))


def test_source_blocks_merges_and_sorts_without_character_cap(tmp_path):
    """Return all requested source blocks sorted by path without enforcing a local character cap."""
    src_root = tmp_path / "source"
    src_root.mkdir()
    (src_root / "entry.py").write_text("def entry_fn():\n    return 1\n", encoding="utf-8")
    (src_root / "dep_small.py").write_text("def small_dep():\n    return 2\n", encoding="utf-8")
    (src_root / "dep_large.py").write_text("def large_dep():\n    return '" + ("x" * 70_000) + "'\n", encoding="utf-8")

    ranges = {
        "entry_units": [{"filePath": "entry.py", "name": "entry_fn", "startLine": 1, "endLine": 2}],
        "dependencies": {
            "project": [
                {"filePath": "dep_small.py", "name": "small_dep", "startLine": 1, "endLine": 2},
                {"filePath": "dep_large.py", "name": "large_dep", "startLine": 1, "endLine": 2},
            ],
            "external": [],
        },
    }
    blocks = translate_batch.source_blocks(src_root, ranges, "Python")
    assert [block["filePath"] for block in blocks] == ["dep_large.py", "dep_small.py", "entry.py"]
    assert len(blocks[0]["source"]) > 70_000


def test_validated_files_rejects_invalid_unknown_and_duplicate_implemented_items(tmp_path):
    """Raise ReplyFormatError for malformed, unknown, or duplicate implemented entries."""
    from localization.llm import ReplyFormatError

    project = tmp_path / "target"
    project.mkdir()
    entry = {"filePath": "src/App.java", "name": "buy", "startLine": 10}

    def make_reply(items):
        return {
            "content": json.dumps(
                {
                    "create_files": {"src/TradingClient.cs": "public class TradingClient { public void Buy() {} }\n"},
                    "edits": [],
                    "implemented": items,
                }
            ),
            "finish_reason": "stop",
        }

    with pytest.raises(ReplyFormatError, match="source key containing name"):
        translate_batch.validated_files(make_reply(["bad_item"]), project, "C#", [entry], {})
    with pytest.raises(ReplyFormatError, match="not in this batch's source_entries"):
        translate_batch.validated_files(
            make_reply([{"filePath": "src/TradingClient.cs", "name": "buy", "startLine": 27}]),
            project,
            "C#",
            [entry],
            {},
        )
    with pytest.raises(ReplyFormatError, match="not in this batch's source_entries"):
        translate_batch.validated_files(
            make_reply([{"filePath": "src/App.java", "name": "other", "startLine": 1}]),
            project,
            "C#",
            [entry],
            {},
        )
    with pytest.raises(ReplyFormatError, match="duplicate entry"):
        translate_batch.validated_files(make_reply([entry, entry]), project, "C#", [entry], {})

    produced, implemented = translate_batch.validated_files(make_reply([entry]), project, "C#", [entry], {})
    assert list(produced) == [project / "src/TradingClient.cs"]
    assert implemented == [entry]


def test_last_empty_batch_repairs_when_reuse_previous_fails_with_diagnostics(tmp_path, monkeypatch):
    """Trigger translate_repair when the final reuse_previous batch fails with diagnostics."""
    dataset = tmp_path / "dataset"
    source, target_root = _make_harbor_demo(
        dataset / "Python_to_Rust/demo",
        pair="Python_to_Rust",
        source_lang="Python",
        target_lang="Rust",
        base_image="repo-trans-base-rust:latest",
        build_file=("Cargo.toml", '[package]\nname = "demo"\nversion = "0.1.0"\nedition = "2021"\n'),
    )
    original = target_root / "tests/public_tests"
    original.mkdir(parents=True)
    (source / "calc.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
    (original / "test_one.rs").write_text("#[test] fn t1() {}\n", encoding="utf-8")
    (original / "test_two.rs").write_text("#[test] fn t2() {}\n", encoding="utf-8")

    key = {"filePath": "calc.py", "name": "add", "startLine": 1}
    cases = [
        {"filePath": "tests/public_tests/test_one.rs", "name": "t1", "startLine": 1},
        {"filePath": "tests/public_tests/test_two.rs", "name": "t2", "startLine": 1},
    ]

    class FakeLoc:
        source = "Python"
        target = "Rust"
        graph = object()

        def plan_tests(self, pair, repo):
            return {1: [cases[0]], 2: [cases[1]]}

        def assemble_tests(self, batches, out, *, output_dir):
            r1 = output_dir / "round_001/target_project/tests/public_tests"
            r2 = output_dir / "round_002/target_project/tests/public_tests"
            r1.mkdir(parents=True, exist_ok=True)
            r2.mkdir(parents=True, exist_ok=True)
            (r1 / "test_one.rs").write_text("#[test] fn t1() {}\n", encoding="utf-8")
            (r2 / "test_one.rs").write_text("#[test] fn t1() {}\n", encoding="utf-8")
            (r2 / "test_two.rs").write_text("#[test] fn t2() {}\n", encoding="utf-8")
            return {1: [r1 / "test_one.rs"], 2: [r2 / "test_one.rs", r2 / "test_two.rs"]}

        def iter_assembled_tests(self, batches, out, *, output_dir):
            return iter(self.assemble_tests(batches, out, output_dir=output_dir).items())

        def map_tests(self, repo, batches):
            no = next(iter(batches))
            return {no: [key] if no == 1 else []}

        def extract_source(self, repo, funcs):
            return {
                "entry_units": [{"filePath": "calc.py", "name": "add", "startLine": 1, "endLine": 2}],
                "dependencies": {"project": [], "external": []},
            }

    monkeypatch.setattr(main, "Localization", lambda cfg, **_: FakeLoc())
    monkeypatch.setattr(main, "find_target_dependencies", lambda *a, **k: [])
    monkeypatch.setattr(main, "load_model_settings", lambda: {"model": "provider/test-model"})
    monkeypatch.setattr(main, "prepare_target_test_config", lambda *a, **k: {})
    monkeypatch.setattr(main, "probe_compilation", lambda *a, **k: [])
    monkeypatch.setattr(main, "run_harbor_verifier", lambda *a, **k: dict(_FAKE_HARBOR_RESULT))

    test_calls = 0

    def fake_run_tests(language, cum_cases, *a, **k):
        nonlocal test_calls
        test_calls += 1
        if len(cum_cases) == 2 and test_calls == 2:
            exc = RuntimeError("Container public tests failed with exit code 101")
            exc.repair_diagnostics = ["error[E0432]: unresolved import `demo::extra`"]
            raise exc
        return {"passed_cases": [(c["filePath"], c["name"]) for c in cum_cases], "passed_instances": len(cum_cases)}

    monkeypatch.setattr(main, "run_target_tests", fake_run_tests)

    llm_calls = []

    def fake_model(messages):
        llm_calls.append(messages)
        if len(llm_calls) == 1:
            return {
                "content": json.dumps(
                    {
                        "create_files": {"src/lib.rs": "pub fn add(a: i32, b: i32) -> i32 { a + b }\n"},
                        "edits": [],
                        "implemented": [key],
                    }
                ),
                "finish_reason": "stop",
            }
        return {
            "content": json.dumps(
                {
                    "create_files": {},
                    "edits": [
                        {
                            "path": "src/lib.rs",
                            "search": "pub fn add(a: i32, b: i32) -> i32 { a + b }",
                            "replace": "pub fn add(a: i32, b: i32) -> i32 { a + b }\npub mod extra {}",
                        }
                    ],
                    "implemented": [],
                }
            ),
            "finish_reason": "stop",
        }

    monkeypatch.setattr(translate_batch, "_call_model", fake_model)

    out = tmp_path / "out"
    settings = {
        "dataset": {"path": str(dataset), "source_lang": "Python", "target_lang": "Rust", "repository": "demo"},
        "codegraph": {"base_url": "http://127.0.0.1:3000", "timeout_seconds": 30},
        "output_dir": str(out),
    }
    with pytest.raises(RuntimeError, match="Container public tests failed"):
        main.run_repository(settings)
    assert len(llm_calls) == 1
    batch2 = json.loads((out / "test-model/logs/Python_to_Rust/demo/batch_002/summary.json").read_text())
    assert batch2["status"] == "failed"


def test_configure_logging_and_phase_progress(tmp_path, monkeypatch, caplog):
    """Ensure _configure_logging is idempotent and configures console stderr handlers."""
    import logging
    import sys

    loc_logger = logging.getLogger("localization")
    trans_logger = logging.getLogger("translation")
    orig_handlers = (list(loc_logger.handlers), list(trans_logger.handlers))
    orig_levels = (loc_logger.level, trans_logger.level)
    orig_prop = (loc_logger.propagate, trans_logger.propagate)
    try:
        assert main.logger.name == "translation.main"
        main._configure_logging()
        main._configure_logging()
        for pkg_logger, expected_level in ((trans_logger, logging.INFO), (loc_logger, logging.WARNING)):
            stderr_handlers = [
                h
                for h in pkg_logger.handlers
                if isinstance(h, logging.StreamHandler) and getattr(h, "stream", None) is sys.stderr
            ]
            assert len(stderr_handlers) == 1
            assert stderr_handlers[0].level == expected_level
            assert pkg_logger.level == expected_level
            assert pkg_logger.propagate is False
    finally:
        loc_logger.handlers[:] = orig_handlers[0]
        trans_logger.handlers[:] = orig_handlers[1]
        loc_logger.setLevel(orig_levels[0])
        trans_logger.setLevel(orig_levels[1])
        loc_logger.propagate, trans_logger.propagate = orig_prop


def test_cpp_build_config_inherits_harbor_cmake():
    from translation.build_config import BUILD_FILES

    assert BUILD_FILES["C++"] == ("CMakeLists.txt",)


def test_file_tools_create_and_edit_contracts(tmp_path):
    from localization.llm import ReplyFormatError
    from translation.file_tools import create_file, edit_file

    project = tmp_path / "target"
    project.mkdir()

    # 1. create_file succeeds for new files and rejects existing paths with ReplyFormatError
    created_path, created_bytes = create_file(
        "calc.py",
        "def add(a, b):\n    return a + b\n",
        project=project,
        language="Python",
        existing_paths=set(),
    )
    assert created_path == project / "calc.py"
    created_path.write_bytes(created_bytes)
    with pytest.raises(ReplyFormatError, match="edits"):
        create_file("calc.py", "def x(): pass\n", project=project, language="Python", existing_paths={"calc.py"})

    # 2. edit_file supports ordered multi-hunk edits and trailing-whitespace fallback
    target_files = {"calc.py": "def add(a, b):  \n    return a + b\n\ndef helper():\n    return 1\n"}
    edited_path, edited_bytes = edit_file(
        "calc.py",
        [
            {
                "path": "calc.py",
                "search": "def add(a, b):\n    return a + b",
                "replace": "def add(a, b):\n    return a + b\n\ndef sub(a, b):\n    return a - b",
            },
            {"path": "calc.py", "search": "def helper():\n    return 1", "replace": "def helper():\n    return 2"},
        ],
        project=project,
        language="Python",
        target_files=target_files,
    )
    assert edited_path == project / "calc.py"
    assert edited_bytes.decode("utf-8") == (
        "def add(a, b):\n    return a + b\n\ndef sub(a, b):\n    return a - b\n\ndef helper():\n    return 2\n"
    )

    # 3. Missing files, no match, and multiple matches raise ReplyFormatError
    with pytest.raises(ReplyFormatError, match="create_files"):
        edit_file(
            "missing.py",
            [{"path": "missing.py", "search": "a", "replace": "b"}],
            project=project,
            language="Python",
            target_files=target_files,
        )
    with pytest.raises(ReplyFormatError, match="No matching search snippet"):
        edit_file(
            "calc.py",
            [{"path": "calc.py", "search": "not_here", "replace": "x"}],
            project=project,
            language="Python",
            target_files=target_files,
        )
    dup_files = {"calc.py": "return 1\nother\nreturn 1\n"}
    with pytest.raises(ReplyFormatError, match="matched 2 times") as dup_exc:
        edit_file(
            "calc.py",
            [{"path": "calc.py", "search": "return 1", "replace": "return 2"}],
            project=project,
            language="Python",
            target_files=dup_files,
        )
    assert "lines 1, 3" in str(dup_exc.value)
    # Allow no-op edits (e.g., when a subsequent batch needs no change)
    _, noop_bytes = edit_file(
        "calc.py",
        [{"path": "calc.py", "search": "def helper():\n    return 1", "replace": "def helper():\n    return 1"}],
        project=project,
        language="Python",
        target_files=target_files,
    )
    assert noop_bytes.decode("utf-8") == target_files["calc.py"]

    # 4. validated_files forbids placing the same path in both create_files and edits
    overlap_reply = {
        "content": json.dumps(
            {
                "create_files": {"calc.py": "def a(): pass\n"},
                "edits": [{"path": "calc.py", "search": "def add", "replace": "def sub"}],
                "implemented": [],
            }
        ),
        "finish_reason": "stop",
    }
    with pytest.raises(ReplyFormatError, match="both create_files and edits"):
        translate_batch.validated_files(overlap_reply, project, "Python", [], target_files)

    # 5. READONLY_DIRS and invalid build files raise ReplyFormatError with guidance
    for readonly_path in ("tests/test_main.cpp", "public_tests/a.cpp"):
        with pytest.raises(ReplyFormatError, match="read-only test directories"):
            create_file(readonly_path, "int x;\n", project=project, language="C++", existing_paths=set())
    with pytest.raises(ReplyFormatError) as exc_info:
        create_file(
            "src/CMakeLists.txt",
            "cmake_minimum_required(VERSION 3.16)\n",
            project=project,
            language="C++",
            existing_paths=set(),
        )
    msg = str(exc_info.value)
    assert ".cpp" in msg and ".h" in msg and "CMakeLists.txt" in msg


def test_run_repositories_serial_skip_and_failure_isolation(tmp_path, monkeypatch):
    """Run repositories serially, skipping existing workspaces and isolating failures."""
    dataset = tmp_path / "harbor_dataset"
    out = tmp_path / "results"
    (out / "test-model/workspace/Java_to_Python/already_done").mkdir(parents=True)
    calls = []

    def fake_run_repo(cfg):
        name = cfg["dataset"]["repository"]
        calls.append(name)
        if name == "bad_repo":
            raise RuntimeError("boom")
        return {"status": "passed", "harbor_verification": {"reward": 1.0}}

    monkeypatch.setattr(main, "load_model_settings", lambda: {"model": "provider/test-model"})
    monkeypatch.setattr(main, "run_repository", fake_run_repo)

    settings = {
        "dataset": {
            "path": str(dataset),
            "source_lang": "Java",
            "target_lang": "Python",
            "all_projects": False,
            "projects": ["already_done", "good_repo", "bad_repo", "good_repo", "last_repo"],
        },
        "output_dir": str(out),
    }
    summary = main.run_repositories(settings)
    assert calls == ["good_repo", "bad_repo", "last_repo"]
    assert summary["total"] == 4
    assert summary["passed"] == ["good_repo", "last_repo"]
    assert summary["failed"] == ["bad_repo"]
    assert summary["skipped"] == ["already_done"]
    assert summary["results"]["good_repo"] == {"status": "passed", "reward": 1.0, "metrics": None}
    assert summary["results"]["bad_repo"]["status"] == "failed"
    assert summary["results"]["bad_repo"]["error"] == "boom"
    assert summary["results"]["bad_repo"]["elapsed_seconds"] >= 0.0
    assert summary["results"]["already_done"] == {"status": "skipped", "reason": "workspace_exists"}

    saved = json.loads((out / "test-model/logs/Java_to_Python/run_summary.json").read_text(encoding="utf-8"))
    assert saved == summary


def test_run_repositories_all_projects_lists_sorted_harbor_tasks(tmp_path, monkeypatch):
    """all_projects=True scans and runs Harbor tasks in sorted order, ignoring unrelated dirs."""
    dataset = tmp_path / "harbor_dataset"
    _make_harbor_demo(dataset / "Java_to_Python/repo_b")
    _make_harbor_demo(dataset / "Java_to_Python/repo_a")
    (dataset / "Java_to_Python/not_a_task").mkdir(parents=True)

    calls = []
    monkeypatch.setattr(main, "load_model_settings", lambda: {"model": "provider/test-model"})
    monkeypatch.setattr(
        main,
        "run_repository",
        lambda cfg: (
            calls.append(cfg["dataset"]["repository"]) or {"status": "passed", "harbor_verification": {"reward": 0.0}}
        ),
    )

    settings = {
        "dataset": {
            "path": str(dataset),
            "source_lang": "Java",
            "target_lang": "Python",
            "all_projects": True,
            "projects": [],
        },
        "output_dir": str(tmp_path / "out"),
    }
    summary = main.run_repositories(settings)
    assert calls == ["repo_a", "repo_b"]
    assert summary["passed"] == ["repo_a", "repo_b"]


def test_main_cli_overrides_and_exit_code(tmp_path, monkeypatch, capsys):
    """CLI supports --config / --source_lang / --target_lang and exits 1 on failures."""
    cfg_path = tmp_path / "custom.yaml"
    cfg_path.write_text(
        "dataset:\n"
        f"  path: {tmp_path / 'harbor'}\n"
        "  source_lang: Java\n"
        "  target_lang: Python\n"
        "  all_projects: false\n"
        "  projects:\n"
        "    - demo\n"
        f"output_dir: {tmp_path / 'out'}\n",
        encoding="utf-8",
    )
    seen = {}

    def fake_run(cfg):
        seen["source_lang"] = cfg["dataset"]["source_lang"]
        seen["target_lang"] = cfg["dataset"]["target_lang"]
        return {
            "translation_pair": "Python_to_Rust",
            "total": 1,
            "passed": [],
            "failed": ["demo"],
            "skipped": [],
            "results": {},
        }

    monkeypatch.setattr(main, "run_repositories", fake_run)
    monkeypatch.setattr(main, "_configure_logging", lambda: None)

    with pytest.raises(SystemExit) as single_lang_err:
        main.main(["--config", str(cfg_path), "--source_lang", "Python"])
    assert single_lang_err.value.code == 2

    with pytest.raises(SystemExit) as fail_err:
        main.main(["--config", str(cfg_path), "--source_lang", "Python", "--target_lang", "Rust"])
    assert fail_err.value.code == 1
    assert seen == {"source_lang": "Python", "target_lang": "Rust"}
    assert json.loads(capsys.readouterr().out)["failed"] == ["demo"]


def test_run_all_pairs_runs_pairs_serially_and_writes_summary(tmp_path, monkeypatch):
    """run_all_pairs runs supported pairs serially, writes all_pairs_summary.json, and validates dataset path."""
    dataset = tmp_path / "harbor_dataset"
    out = tmp_path / "results"
    _make_harbor_demo(
        dataset / "Python_to_Rust/repo_r",
        pair="Python_to_Rust",
        source_lang="Python",
        target_lang="Rust",
        base_image="repo-trans-base-rust:latest",
    )
    _make_harbor_demo(dataset / "Java_to_Python/repo_a", pair="Java_to_Python")
    _make_harbor_demo(dataset / "Java_to_Python/repo_b", pair="Java_to_Python")
    (dataset / "Unsupported_to_Lang/ignored").mkdir(parents=True)
    (out / "test-model/workspace/Java_to_Python/repo_b").mkdir(parents=True)

    calls = []

    def fake_run_repo(cfg):
        pair = f"{cfg['dataset']['source_lang']}_to_{cfg['dataset']['target_lang']}"
        repo = cfg["dataset"]["repository"]
        calls.append((pair, repo))
        if repo == "repo_r":
            raise RuntimeError("rust_fail")
        return {"status": "passed", "harbor_verification": {"reward": 1.0}}

    monkeypatch.setattr(main, "load_model_settings", lambda: {"model": "provider/test-model"})
    monkeypatch.setattr(main, "run_repository", fake_run_repo)

    settings = {
        "dataset": {
            "path": str(dataset),
            "source_lang": "C#",
            "target_lang": "Java",
            "all_pairs": True,
            "all_projects": False,
            "projects": ["ignored_repo"],
        },
        "output_dir": str(out),
    }
    summary = main.run_all_pairs(settings)
    assert calls == [("Java_to_Python", "repo_a"), ("Python_to_Rust", "repo_r")]
    assert summary["pairs"] == ["Java_to_Python", "Python_to_Rust"]
    assert summary["total"] == 3
    assert summary["passed"] == 1
    assert summary["failed"] == 1
    assert summary["skipped"] == 1
    assert summary["private_passed"] == 1
    assert (out / "test-model/logs/Java_to_Python/run_summary.json").is_file()
    assert (out / "test-model/logs/Python_to_Rust/run_summary.json").is_file()

    saved = json.loads((out / "test-model/logs/all_pairs_summary.json").read_text(encoding="utf-8"))
    assert saved == summary

    with pytest.raises(ValueError, match="Dataset directory does not exist"):
        main.run_all_pairs({**settings, "dataset": {**settings["dataset"], "path": str(tmp_path / "missing")}})

    empty_dir = tmp_path / "empty_dataset"
    empty_dir.mkdir()
    with pytest.raises(ValueError, match="No supported translation-pair directories"):
        main.run_all_pairs({**settings, "dataset": {**settings["dataset"], "path": str(empty_dir)}})


def test_main_all_pairs_switch_and_cli_override(tmp_path, monkeypatch, capsys):
    """dataset.all_pairs=true calls run_all_pairs; CLI pair overrides to single pair; non-bool raises."""
    cfg_path = tmp_path / "all_pairs.yaml"
    cfg_path.write_text(
        "dataset:\n"
        f"  path: {tmp_path / 'harbor'}\n"
        "  all_pairs: true\n"
        "  source_lang: Java\n"
        "  target_lang: Python\n"
        "  all_projects: false\n"
        "  projects:\n"
        "    - demo\n"
        f"output_dir: {tmp_path / 'out'}\n",
        encoding="utf-8",
    )
    events = []

    def fake_all_pairs(cfg):
        events.append(("all_pairs", cfg["dataset"]["all_pairs"]))
        return {
            "pairs": ["Java_to_Python"],
            "total": 1,
            "passed": 0,
            "failed": 1,
            "skipped": 0,
            "private_passed": 0,
            "pair_summaries": {},
        }

    def fake_single(cfg):
        events.append(
            ("single", cfg["dataset"]["source_lang"], cfg["dataset"]["target_lang"], cfg["dataset"]["all_pairs"])
        )
        return {
            "translation_pair": "Python_to_Rust",
            "total": 1,
            "passed": ["demo"],
            "failed": [],
            "skipped": [],
            "results": {},
        }

    monkeypatch.setattr(main, "run_all_pairs", fake_all_pairs)
    monkeypatch.setattr(main, "run_repositories", fake_single)
    monkeypatch.setattr(main, "_configure_logging", lambda: None)

    with pytest.raises(SystemExit) as fail_err:
        main.main(["--config", str(cfg_path)])
    assert fail_err.value.code == 1
    assert json.loads(capsys.readouterr().out)["failed"] == 1

    main.main(["--config", str(cfg_path), "--source_lang", "Python", "--target_lang", "Rust"])
    assert json.loads(capsys.readouterr().out)["translation_pair"] == "Python_to_Rust"
    assert events == [("all_pairs", True), ("single", "Python", "Rust", False)]

    bad_cfg = tmp_path / "bad.yaml"
    bad_cfg.write_text(
        "dataset:\n"
        f"  path: {tmp_path / 'harbor'}\n"
        "  all_pairs: 'yes'\n"
        "  source_lang: Java\n"
        "  target_lang: Python\n"
        "  all_projects: false\n"
        "  projects:\n"
        "    - demo\n"
        f"output_dir: {tmp_path / 'out'}\n",
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="dataset.all_pairs"):
        main.main(["--config", str(bad_cfg)])


def test_run_repository_writes_unified_run_log_and_metrics(tmp_path, monkeypatch):
    """run_repository writes formatted run.log (both packages), logs batches passed before Harbor, and aggregates metrics."""
    import logging

    settings, api, key = _single_batch_fixture(tmp_path / "metrics_repo")
    monkeypatch.setattr(main, "Localization", lambda cfg, **_: api)
    monkeypatch.setattr(main, "load_model_settings", lambda: {"model": "provider/test-model"})
    monkeypatch.setattr(main, "prepare_target_test_config", lambda *args, **kwargs: {"pytest.ini": ""})

    def fake_translate(batch, candidate, test_paths, build_files, batch_logs, previous, deps):
        logging.getLogger("localization.mapping").info("mapping INFO sentinel")
        with main.llm.usage_scope() as _:
            main.llm.request_with_feedback(
                [{"role": "user", "content": "translate"}],
                lambda r: r,
                "translation",
                send=lambda _m: {
                    "content": "{}",
                    "finish_reason": "stop",
                    "usage": {"prompt_tokens": 100, "completion_tokens": 40, "total_tokens": 140},
                },
            )
        target = candidate / "calc.py"
        target.write_text("def add(a, b): return a + b\n", encoding="utf-8")
        return {"generated_files": ["calc.py"], "implemented": [key]}

    monkeypatch.setattr(main, "translate_batch", fake_translate)
    monkeypatch.setattr(main, "probe_compilation", lambda *args, **kwargs: [])
    monkeypatch.setattr(main, "run_target_tests", lambda *args, **kwargs: {"passed_cases": [], "passed_instances": 1})
    monkeypatch.setattr(
        main,
        "run_harbor_verifier",
        lambda *args, **kwargs: {"reward": 1.0, "passed": True, "staged_files": ["calc.py"]},
    )

    pair_summary = main.run_repositories(
        {
            **settings,
            "dataset": {**settings["dataset"], "all_projects": False, "projects": ["demo"]},
        }
    )
    repo_logs = Path(settings["output_dir"]) / "test-model/logs/Java_to_Python/demo"
    run_log = (repo_logs / "run.log").read_text(encoding="utf-8")
    assert not (repo_logs / "localization.log").exists()
    assert "[INFO] [localization.mapping] mapping INFO sentinel" in run_log
    assert "[INFO] [translation.main] [demo] All 1 batches passed public tests" in run_log
    passed_pos = run_log.index("All 1 batches passed public tests")
    harbor_pos = run_log.index("Harbor private verification finished")
    assert passed_pos < harbor_pos

    batch_summary = json.loads((repo_logs / "batch_001/summary.json").read_text(encoding="utf-8"))
    assert batch_summary["metrics"]["llm"]["calls"] == 1
    assert batch_summary["metrics"]["llm"]["total_tokens"] == 140
    assert batch_summary["metrics"]["llm"]["by_stage"]["translation"]["prompt_tokens"] == 100
    assert batch_summary["metrics"]["elapsed_seconds"] >= 0.0

    repo_summary = json.loads((repo_logs / "summary.json").read_text(encoding="utf-8"))
    assert repo_summary["metrics"]["llm"]["total_tokens"] == 140
    assert repo_summary["metrics"]["repair_rounds"] == 0
    assert pair_summary["metrics"]["llm_calls"] == 1
    assert pair_summary["metrics"]["total_tokens"] == 140
    assert pair_summary["metrics"]["repair_rounds"] == 0
    assert pair_summary["metrics"]["elapsed_seconds"] >= 0.0

    all_summary = main.run_all_pairs(
        {
            **settings,
            "dataset": {**settings["dataset"], "all_pairs": True},
        }
    )
    assert all_summary["metrics"]["total_tokens"] == 0  # skipped existing workspace
    assert all_summary["skipped"] == 1


def test_ablation_settings_validation():
    """Validate defaults, types, unknown keys, and mutually exclusive ablation switches."""
    from localization.config import ablation_settings

    assert ablation_settings({}) == {
        "disable_batching": False,
        "disable_localization": False,
        "disable_source_test_bridge": False,
    }
    assert ablation_settings({"ablation": {"disable_batching": True}}) == {
        "disable_batching": True,
        "disable_localization": False,
        "disable_source_test_bridge": False,
    }
    with pytest.raises(ValueError, match="mapping"):
        ablation_settings({"ablation": True})
    with pytest.raises(ValueError, match="Unknown ablation"):
        ablation_settings({"ablation": {"unknown_switch": True}})
    with pytest.raises(ValueError, match="boolean"):
        ablation_settings({"ablation": {"disable_batching": 1}})
    with pytest.raises(ValueError, match="cannot both be true"):
        ablation_settings({"ablation": {"disable_localization": True, "disable_source_test_bridge": True}})


def test_run_repository_ablation_disable_batching(tmp_path, monkeypatch):
    """A1 skips plan_tests and iter_assembled_tests and runs original public tests as one batch."""
    from localization.config import public_directories
    from localization.public_test_analysis import analyze_tests

    settings, api, key = _single_batch_fixture(tmp_path / "a1_repo")
    settings = {**settings, "ablation": {"disable_batching": True}}

    orig_target = Path(settings["dataset"]["path"]) / "Java_to_Python/demo/environment/target_project"
    orig_test = orig_target / "public_tests/test_calc.py"
    orig_test.write_text(
        "from calc import add\ndef test_first(): assert add(1, 2) == 3\ndef test_second(): assert add(0, 0) == 0\n",
        encoding="utf-8",
    )

    api.plan_tests = lambda *args, **kwargs: (_ for _ in ()).throw(AssertionError("plan_tests must not run"))
    api.iter_assembled_tests = lambda *args, **kwargs: (_ for _ in ()).throw(
        AssertionError("iter_assembled_tests must not run")
    )
    api.single_batch_tests = lambda pair, repo: {
        1: [
            {"filePath": "public_tests/test_calc.py", "name": "test_first", "startLine": 2},
            {"filePath": "public_tests/test_calc.py", "name": "test_second", "startLine": 3},
        ]
    }

    def fake_original_tests(batches, test_dirs, *, output_dir):
        from localization.assembly import materialize_original_tests
        from localization.codegraph import CodeGraph

        graph = CodeGraph(settings["codegraph"])
        analysis = analyze_tests(public_directories(Path(test_dirs[0]).parent), "Python", graph)
        return materialize_original_tests(batches, analysis, output_dir=output_dir)

    api.iter_original_tests = fake_original_tests
    monkeypatch.setattr(main, "Localization", lambda cfg, **_: api)
    monkeypatch.setattr(main, "load_model_settings", lambda: {"model": "test-model"})
    monkeypatch.setattr(main, "prepare_target_test_config", lambda *args, **kwargs: {"pytest.ini": ""})
    monkeypatch.setattr(
        main,
        "translate_batch",
        lambda batch, candidate, *args: (
            (candidate / "calc.py").write_text("def add(a, b): return a + b\n", encoding="utf-8"),
            {"generated_files": ["calc.py"], "implemented": [key]},
        )[1],
    )
    monkeypatch.setattr(main, "probe_compilation", lambda *args, **kwargs: [])
    monkeypatch.setattr(main, "run_target_tests", lambda *args, **kwargs: {"passed_cases": [], "passed_instances": 2})
    monkeypatch.setattr(
        main,
        "run_harbor_verifier",
        lambda *args, **kwargs: {"reward": 1.0, "passed": True, "staged_files": ["calc.py"]},
    )

    summary = main.run_repository(settings)
    assert summary["status"] == "passed"
    assert summary["ablation"]["disable_batching"] is True
    assert list(summary["batches"]) == [1]
    round_test = (
        Path(settings["output_dir"])
        / "test-model/logs/Java_to_Python/demo/assembly/round_001/target_project/public_tests/test_calc.py"
    )
    assert round_test.read_text(encoding="utf-8") == orig_test.read_text(encoding="utf-8")


def test_run_repository_ablation_disable_localization(tmp_path, monkeypatch):
    """A2 skips map_tests and extract_source, feeds full business source only, and accepts empty implemented."""
    settings, api, _key = _single_batch_fixture(tmp_path / "a2_repo")
    settings = {**settings, "ablation": {"disable_localization": True}}

    src_dir = Path(settings["dataset"]["path"]) / "Java_to_Python/demo/environment/source_project"
    (src_dir / "src/main/java").mkdir(parents=True, exist_ok=True)
    (src_dir / "src/test/java").mkdir(parents=True, exist_ok=True)
    (src_dir / "src/main/java/Helper.java").write_text(
        "class Helper { int twice(int x) { return x * 2; } }\n", encoding="utf-8"
    )
    (src_dir / "src/test/java/CalcTest.java").write_text("class CalcTest {}\n", encoding="utf-8")
    (src_dir / "HelperTest.java").write_text("class HelperTest {}\n", encoding="utf-8")

    api.map_tests = lambda *args, **kwargs: (_ for _ in ()).throw(AssertionError("map_tests must not run"))
    api.extract_source = lambda *args, **kwargs: (_ for _ in ()).throw(AssertionError("extract_source must not run"))

    seen_contexts = []

    def fake_call_model(messages):
        seen_contexts.append(json.loads(messages[1]["content"]))
        return {
            "content": json.dumps(
                {
                    "create_files": {"calc.py": "def add(a, b): return a + b\n"},
                    "edits": [],
                    "implemented": [],
                }
            ),
            "finish_reason": "stop",
        }

    monkeypatch.setattr(main, "Localization", lambda cfg, **_: api)
    monkeypatch.setattr(main, "load_model_settings", lambda: {"model": "test-model"})
    monkeypatch.setattr(main, "prepare_target_test_config", lambda *args, **kwargs: {"pytest.ini": ""})
    monkeypatch.setattr(translate_batch, "_call_model", fake_call_model)
    monkeypatch.setattr(main, "probe_compilation", lambda *args, **kwargs: [])
    monkeypatch.setattr(main, "run_target_tests", lambda *args, **kwargs: {"passed_cases": [], "passed_instances": 1})
    monkeypatch.setattr(
        main,
        "run_harbor_verifier",
        lambda *args, **kwargs: {"reward": 1.0, "passed": True, "staged_files": ["calc.py"]},
    )

    summary = main.run_repository(settings)
    assert summary["status"] == "passed"
    assert summary["ablation"]["disable_localization"] is True
    assert len(seen_contexts) == 1
    ctx = seen_contexts[0]
    assert ctx["source_entries"] == []
    block_paths = [block["filePath"] for block in ctx["source_blocks"]]
    assert "src/main/java/Helper.java" in block_paths
    assert "src/test/java/CalcTest.java" not in block_paths
    assert "HelperTest.java" not in block_paths
    mapping_log = json.loads(
        (Path(settings["output_dir"]) / "test-model/logs/Java_to_Python/demo/batch_001/mapping.json").read_text(
            encoding="utf-8"
        )
    )
    assert mapping_log["ablation"] == "disable_localization"


def test_map_tests_ablation_disable_source_test_bridge(tmp_path, monkeypatch):
    """A3 skips source-test call-graph traversal and verifies direct business-function candidates only."""
    from test_mapping import ExampleEncoder

    from localization import Localization, mapping

    repo = tmp_path / "dataset/Java_to_Python/sample"
    src_root = repo / "environment/source_project"
    tgt_root = repo / "environment/target_project"
    (src_root / "src/main/java").mkdir(parents=True)
    (src_root / "src/test/java").mkdir(parents=True)
    (tgt_root / "public_tests").mkdir(parents=True)
    (repo / "task.toml").write_text(
        'version = "1.0"\n\n[metadata]\n'
        'project = "sample"\ntask_name = "sample"\n'
        'translation_pair = "Java_to_Python"\n'
        'source_language = "Java"\ntarget_language = "Python"\n'
        'base_image = "repo-trans-base-python:latest"\n'
        "has_public_tests = true\n",
        encoding="utf-8",
    )
    (src_root / "src/main/java/Calc.java").write_text(
        "class Calc { int add(int a, int b) { return a + b; } }\n", encoding="utf-8"
    )
    (src_root / "src/test/java/CalcTest.java").write_text(
        "import org.junit.Test;\nclass CalcTest { @Test void adds() { new Calc().add(1, 2); } }\n", encoding="utf-8"
    )
    (tgt_root / "public_tests/test_calc.py").write_text("def test_add(): assert add(1, 2) == 3\n", encoding="utf-8")

    cfg = {
        "dataset": {"path": str(tmp_path / "dataset"), "source_lang": "Java", "target_lang": "Python"},
        "codegraph": {"base_url": "http://127.0.0.1:3000", "timeout_seconds": 30},
        "mapping": {"model_path": str(tmp_path)},
        "ablation": {"disable_source_test_bridge": True},
    }
    service = Localization(cfg)
    service._embedding_model = ExampleEncoder()

    monkeypatch.setattr(
        mapping,
        "source_business_calls",
        lambda *args, **kwargs: (_ for _ in ()).throw(AssertionError("source_business_calls must not run")),
    )
    monkeypatch.setattr(
        mapping,
        "verify_source_tests",
        lambda *args, **kwargs: (_ for _ in ()).throw(AssertionError("verify_source_tests must not run")),
    )
    seen_candidates = []

    def fake_verify(ref, context, candidates, records, source_language, target_language, evidence):
        seen_candidates.extend(candidates)
        assert evidence == []
        return candidates[:1]

    monkeypatch.setattr(mapping, "verify_candidates", fake_verify)
    result = service.map_tests(
        "sample", {1: [{"filePath": "public_tests/test_calc.py", "name": "test_add", "startLine": 1}]}
    )
    assert [row["name"] for row in seen_candidates] == ["add"]
    assert all("Test" not in row["filePath"] for row in seen_candidates)
    assert [row["name"] for row in result[1]] == ["add"]
