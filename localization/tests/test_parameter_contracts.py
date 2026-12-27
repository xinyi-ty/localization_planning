"""Regression checks for shared references, snapshots, batches, and analysis outputs."""

from collections import Counter
from pathlib import Path

import pytest
from test_mapping import ExampleEncoder
from test_upstream_only import locator

from localization import api, assembly, llm
from localization.codegraph import symbol_identity, symbol_key
from localization.file_context import check_snapshot, snapshot_roots
from localization.prompts import RANGE_ASSEMBLY_PROMPT
from localization.public_test_analysis import required_units, unit_identity

pytestmark = pytest.mark.usefixtures("confirmed_mapping")


def test_source_key_selects_one_overload_and_accepts_candidate_metadata(tmp_path):
    service, _ = locator(
        tmp_path,
        source="C++",
        target="Python",
        sources={
            "math.cpp": "namespace arithmetic {\nint scale(int x) { return x * 2; }\n"
            "double scale(double x) { return x * 2.0; }\n}\n"
        },
    )
    candidate = {"name": "scale", "filePath": "math.cpp", "startLine": 3, "score": 0.9}
    result = service.extract_source("sample", [candidate])
    assert result
    spans = result["entry_units"] + result["dependencies"]["project"]
    assert any(row["startLine"] == 3 and row["endLine"] == 3 for row in result["entry_units"])
    assert not any(row["startLine"] <= 2 <= row["endLine"] for row in spans)
    for bad in (["arithmetic.scale"], [{"name": "scale", "filePath": "math.cpp"}], [{**candidate, "startLine": True}]):
        with pytest.raises(ValueError):
            service.extract_source("sample", bad)
    assert symbol_identity(candidate) == ("math.cpp", "scale", 3)
    assert set(symbol_key(candidate)) == {"name", "filePath", "startLine"}


def test_original_analysis_shared_by_planning_assembly_and_mapping(tmp_path, monkeypatch):
    service, repo = locator(
        tmp_path,
        source="Java",
        target="Python",
        public={
            "public_tests/test_app.py": "def test_first(): assert True\ndef test_second(): assert True\n",
        },
        sources={"App.java": "class App { int work() { return 3; } }\n"},
    )
    original = api.analyze_tests
    calls = []

    def recorded(*args, **kwargs):
        calls.append(args[0])
        return original(*args, **kwargs)

    monkeypatch.setattr(api, "analyze_tests", recorded)
    service._embedding_model = ExampleEncoder()
    batches = service.plan_tests("Java_to_Python", "sample")
    mapped = service.map_tests("sample", batches)
    paths = service.assemble_tests(batches, repo / "target_project/public_tests", output_dir=tmp_path / "rounds")
    assert len(calls) == 1
    assert list(mapped) == list(paths)
    snapshot = service._current_project["analysis"]["snapshot"]
    assert snapshot["roots"] == ["public_tests"]
    assert snapshot_roots(snapshot) == [(repo / "target_project/public_tests").resolve()]


def test_public_call_edges_are_collected_during_planning_and_reused(tmp_path, monkeypatch):
    service, repo = locator(
        tmp_path,
        public={
            "public_tests/test_app.py": "def helper(): return 1\ndef test_first(): assert helper()\n",
        },
    )
    calls = []
    query = service.graph.callees

    def recorded(root, node):
        calls.append(root)
        return query(root, node)

    monkeypatch.setattr(service.graph, "callees", recorded)
    batches = service.plan_tests("Java_to_Python", "sample")
    analysis = service._current_project["analysis"]
    assert calls
    original_queries = calls.copy()
    (helper,) = (unit for unit in analysis["units"] if unit["kind"] == "helper")
    assert unit_identity(helper) in required_units(analysis, batches[1], service.graph)
    service.assemble_tests(batches, repo / "target_project/public_tests", output_dir=tmp_path / "rounds")
    assert original_queries and calls == original_queries


def test_mapping_preserves_batches_and_unsafe_assembly_reports_failure(tmp_path):
    service, repo = locator(
        tmp_path,
        source="Java",
        target="Python",
        public={
            "public_tests/test_app.py": "def helper(): test_second()\n"
            "def test_first(): helper()\ndef test_second(): assert True\n",
        },
        sources={"App.java": "class App { int work() { return 3; } }\n"},
    )
    service.plan_tests("Java_to_Python", "sample")
    analysis = service._current_project["analysis"]
    batches = {i: [row["case"]] for i, row in enumerate(analysis["cases"], 1)}
    service._embedding_model = ExampleEncoder()
    mapped = service.map_tests("sample", batches)
    assert list(mapped) == [1, 2]
    first_batch = {1: batches[1]}
    assert service.map_tests("sample", first_batch) == {1: mapped[1]}
    with pytest.raises(ValueError, match="omits one or more public test cases"):
        service.assemble_tests(first_batch, repo / "target_project/public_tests", output_dir=tmp_path / "rounds")
    with pytest.raises(ValueError, match="future-batch test"):
        service.assemble_tests(batches, repo / "target_project/public_tests", output_dir=tmp_path / "rounds")
    assert not (tmp_path / "rounds").exists()


def test_assembly_rules_exclude_program_state_and_ranges_keep_decorators(tmp_path):
    service, _ = locator(
        tmp_path,
        public={
            "public_tests/test_app.py": 'import pytest\n@pytest.mark.parametrize("value", [1, 2])\n'
            "def test_value(value):\n    assert value > 0\n"
        },
    )
    batches = service.plan_tests("Java_to_Python", "sample")
    analysis = service._current_project["analysis"]
    row = analysis["cases"][0]
    assert row["case"]["startLine"] == 3 and row["unit"]["startLine"] == 2
    round_stage = assembly.prepare_round(batches, 1, {}, analysis, service.graph)
    assert set(round_stage) == {"context", "constraints", "file_declarations", "blocked_lines"}
    assert not {"analysis", "graph_config"} & round_stage["constraints"].keys()


def test_shared_analysis_rejects_changed_inputs_until_replanning(tmp_path):
    service, repo = locator(tmp_path, public={"public_tests/test_app.py": "def test_first(): assert True\n"})
    batches = service.plan_tests("Java_to_Python", "sample")
    (repo / "target_project/public_tests/test_app.py").write_text("def test_updated(): assert True\n")
    with pytest.raises(ValueError, match="SOURCE_CHANGED"):
        service.map_tests("sample", batches)
    updated = service.plan_tests("Java_to_Python", "sample")
    assert updated[1][0]["name"] == "test_updated"
    check_snapshot(service._current_project["analysis"]["snapshot"])


def test_assembly_uses_range_prompt_with_shared_default_config(tmp_path, monkeypatch):
    service, repo = locator(tmp_path, public={"public_tests/test_app.py": "def test_first(): assert True\n"})
    batches = service.plan_tests("Java_to_Python", "sample")

    def reply(messages):
        assert messages[0]["content"] == RANGE_ASSEMBLY_PROMPT
        return {"content": {"public_tests/test_app.py": [[1, 1]]}}

    monkeypatch.setattr(llm, "_call_model", reply)
    assert service.assemble_tests(batches, repo / "target_project/public_tests", output_dir=tmp_path / "rounds")


def test_generated_validation_keeps_case_scope_when_lines_change(tmp_path):
    code = (
        "import org.junit.Test;\nclass First {\n @Test void common() { assert 1 == 1; }\n}\n"
        "class Second {\n @Test void common() { assert 2 == 2; }\n}\n"
    )
    service, _ = locator(tmp_path, source="C#", target="Java", public={"public_tests/Tests.java": code})
    batches = service.plan_tests("C#_to_Java", "sample")
    analysis = service._current_project["analysis"]
    stage = assembly.prepare_round(batches, max(batches), {}, analysis, service.graph)
    shifted = {"public_tests/Tests.java": "\n" + code}
    assembly._validate_files(shifted, stage["constraints"], analysis, service.graph)
    swapped = (
        code.replace("assert 1 == 1", "TEMP").replace("assert 2 == 2", "assert 1 == 1").replace("TEMP", "assert 2 == 2")
    )
    assert Counter(code.splitlines()) == Counter(swapped.splitlines())
    with pytest.raises(ValueError, match="missing, modified, future, or duplicate tests"):
        assembly._validate_files({"public_tests/Tests.java": swapped}, stage["constraints"], analysis, service.graph)


def test_mapping_candidates_feed_extraction_and_reuse_source_inventory(tmp_path, monkeypatch):
    service, repo = locator(
        tmp_path,
        source="Java",
        target="Python",
        public={
            "public_tests/test_app.py": "def test_add(): assert True\n",
        },
        sources={
            "App.java": "class App { int add(int x,int y) { return x+y; } }\n",
            "tests/AppTest.java": "import org.junit.Test;\nclass AppTest {\n"
            " @Test void checksAdd() { App app = new App(); assert app.add(1, 2) == 3; }\n}\n",
        },
    )
    original = service.graph.functions
    source_calls = []

    def recorded(root):
        if Path(root) == repo / "source_project":
            source_calls.append(root)
        return original(root)

    monkeypatch.setattr(service.graph, "functions", recorded)
    service._embedding_model = ExampleEncoder()
    batches = service.plan_tests("Java_to_Python", "sample")
    mapped = service.map_tests("sample", batches)
    inventory = service._current_project["source_analysis"]
    selected = mapped[1][0]
    assert service.extract_source("sample", [selected])
    assert inventory is service._current_project["source_analysis"] and len(source_calls) == 1
