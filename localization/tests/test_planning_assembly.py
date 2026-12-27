"""Tests for LLM batch planning and line-range assembly contracts."""

import json
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
from test_upstream_only import SAMPLES, locator

from localization import llm, prompts
from localization.codegraph import symbol_key

SOURCE = "def test_first(): assert True\ndef test_second(): assert True\n"


def model_reply(messages):
    payload = json.loads(messages[1]["content"])
    if messages[0]["content"] == prompts.RANGE_ASSEMBLY_PROMPT:
        names = {case["name"] for case in payload["cases"]}
        value = {
            file["filePath"]: [
                [i, i]
                for i, line in enumerate(file["source"].splitlines(), 1)
                if any(f"def {name}(" in line for name in names)
            ]
            for file in payload["files"]
        }
    else:
        value = {str(case["number"]): [case["number"]] for case in payload["cases"]}
    return {"content": json.dumps(value), "finish_reason": "stop"}


@pytest.mark.parametrize("fenced", [False, True])
def test_llm_plan_feeds_range_assembly(tmp_path, monkeypatch, fenced):
    service, repo = locator(tmp_path, public={"public_tests/test_app.py": SOURCE})
    requests = []

    def reply(messages):
        requests.append(json.loads(messages[1]["content"]))
        response = model_reply(messages)
        if fenced:
            response["content"] = "```json\n" + response["content"] + "\n```"
        return response

    monkeypatch.setattr(llm, "_call_model", reply)
    batches = service.plan_tests("Java_to_Python", "sample")
    plan_calls = len(requests)
    assert plan_calls == 1 and set(requests[0]) == {"language", "cases", "files", "public_test_dependencies"}
    assert [case["number"] for case in requests[0]["cases"]] == [1, 2]
    assert list(batches.values()) == [[symbol_key(case)] for case in requests[0]["cases"]]
    rounds = service.assemble_tests(batches, repo / "target_project/public_tests", output_dir=tmp_path / "rounds")
    assert list(rounds) == list(batches)
    assert len(requests) == plan_calls + len(batches)
    assert Path(rounds[max(rounds)][0]).read_text(encoding="utf-8") == SOURCE


@pytest.mark.parametrize("failure", ["network", "json", "truncated", "missing", "duplicate", "unknown", "zero", "gap"])
def test_pure_plan_failure_is_reported_without_fallback(tmp_path, monkeypatch, caplog, failure):
    service, _ = locator(tmp_path, public={"public_tests/test_app.py": SOURCE})
    calls = []

    def reply(messages):
        calls.append(messages)
        if failure == "network":
            raise OSError("model unavailable")
        response = model_reply(messages)
        if failure == "json":
            response["content"] = "invalid JSON"
        elif failure == "truncated":
            response["finish_reason"] = "length"
        else:
            numbers = [case["number"] for case in json.loads(messages[1]["content"])["cases"]]
            invalid = {
                "missing": {"1": numbers[:1]},
                "duplicate": {"1": [*numbers, numbers[0]]},
                "unknown": {"1": [*numbers, 99]},
                "zero": {"1": [*numbers, 0]},
                "gap": {"2": numbers},
            }
            response["content"] = json.dumps(invalid[failure])
        return response

    monkeypatch.setattr(llm, "_call_model", reply)
    with pytest.raises((ValueError, OSError)):
        service.plan_tests("Java_to_Python", "sample")
    assert "Batch planning failed" in caplog.text
    if failure in {"unknown", "zero"}:
        assert "unknown case number" in caplog.text
    assert len(calls) == (1 if failure in {"network", "truncated"} else 3)


@pytest.mark.parametrize("invalid_case", [{"name": "test_first"}, "1", True])
def test_plan_repairs_invalid_number_format_once(tmp_path, monkeypatch, invalid_case):
    service, _ = locator(tmp_path, public={"public_tests/test_app.py": SOURCE})
    calls = []

    def reply(messages):
        calls.append(messages)
        response = model_reply(messages)
        if len(calls) == 1:
            response["content"] = json.dumps({"1": [invalid_case]})
        return response

    monkeypatch.setattr(llm, "_call_model", reply)
    assert len(service.plan_tests("Java_to_Python", "sample")) == 2
    assert len(calls) == 2 and "integer case numbers" in calls[1][-1]["content"]


@pytest.mark.parametrize(
    "failure",
    ["network", "json", "full_source", "truncated", "fence_explanation", "multiple_fences", "invalid_fenced_json"],
)
def test_assembly_failure_publishes_no_partial_output(tmp_path, monkeypatch, caplog, failure):
    service, repo = locator(tmp_path, public={"public_tests/test_app.py": SOURCE})
    monkeypatch.setattr(llm, "_call_model", model_reply)
    batches = service.plan_tests("Java_to_Python", "sample")
    calls = []

    def reply(messages):
        calls.append(messages)
        response = model_reply(messages)
        if len(calls) == 1:
            return response
        if failure == "network":
            raise OSError("model unavailable")
        if failure == "json":
            response["content"] = "{invalid}"
        elif failure in ("fence_explanation", "multiple_fences", "invalid_fenced_json"):
            body = "{invalid}" if failure == "invalid_fenced_json" else response["content"]
            block = "```json\n" + body + "\n```"
            response["content"] = {
                "fence_explanation": "Here is the JSON:\n" + block,
                "multiple_fences": block + "\n" + block,
                "invalid_fenced_json": block,
            }[failure]
        elif failure == "truncated":
            response["finish_reason"] = "length"
        else:
            response["content"] = json.dumps({"public_tests/test_app.py": SOURCE})
        return response

    monkeypatch.setattr(llm, "_call_model", reply)
    output = tmp_path / "rounds"
    with pytest.raises((ValueError, OSError)):
        service.assemble_tests(batches, repo / "target_project/public_tests", output_dir=output)
    assert len(calls) == (2 if failure in {"network", "truncated"} else 4) and not output.exists()
    assert "failed" in caplog.text


def test_fenced_assembly_retries_with_validation_error(tmp_path, monkeypatch):
    service, repo = locator(tmp_path, public={"public_tests/test_app.py": SOURCE})
    monkeypatch.setattr(llm, "_call_model", model_reply)
    batches = service.plan_tests("Java_to_Python", "sample")
    requests = []

    def reply(messages):
        requests.append(json.loads(messages[1]["content"]))
        response = model_reply(messages)
        if len(requests) == 1:
            response["content"] = json.dumps({"public_tests/test_app.py": [[1, 99]]})
        response["content"] = "```json\n" + response["content"] + "\n```"
        return response

    monkeypatch.setattr(llm, "_call_model", reply)
    rounds = service.assemble_tests(batches, repo / "target_project/public_tests", output_dir=tmp_path / "rounds")
    assert len(requests) == 3
    assert "out of bounds" in requests[1]["validation_error"]
    assert "previous_selection" in requests[1] and "99" in requests[1]["previous_selection"]
    assert Path(rounds[1][0]).read_text(encoding="utf-8") == SOURCE.splitlines(keepends=True)[0]
    assert Path(rounds[2][0]).read_text(encoding="utf-8") == SOURCE


def test_assembly_masks_and_strips_blocked_future_lines(tmp_path, monkeypatch):
    content = (
        "def helper():\n"
        "    return 1\n"
        "def test_first():\n"
        "    assert helper() == 1\n"
        "def test_second():\n"
        "    value = helper()\n"
        "    assert value == 1\n"
    )
    total_lines = len(content.splitlines())
    service, repo = locator(tmp_path, public={"public_tests/test_app.py": content})

    def plan_reply(messages):
        payload = json.loads(messages[1]["content"])
        numbers = [case["number"] for case in payload["cases"]]
        return {"content": json.dumps({str(i + 1): [n] for i, n in enumerate(numbers)})}

    monkeypatch.setattr(llm, "_call_model", plan_reply)
    batches = service.plan_tests("Java_to_Python", "sample")
    assert len(batches) == 2

    requests = []

    def assemble_reply(messages):
        requests.append(json.loads(messages[1]["content"]))
        return {"content": json.dumps({"public_tests/test_app.py": [[1, total_lines]]})}

    monkeypatch.setattr(llm, "_call_model", assemble_reply)
    rounds = service.assemble_tests(batches, repo / "target_project/public_tests", output_dir=tmp_path / "rounds")
    assert len(requests) == 2
    masked_source = requests[0]["files"][0]["source"]
    assert "5-7: [OMITTED FUTURE TEST LINES - DO NOT SELECT]" in masked_source
    assert "def test_second" not in masked_source
    assert requests[0]["constraints"]["excluded_line_ranges"] == {"public_tests/test_app.py": [[5, 7]]}
    round1_text = Path(rounds[1][0]).read_text(encoding="utf-8")
    assert "test_first" in round1_text and "test_second" not in round1_text
    assert Path(rounds[2][0]).read_text(encoding="utf-8") == content


def test_assembly_can_defer_future_initialization(tmp_path, monkeypatch):
    basic = "def test_basic():\n    assert BasicService().ready()\n"
    advanced = "def test_advanced():\n    assert shared.ready()\n"
    original = "from app import BasicService, AdvancedService\nshared = AdvancedService()\n" + basic + advanced
    service, repo = locator(tmp_path, public={"public_tests/test_app.py": original})

    def reply(messages):
        payload = json.loads(messages[1]["content"])
        if "new_cases" not in payload:
            return {"content": {case["number"]: [case["number"]] for case in payload["cases"]}}
        first_round = len(payload["cases"]) == 1
        plan = [[3, 4]] if first_round else [[1, 6]]
        return {"content": {"public_tests/test_app.py": plan}}

    monkeypatch.setattr(llm, "_call_model", reply)
    batches = service.plan_tests("Java_to_Python", "sample")
    assert len(batches) == 2
    rounds = service.assemble_tests(batches, repo / "target_project/public_tests", output_dir=tmp_path / "rounds")
    assert list(rounds) == [1, 2]

    class BasicService:
        def ready(self):
            return True

    monkeypatch.setitem(sys.modules, "app", SimpleNamespace(BasicService=BasicService))
    namespace = {}
    exec(Path(rounds[1][0]).read_text(encoding="utf-8"), namespace)
    namespace["test_basic"]()
    assert Path(rounds[2][0]).read_text(encoding="utf-8") == original


def test_assembly_can_defer_an_entire_future_only_import(tmp_path, monkeypatch):
    basic = "def test_first(): assert True\n"
    original = "import advanced\n" + basic + "def test_second(): assert advanced.ready()\n"
    service, repo = locator(tmp_path, public={"public_tests/test_app.py": original})

    def reply(messages):
        payload = json.loads(messages[1]["content"])
        if "new_cases" not in payload:
            return {"content": {case["number"]: [case["number"]] for case in payload["cases"]}}
        return {"content": {"public_tests/test_app.py": [[2, 2]] if len(payload["cases"]) == 1 else [[1, 3]]}}

    monkeypatch.setattr(llm, "_call_model", reply)
    batches = service.plan_tests("Java_to_Python", "sample")
    rounds = service.assemble_tests(batches, repo / "target_project/public_tests", output_dir=tmp_path / "rounds")
    assert Path(rounds[1][0]).read_text(encoding="utf-8") == basic


def test_assembly_can_defer_a_whole_future_file_with_compiler_directives(tmp_path, monkeypatch):
    service, repo = locator(
        tmp_path,
        public={
            "public_tests/test_a.py": "def test_first(): assert True\n",
            "public_tests/test_b.py": "from __future__ import annotations\ndef test_second(): assert True\n",
        },
    )

    def reply(messages):
        payload = json.loads(messages[1]["content"])
        if "new_cases" not in payload:
            refs = {case["name"]: case["number"] for case in payload["cases"]}
            return {"content": {1: [refs["test_first"]], 2: [refs["test_second"]]}}
        wanted = {case["filePath"] for case in payload["cases"]}
        return {
            "content": {
                file["filePath"]: [[1, len(file["source"].splitlines())]]
                for file in payload["files"]
                if file["filePath"] in wanted
            }
        }

    monkeypatch.setattr(llm, "_call_model", reply)
    batches = service.plan_tests("Java_to_Python", "sample")
    rounds = service.assemble_tests(batches, repo / "target_project/public_tests", output_dir=tmp_path / "rounds")
    assert len(rounds[1]) == 1 and len(rounds[2]) == 2
    assert not list((tmp_path / "rounds/round_001").rglob("test_b.py"))


@pytest.mark.parametrize(
    "source,target",
    [
        ("C#", "Java"),
        ("C++", "Python"),
        ("Java", "C#"),
        ("Java", "Python"),
        ("Python", "C++"),
        ("Python", "Java"),
        ("Python", "Rust"),
    ],
)
def test_seven_pairs_use_native_inventory_and_preserve_sources(tmp_path, monkeypatch, source, target):
    name, code = SAMPLES[target]
    service, repo = locator(
        tmp_path, source, target, {"public_tests/" + name: code, "public_tests/data.txt": "resource"}
    )
    requests = []

    def reply(messages):
        payload = json.loads(messages[1]["content"])
        requests.append(payload)
        if "new_cases" not in payload:
            return {"content": {"1": [case["number"] for case in payload["cases"]]}, "finish_reason": "stop"}
        return {"content": {file["filePath"]: [[1, len(code.splitlines())]] for file in payload["files"]}}

    monkeypatch.setattr(llm, "_call_model", reply)
    batches = service.plan_tests(source + "_to_" + target, "sample")
    assert len(batches) == 1 and len(batches[1]) == 2
    rounds = service.assemble_tests(batches, repo / "target_project/public_tests", output_dir=tmp_path / "rounds")
    assert list(rounds) == [1] and len(requests) == 2
    assert Path(rounds[1][0]).read_bytes() == code.encode()
    assert Path(rounds[1][0]).with_name("data.txt").read_text() == "resource"


@pytest.mark.parametrize("failure", ["compiler_directive", "helper_body", "used_import"])
def test_assembly_preserves_confirmed_required_source(tmp_path, monkeypatch, failure):
    first_part = (
        "from __future__ import annotations\nimport app\n"
        "def helper(): return app.value()\ndef test_first(): assert helper() == 1\n"
    )
    original = first_part + "def test_second(): assert True\n"
    service, repo = locator(tmp_path, public={"public_tests/test_app.py": original})

    def reply(messages):
        payload = json.loads(messages[1]["content"])
        if "new_cases" not in payload:
            by_name = {c["name"]: c["number"] for c in payload["cases"]}
            return {"content": {1: [by_name["test_first"]], 2: [by_name["test_second"]]}}
        if len(payload["cases"]) == 2:
            return {"content": {"public_tests/test_app.py": [[1, 5]]}}
        selected = {"compiler_directive": [[2, 4]], "helper_body": [[1, 2], [4, 4]], "used_import": [[1, 1], [3, 4]]}
        return {"content": {"public_tests/test_app.py": selected[failure]}}

    monkeypatch.setattr(llm, "_call_model", reply)
    batches = service.plan_tests("Java_to_Python", "sample")
    output = tmp_path / "rounds"
    rounds = service.assemble_tests(batches, repo / "target_project/public_tests", output_dir=output)
    assert Path(rounds[1][0]).read_text(encoding="utf-8") == first_part


@pytest.mark.parametrize("order", ["earlier", "same", "later"])
def test_plan_checks_dependencies_through_public_test_helpers(tmp_path, monkeypatch, order):
    source = "def test_a(): assert helper() == 1\ndef helper(): return test_b()\ndef test_b(): return 1\n"
    service, _ = locator(tmp_path, public={"public_tests/test_app.py": source})

    def reply(messages):
        payload = json.loads(messages[1]["content"])
        cases = {case["name"]: case["number"] for case in payload["cases"]}
        a, b = cases["test_a"], cases["test_b"]
        assert payload["public_test_dependencies"] == [{"case": a, "requires": b}]
        plans = {"earlier": {1: [b], 2: [a]}, "same": {1: [a, b]}, "later": {1: [a], 2: [b]}}
        return {"content": plans[order]}

    monkeypatch.setattr(llm, "_call_model", reply)
    if order == "later":
        with pytest.raises(ValueError, match="violates public-test dependency order.*test_a.*test_b"):
            service.plan_tests("Java_to_Python", "sample")
    else:
        plan = service.plan_tests("Java_to_Python", "sample")
        assert plan[1][0]["name"] == ("test_b" if order == "earlier" else "test_a")


@pytest.mark.parametrize(
    "source,target,name,original,first_batch",
    [
        (
            "C#",
            "Java",
            "NumbersTest.java",
            (
                "package example;\nimport org.junit.Test;\nclass NumbersTest {\n"
                " @Test void first() { }\n @Test void second() { }\n}\n"
            ),
            "package example;\nimport org.junit.Test;\nclass NumbersTest {\n @Test void first() { }\n}\n",
        ),
        (
            "Java",
            "C#",
            "NumbersTest.cs",
            (
                "using Xunit;\nnamespace Example\n{\n class NumbersTest\n {\n"
                "  [Fact] public void First() { }\n  [Fact] public void Second() { }\n }\n}\n"
            ),
            "using Xunit;\nnamespace Example\n{\n class NumbersTest\n {\n  [Fact] public void First() { }\n }\n}\n",
        ),
        (
            "Python",
            "Rust",
            "numbers_test.rs",
            "#[test]\nfn first() { assert!(true); }\n#[test]\nfn second() { assert!(true); }\n",
            "#[test]\nfn first() { assert!(true); }\n",
        ),
    ],
)
def test_assembly_preserves_confirmed_owner_and_test_markers(
    tmp_path,
    monkeypatch,
    source,
    target,
    name,
    original,
    first_batch,
):
    file = "public_tests/" + name
    service, repo = locator(tmp_path, source, target, {file: original})

    def reply(messages):
        payload = json.loads(messages[1]["content"])
        if "new_cases" not in payload:
            return {"content": {case["number"]: [case["number"]] for case in payload["cases"]}}
        imports = {"Java": [[2, 2]], "C#": [[1, 1]]}
        return {"content": {file: imports[target]} if target in imports else {}}

    monkeypatch.setattr(llm, "_call_model", reply)
    plan = service.plan_tests(source + "_to_" + target, "sample")
    rounds = service.assemble_tests(plan, repo / "target_project/public_tests", output_dir=tmp_path / "rounds")
    assert Path(rounds[1][0]).read_text(encoding="utf-8") == first_batch
    assert Path(rounds[2][0]).read_text(encoding="utf-8") == original


def test_plan_repairs_dependency_violation_and_missing_case_with_feedback(tmp_path, monkeypatch):
    """Recover from omitted cases and dependency violations via feedback retries."""
    source = (
        "def helper():\n    return 1\n\n"
        "def test_first():\n    assert helper() == 1\n\n"
        "def test_second():\n    assert test_first() is None\n"
    )
    service, _ = locator(tmp_path, public={"public_tests/test_app.py": source})
    calls = []

    def reply(messages):
        calls.append(messages)
        numbers = [case["number"] for case in json.loads(messages[1]["content"])["cases"]]
        if len(calls) == 1:
            return {"content": json.dumps({"1": numbers[:1]}), "finish_reason": "stop"}
        if len(calls) == 2:
            # Deliberately place the required case into a later batch
            return {"content": json.dumps({"1": [numbers[1]], "2": [numbers[0]]}), "finish_reason": "stop"}
        return {"content": json.dumps({"1": numbers}), "finish_reason": "stop"}

    monkeypatch.setattr(llm, "_call_model", reply)
    batches = service.plan_tests("Java_to_Python", "sample")
    assert len(batches) == 1
    assert len(calls) == 3
    assert "omits one or more public test cases" in calls[1][-1]["content"]
    assert "dependency" in calls[2][-1]["content"]


def test_plan_tests_soft_split_feedback_retries_once_and_allows_inseparable_fallback(tmp_path, monkeypatch):
    from localization import llm

    tests_src = "\n".join(f"def test_case_{i}():\n    assert {i} == {i}\n" for i in range(1, 7))
    service, _ = locator(
        tmp_path,
        source="Java",
        target="Python",
        public={
            "public_tests/test_suite.py": tests_src,
        },
    )

    calls = []

    def fake_send(messages):
        calls.append(messages)
        if len(calls) == 1:
            return {"content": json.dumps({"1": [1, 2, 3, 4, 5, 6]}), "finish_reason": "stop"}
        return {"content": json.dumps({"1": [1, 2], "2": [3, 4], "3": [5, 6]}), "finish_reason": "stop"}

    monkeypatch.setattr(llm, "_call_model", fake_send)
    batches = service.plan_tests("Java_to_Python", "sample")
    assert len(calls) == 2
    assert "at most 3 cases" in calls[1][-1]["content"]
    assert list(batches) == [1, 2, 3]
    assert [len(v) for v in batches.values()] == [2, 2, 2]

    # Allow the plan through on the second attempt if it remains unsplit
    calls.clear()
    monkeypatch.setattr(
        llm,
        "_call_model",
        lambda messages: (
            calls.append(messages) or {"content": json.dumps({"1": [1, 2, 3, 4, 5, 6]}), "finish_reason": "stop"}
        ),
    )
    fallback_batches = service.plan_tests("Java_to_Python", "sample")
    assert len(calls) == 2
    assert list(fallback_batches) == [1]
    assert len(fallback_batches[1]) == 6
