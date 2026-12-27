"""Tests for mapping review candidate selection, rejection, and reply validation."""

import json

import pytest
from test_mapping import ExampleEncoder
from test_upstream_only import locator

from localization import llm, mapping, mapping_review, prompts
from localization.codegraph import index_identity

CASE = {"name": "test_add", "filePath": "public_tests/test_app.py", "startLine": 1}
CANDIDATES = [
    {"name": "add", "filePath": "App.java", "startLine": 2, "score": 0.9},
    {"name": "multiply", "filePath": "App.java", "startLine": 3, "score": 0.8},
]
RECORDS = {
    index_identity(candidate): {
        "key": {k: candidate[k] for k in ("name", "filePath", "startLine")},
        "node": {"qualifiedName": "App." + candidate["name"]},
        "source": "int " + candidate["name"] + "(int x, int y) { return x+y; }",
    }
    for candidate in CANDIDATES
}


@pytest.mark.parametrize("content,indices", [("[2]", [1]), ("[1,2]", [0, 1]), ("```json\n[1]\n```", [0])])
def test_review_returns_only_selected_source_keys(monkeypatch, content, indices):
    requests = []

    def respond(messages):
        assert messages[0] == {"role": "system", "content": prompts.MAPPING_REVIEW_PROMPT}
        assert messages[1]["role"] == "user"
        requests.append(json.loads(messages[1]["content"]))
        return {"content": content, "finish_reason": "stop"}

    monkeypatch.setattr(llm, "_call_model", respond)
    result = mapping.verify_candidates(CASE, "test and helper source", CANDIDATES, RECORDS, "Java", "Python", [])
    assert result == [RECORDS[index_identity(CANDIDATES[i])]["key"] for i in indices]
    payload = requests[0]
    assert payload["case"] == CASE and payload["test_context"] == "test and helper source"
    assert [row["number"] for row in payload["candidates"]] == [1, 2]
    assert payload["candidates"][0]["source"] == RECORDS[index_identity(CANDIDATES[0])]["source"]


@pytest.mark.parametrize(
    "content,finish",
    [
        ("[0]", "stop"),
        ("[3]", "stop"),
        ("[true]", "stop"),
        ('["1"]', "stop"),
        ("[1,1]", "stop"),
        ('{"name":"invented"}', "stop"),
        ("[1]", "length"),
        ("None", "stop"),
        ("null", "stop"),
        ("[None]", "stop"),
        ("```\n[1]\n```", "stop"),
        ("Here is JSON:\n```json\n[1]\n```", "stop"),
        ("```json\n[1]\n```\n```json\n[2]\n```", "stop"),
    ],
)
def test_invalid_review_raises(monkeypatch, content, finish):
    calls = []

    def respond(messages):
        calls.append(messages)
        return {"content": content, "finish_reason": finish}

    monkeypatch.setattr(llm, "_call_model", respond)
    with pytest.raises(ValueError, match="Invalid mapping_candidates_review reply"):
        mapping.verify_candidates(CASE, "test", CANDIDATES, RECORDS, "Java", "Python", [])
    assert len(calls) == (1 if finish != "stop" else 3)


def test_empty_first_review_reconfirms_each_candidate_with_direct_call_evidence(monkeypatch):
    """Enrich empty first-stage review with direct call evidence and reconfirm per candidate."""
    calls = []

    def respond(messages):
        calls.append(messages)
        if messages[0]["content"] == prompts.MAPPING_REVIEW_PROMPT:
            return {"content": "[]", "finish_reason": "stop"}
        assert messages[0]["content"] == prompts.MAPPING_RECONFIRM_PROMPT
        payload = json.loads(messages[1]["content"])
        assert [row["direct_call_evidence"] for row in payload["candidates"]] == [
            [{"line": 2, "text": "assert add(1, 2) == 3"}],
            [],
        ]
        return {
            "content": json.dumps(
                [
                    {"number": 1, "selected": True, "reason": "The test calls add and asserts the sum."},
                    {"number": 2, "selected": False, "reason": "The test never calls multiply."},
                ]
            ),
            "finish_reason": "stop",
        }

    monkeypatch.setattr(llm, "_call_model", respond)
    result = mapping.verify_candidates(CASE, "test\nassert add(1, 2) == 3\n", CANDIDATES, RECORDS, "Java", "Python", [])
    assert result == [RECORDS[index_identity(CANDIDATES[0])]["key"]]
    assert len(calls) == 2


def test_reconfirm_without_selection_gives_up_the_case(monkeypatch):
    """Drop the test case when second-stage reconfirmation rejects all candidates."""
    calls = []

    def respond(messages):
        calls.append(messages)
        if messages[0]["content"] == prompts.MAPPING_REVIEW_PROMPT:
            return {"content": "[]", "finish_reason": "stop"}
        return {
            "content": json.dumps(
                [
                    {"number": 1, "selected": False, "reason": "The test does not reach add."},
                    {"number": 2, "selected": False, "reason": "The test does not reach multiply."},
                ]
            ),
            "finish_reason": "stop",
        }

    monkeypatch.setattr(llm, "_call_model", respond)
    assert mapping.verify_candidates(CASE, "test", CANDIDATES, RECORDS, "Java", "Python", []) == []
    assert len(calls) == 2


def test_invalid_reconfirm_reply_raises_value_error(monkeypatch):
    """Raise ValueError explicitly when reconfirmation replies remain invalid after retries."""
    calls = []

    def respond(messages):
        calls.append(messages)
        return {"content": "[]", "finish_reason": "stop"}

    monkeypatch.setattr(llm, "_call_model", respond)
    with pytest.raises(ValueError, match="Invalid mapping_candidates_reconfirm reply"):
        mapping.verify_candidates(CASE, "test", CANDIDATES, RECORDS, "Java", "Python", [])
    assert len(calls) == 4


def test_mapping_format_repair_can_return_an_empty_selection(monkeypatch):
    replies = iter(
        [
            "[None]",
            "[]",
            json.dumps(
                [
                    {"number": 1, "selected": False, "reason": "The test does not reach add."},
                    {"number": 2, "selected": False, "reason": "The test does not reach multiply."},
                ]
            ),
        ]
    )
    monkeypatch.setattr(llm, "_call_model", lambda _: {"content": next(replies), "finish_reason": "stop"})
    assert mapping.verify_candidates(CASE, "test", CANDIDATES, RECORDS, "Java", "Python", []) == []


def test_review_model_failure_is_propagated(monkeypatch):
    def fail(messages):
        raise OSError("model unavailable")

    monkeypatch.setattr(llm, "_call_model", fail)
    with pytest.raises(OSError, match="model unavailable") as caught:
        mapping.verify_candidates(CASE, "test", CANDIDATES, RECORDS, "Java", "Python", [])
    assert "mapping_candidates_review call failed" in caught.value.__notes__[0]


def test_reviewed_mapping_deduplicates_and_feeds_source_extraction(tmp_path, monkeypatch):
    service, _ = locator(
        tmp_path,
        source="Java",
        target="Python",
        public={
            "public_tests/test_app.py": "def test_add(): assert True\ndef test_add_again(): assert True\ndef test_unknown(): assert True\n",
        },
        sources={
            "App.java": "class App {\n int add() { return 3; }\n int multiply() { return 4; }\n}\n",
            "tests/AppTest.java": "import org.junit.Test;\nclass AppTest {\n"
            " @Test void checksAdd() { App app = new App(); assert app.add() == 3; }\n}\n",
        },
    )
    service._embedding_model = ExampleEncoder()
    reviews, reconfirms = [], []

    def respond(messages):
        payload = json.loads(messages[1]["content"])
        if messages[0]["content"] == prompts.MAPPING_RECONFIRM_PROMPT:
            reconfirms.append(payload)
            return {
                "content": json.dumps(
                    [
                        {
                            "number": row["number"],
                            "selected": False,
                            "reason": "The test does not reach this candidate.",
                        }
                        for row in payload["candidates"]
                    ]
                ),
                "finish_reason": "stop",
            }
        reviews.append(payload)
        numbers = [row["number"] for row in payload["candidates"] if row["key"]["name"] == "add"]
        return {
            "content": "[]" if payload["case"]["name"] == "test_unknown" else json.dumps(numbers),
            "finish_reason": "stop",
        }

    batches = service.plan_tests("Java_to_Python", "sample")
    monkeypatch.setattr(llm, "_call_model", respond)
    result = service.map_tests("sample", batches)
    assert len(reviews) == 4
    assert [payload["case"]["name"] for payload in reconfirms] == ["test_unknown", "test_unknown"]
    assert all(
        [candidate["key"]["name"] for candidate in payload["candidates"]] == ["add"]
        for payload in reviews[:3] + reconfirms[:1]
    )
    assert [candidate["key"]["name"] for candidate in reviews[3]["candidates"]] == ["multiply"]
    assert [candidate["key"]["name"] for candidate in reconfirms[1]["candidates"]] == ["multiply"]
    assert result == {1: [{"name": "add", "filePath": "App.java", "startLine": 2}]}
    assert service.extract_source("sample", result[1])["entry_units"]


def test_unconfirmed_mapping_keeps_empty_batch(tmp_path, monkeypatch):
    service, _ = locator(
        tmp_path,
        source="Java",
        target="Python",
        public={
            "public_tests/test_app.py": "def test_add(): assert True\n",
        },
        sources={
            "App.java": "class App { int add() { return 3; } }\n",
            "tests/AppTest.java": "import org.junit.Test;\nclass AppTest {\n"
            " @Test void checksAdd() { App app = new App(); assert app.add() == 3; }\n}\n",
        },
    )
    service._embedding_model = ExampleEncoder()
    batches = service.plan_tests("Java_to_Python", "sample")

    def respond(messages):
        payload = json.loads(messages[1]["content"])
        if messages[0]["content"] == prompts.MAPPING_RECONFIRM_PROMPT:
            return {
                "content": json.dumps(
                    [
                        {
                            "number": row["number"],
                            "selected": False,
                            "reason": "The test does not reach this candidate.",
                        }
                        for row in payload["candidates"]
                    ]
                ),
                "finish_reason": "stop",
            }
        return {"content": "[]", "finish_reason": "stop"}

    monkeypatch.setattr(llm, "_call_model", respond)
    assert service.map_tests("sample", batches) == {1: []}


def test_source_test_review_can_combine_two_original_tests(tmp_path, monkeypatch):
    service, _ = locator(
        tmp_path,
        source="Java",
        target="Python",
        public={
            "public_tests/test_app.py": "def test_combined(): assert True\n",
        },
        sources={
            "App.java": "class App {\n int add() { return 3; }\n int multiply() { return 4; }\n}\n",
            "tests/AppTest.java": "import org.junit.Test;\nclass AppTest {\n"
            " @Test void checksAdd() { App app = new App(); assert app.add() == 3; }\n"
            " @Test void checksMultiply() { App app = new App(); assert app.multiply() == 4; }\n}\n",
        },
    )
    service._embedding_model = ExampleEncoder()
    batches = service.plan_tests("Java_to_Python", "sample")
    seen = []

    def respond(messages):
        payload = json.loads(messages[1]["content"])
        if messages[0]["content"] == prompts.SOURCE_TEST_REVIEW_PROMPT:
            seen.append("source")
            assert {r["key"]["name"] for r in payload["source_tests"]} == {"checksAdd", "checksMultiply"}
        else:
            seen.append("business")
            assert {r["key"]["name"] for r in payload["candidates"]} == {"add", "multiply"}
        return {"content": "[1,2]", "finish_reason": "stop"}

    monkeypatch.setattr(llm, "_call_model", respond)
    assert {key["name"] for key in service.map_tests("sample", batches)[1]} == {"add", "multiply"}
    assert seen == ["source", "business"]


def test_python_setup_property_and_parent_method_are_sent_for_review(tmp_path, monkeypatch):
    service, _ = locator(
        tmp_path,
        source="Python",
        target="Java",
        public={
            "public_tests/AppTest.java": "import org.junit.Test;\nclass AppTest {\n"
            " @Test void verifiesField() { Field field = new Field();"
            " assert field.ready; assert field.read() == 4; }\n}\n",
        },
        sources={
            "business.py": "class Base:\n    def read(self): return 4\n\n"
            "class Other:\n    def read(self): return 0\n\n"
            "class Field(Base):\n    @property\n    def ready(self): return True\n",
            "tests/test_field.py": "import unittest\nfrom business import Field\n\n"
            "class TestField(unittest.TestCase):\n"
            "    def setUp(self):\n        self.field = Field()\n"
            "    def test_field(self):\n        assert self.field.ready\n        assert self.field.read() == 4\n",
        },
    )
    service._embedding_model = ExampleEncoder()
    batches = service.plan_tests("Python_to_Java", "sample")
    candidates = []

    def respond(messages):
        assert messages[0]["content"] == prompts.MAPPING_REVIEW_PROMPT
        payload = json.loads(messages[1]["content"])
        candidates.extend(payload["candidates"])
        return {"content": "[1,2]", "finish_reason": "stop"}

    monkeypatch.setattr(llm, "_call_model", respond)
    assert {key["name"] for key in service.map_tests("sample", batches)[1]} == {"ready", "read"}
    assert {row["qualified_name"] for row in candidates} == {"Base::read", "Field::ready"}


def test_python_review_source_preserves_multiline_parameterization(tmp_path):
    source = (
        "import pytest\n"
        "class TestCases:\n"
        "    @outer\n"
        "    @pytest.mark.parametrize(\n"
        "        'folds', [2],\n"
        "    )\n"
        "    def test_case(self, folds):\n"
        "        assert folds == 2\n"
    )
    service, _ = locator(tmp_path, source="Python", target="Java", sources={"tests/test_public.py": source})
    inventory = service._source_analysis(service._project("sample"))
    record = next(row for row in inventory["functions"] if row["key"]["name"] == "test_case")
    assert "@outer" in record["source"]
    assert "@pytest.mark.parametrize" in record["source"]
    assert record["spans"] == [{"filePath": "tests/test_public.py", "startLine": 3, "endLine": 8}]


def test_test_context_excludes_unrelated_same_file_helpers(tmp_path):
    service, _ = locator(
        tmp_path,
        source="Python",
        target="Java",
        public={
            "src/test/java/demo/public_tests/SampleTest.java": (
                "package demo.public_tests;\n"
                "import org.junit.jupiter.api.Test;\n"
                "import org.junit.jupiter.params.ParameterizedTest;\n"
                "import org.junit.jupiter.params.provider.MethodSource;\n"
                "class SampleTest {\n"
                "    static int usedProvider() { return 1; }\n"
                "    static int unusedProvider() { return 2; }\n"
                '    @ParameterizedTest @MethodSource("usedProvider")\n'
                "    void testUsed(int x) {}\n"
                "    @Test void testOther() { unusedProvider(); }\n"
                "}\n"
            ),
        },
    )
    analysis = service._test_analysis(service._project("sample"))
    used_case = next(row for row in analysis["cases"] if row["case"]["name"] == "testUsed")
    ctx = mapping.test_context(analysis, used_case, service.graph)
    assert "usedProvider" in ctx
    assert "unusedProvider" not in ctx


def test_review_numbers_repairs_out_of_range_and_duplicate(monkeypatch):
    """Retry out-of-range or duplicate review numbers via unified feedback."""
    replies = iter(
        [
            {"content": "[0]", "finish_reason": "stop"},
            {"content": "[1, 1]", "finish_reason": "stop"},
            {"content": "[2]", "finish_reason": "stop"},
        ]
    )
    calls = []

    def respond(messages):
        calls.append(messages)
        return next(replies)

    monkeypatch.setattr(llm, "_call_model", respond)
    numbers = mapping_review.review_numbers(
        "sys", {"case": {"filePath": "test_app.py", "startLine": 1, "name": "test_add"}}, 2, "candidates"
    )
    assert numbers == [2]
    assert len(calls) == 3
    assert "between 1 and 2" in calls[1][-1]["content"]
    assert "duplicate" in calls[2][-1]["content"]


def test_verify_source_tests_reconfirms_empty_and_returns_empty_when_rejected(monkeypatch):
    """Trigger per-candidate reconfirmation on empty source-test review; return [] if still empty."""
    candidates = [
        {"filePath": "tests/test_a.py", "name": "test_a", "startLine": 1, "score": 0.65},
        {"filePath": "tests/test_b.py", "name": "test_b", "startLine": 1, "score": 0.30},
    ]
    records = {
        index_identity(candidates[0]): {"key": ("tests/test_a.py", "test_a", 1), "source": "def test_a(): pass"},
        index_identity(candidates[1]): {"key": ("tests/test_b.py", "test_b", 1), "source": "def test_b(): pass"},
    }

    # 1) Stage 1 empty; reconfirmation selects candidate 2
    prompts_seen = []
    replies_reconfirm = iter(
        [
            {"content": "[]", "finish_reason": "stop"},
            {
                "content": json.dumps(
                    [
                        {"number": 1, "selected": False, "reason": "no"},
                        {"number": 2, "selected": True, "reason": "yes"},
                    ]
                ),
                "finish_reason": "stop",
            },
        ]
    )

    def respond_reconfirm(messages):
        prompts_seen.append(messages[0]["content"])
        return next(replies_reconfirm)

    monkeypatch.setattr(llm, "_call_model", respond_reconfirm)
    empty_results = [([], []) for _ in candidates]
    selected = mapping.verify_source_tests(CASE, "test", candidates, empty_results, records, "Python", "Java")
    assert selected == [candidates[1]]
    assert prompts_seen == [prompts.SOURCE_TEST_REVIEW_PROMPT, prompts.SOURCE_TEST_RECONFIRM_PROMPT]

    # 2) If reconfirmation still rejects all, return [] without score fallback
    replies_empty = iter(
        [
            {"content": "[]", "finish_reason": "stop"},
            {
                "content": json.dumps(
                    [
                        {"number": 1, "selected": False, "reason": "no"},
                        {"number": 2, "selected": False, "reason": "no"},
                    ]
                ),
                "finish_reason": "stop",
            },
        ]
    )
    monkeypatch.setattr(llm, "_call_model", lambda _: next(replies_empty))
    assert mapping.verify_source_tests(CASE, "test", candidates, empty_results, records, "Python", "Java") == []


def test_direct_business_fallback_when_source_tests_have_no_call_edges(tmp_path, monkeypatch):
    """Fall back to direct business retrieval when source tests yield no business edges."""
    service, _ = locator(
        tmp_path,
        source="Python",
        target="Java",
        public={
            "public_tests/AppTest.java": "import org.junit.Test;\nclass AppTest {\n @Test void check() { assert add_values(1, 2) == 3; }\n}\n",
        },
        sources={
            "calc.py": "def add_values(a, b):\n    return a + b\n\ndef unrelated():\n    return 0\n",
            "tests/test_calc.py": "def test_placeholder():\n    assert True\n",
        },
    )
    service._embedding_model = ExampleEncoder()
    batches = service.plan_tests("Python_to_Java", "sample")

    # 1) Direct retrieval selects add_values via verify_candidates
    def confirm_add(messages):
        payload = json.loads(messages[1]["content"])
        if messages[0]["content"] == prompts.MAPPING_REVIEW_PROMPT:
            nums = [r["number"] for r in payload["candidates"] if r["key"]["name"] == "add_values"]
            return {"content": json.dumps(nums), "finish_reason": "stop"}
        return {"content": "[]", "finish_reason": "stop"}

    monkeypatch.setattr(llm, "_call_model", confirm_add)
    result = service.map_tests("sample", batches)
    assert [row["name"] for row in result[1]] == ["add_values"]

    # 2) Return [] when verify_candidates rejects all direct candidates
    def reject_all(messages):
        if messages[0]["content"] == prompts.MAPPING_RECONFIRM_PROMPT:
            payload = json.loads(messages[1]["content"])
            return {
                "content": json.dumps(
                    [{"number": r["number"], "selected": False, "reason": "no"} for r in payload["candidates"]]
                ),
                "finish_reason": "stop",
            }
        return {"content": "[]", "finish_reason": "stop"}

    monkeypatch.setattr(llm, "_call_model", reject_all)
    fallback = service.map_tests("sample", batches)
    assert fallback == {1: []}


def test_direct_business_fallback_when_no_original_tests_exist(tmp_path, monkeypatch):
    """Support direct business retrieval when the source repo has no source tests."""
    service, _ = locator(
        tmp_path,
        source="Python",
        target="Java",
        public={
            "public_tests/AppTest.java": "import org.junit.Test;\nclass AppTest {\n @Test void check() { assert compute_sum(1, 2) == 3; }\n}\n",
        },
        sources={
            "math_utils.py": "def compute_sum(a, b):\n    return a + b\n",
        },
    )
    service._embedding_model = ExampleEncoder()
    batches = service.plan_tests("Python_to_Java", "sample")

    def confirm(messages):
        payload = json.loads(messages[1]["content"])
        if messages[0]["content"] == prompts.MAPPING_REVIEW_PROMPT:
            return {"content": json.dumps([r["number"] for r in payload["candidates"]]), "finish_reason": "stop"}
        return {"content": "[]", "finish_reason": "stop"}

    monkeypatch.setattr(llm, "_call_model", confirm)
    result = service.map_tests("sample", batches)
    assert [row["name"] for row in result[1]] == ["compute_sum"]


def test_map_tests_falls_back_to_business_when_source_test_review_rejects_all(tmp_path, monkeypatch):
    service, _ = locator(
        tmp_path,
        source="Java",
        target="Python",
        public={
            "public_tests/test_app.py": "def test_mul(): assert True\n",
        },
        sources={
            "App.java": "class App {\n int add() { return 3; }\n int multiply() { return 4; }\n}\n",
            "tests/AppTest.java": "import org.junit.Test;\nclass AppTest {\n"
            " @Test void checksAdd() { App app = new App(); assert app.add() == 3; }\n"
            " @Test void checksMultiply() { App app = new App(); assert app.multiply() == 4; }\n}\n",
        },
    )
    service._embedding_model = ExampleEncoder()
    batches = service.plan_tests("Java_to_Python", "sample")
    seen = []

    def respond(messages):
        prompt = messages[0]["content"]
        payload = json.loads(messages[1]["content"])
        if prompt == prompts.SOURCE_TEST_REVIEW_PROMPT:
            seen.append("source_review")
            return {"content": "[]", "finish_reason": "stop"}
        if prompt == prompts.SOURCE_TEST_RECONFIRM_PROMPT:
            seen.append("source_reconfirm")
            return {
                "content": json.dumps(
                    [{"number": row["number"], "selected": False, "reason": "no"} for row in payload["source_tests"]]
                ),
                "finish_reason": "stop",
            }
        if prompt == prompts.MAPPING_REVIEW_PROMPT:
            seen.append("business_review")
            numbers = [row["number"] for row in payload["candidates"] if row["key"]["name"] == "multiply"]
            return {"content": json.dumps(numbers), "finish_reason": "stop"}
        return {"content": "[]", "finish_reason": "stop"}

    monkeypatch.setattr(llm, "_call_model", respond)
    result = service.map_tests("sample", batches)
    assert seen == ["source_review", "source_reconfirm", "business_review"]
    assert [row["name"] for row in result[1]] == ["multiply"]


def test_map_tests_falls_back_to_business_when_candidate_review_rejects_all(tmp_path, monkeypatch):
    service, _ = locator(
        tmp_path,
        source="Java",
        target="Python",
        public={
            "public_tests/test_app.py": "def test_mul(): assert True\n",
        },
        sources={
            "App.java": "class App {\n int add() { return 3; }\n int multiply() { return 4; }\n}\n",
            "tests/AppTest.java": "import org.junit.Test;\nclass AppTest {\n"
            " @Test void checksAdd() { App app = new App(); assert app.add() == 3; }\n}\n",
        },
    )
    service._embedding_model = ExampleEncoder()
    batches = service.plan_tests("Java_to_Python", "sample")
    review_candidates = []

    def respond(messages):
        prompt = messages[0]["content"]
        payload = json.loads(messages[1]["content"])
        if prompt == prompts.MAPPING_REVIEW_PROMPT:
            review_candidates.append([row["key"]["name"] for row in payload["candidates"]])
            numbers = [row["number"] for row in payload["candidates"] if row["key"]["name"] == "multiply"]
            return {"content": json.dumps(numbers), "finish_reason": "stop"}
        if prompt == prompts.MAPPING_RECONFIRM_PROMPT:
            return {
                "content": json.dumps(
                    [{"number": row["number"], "selected": False, "reason": "no"} for row in payload["candidates"]]
                ),
                "finish_reason": "stop",
            }
        return {"content": "[]", "finish_reason": "stop"}

    monkeypatch.setattr(llm, "_call_model", respond)
    result = service.map_tests("sample", batches)
    assert review_candidates == [["add"], ["multiply"]]
    assert [row["name"] for row in result[1]] == ["multiply"]
