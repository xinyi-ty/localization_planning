"""Candidate mapping dataflow, chunked retrieval, and snapshot checks."""

from types import SimpleNamespace

import pytest
import torch
from test_upstream_only import locator

from localization import mapping, mapping_retrieval

pytestmark = pytest.mark.usefixtures("confirmed_mapping")


class ExampleEncoder:
    def encode(self, texts, *, query):
        vectors = [[1.0, 0.0] if "add" in text else [0.0, 1.0] for text in texts]
        return {"vectors": torch.tensor(vectors), "owners": list(range(len(texts)))}


def test_mapping_public_entry_preserves_batches_and_source_keys(tmp_path, monkeypatch):
    service, _ = locator(
        tmp_path,
        source="Java",
        target="Python",
        public={
            "public_tests/test_add.py": "from app import add\ndef test_add():\n    assert add(1, 2) == 3\n",
            "public_tests/test_multiply.py": "from app import multiply\ndef test_multiply():\n    assert multiply(2, 3) == 6\n",
        },
        sources={
            "App.java": "class App {\n int add(int x, int y) { return x+y; }\n"
            " int multiply(int x, int y) { return x*y; }\n"
            " int addUnrelated() { return 0; }\n}\n",
            "tests/AppTest.java": "import org.junit.Test;\nclass AppTest {\n"
            " @Test void checksAdd() { assert addThroughHelper() == 3; }\n"
            " int addThroughHelper() { App app = new App(); return app.add(1, 2); }\n"
            " @Test void checksMultiply() { App app = new App(); assert app.multiply(2, 3) == 6; }\n}\n",
        },
    )
    service._embedding_model = ExampleEncoder()
    plan = service.plan_tests("Java_to_Python", "sample")
    actual = {}

    def verify(case, context, candidates, records, source_language, target_language, evidence):
        actual[case["name"]] = [candidate["name"] for candidate in candidates]
        return [mapping.symbol_key(candidates[0])]

    monkeypatch.setattr(mapping, "verify_candidates", verify)
    result = service.map_tests("sample", plan)
    assert list(result) == list(plan)
    assert actual == {"test_add": ["add"], "test_multiply": ["multiply"]}
    assert result[1] == [
        {"name": "add", "filePath": "App.java", "startLine": 2},
        {"name": "multiply", "filePath": "App.java", "startLine": 3},
    ]


@pytest.mark.parametrize(
    "source_tests",
    [
        {},
        {
            "tests/AppTest.java": "import org.junit.Test;\nclass AppTest {\n @Test void unrelated() { assert true; }\n}\n",
        },
    ],
)
def test_mapping_falls_back_to_direct_business_candidates_when_source_test_has_no_calls(
    tmp_path, monkeypatch, source_tests
):
    service, _ = locator(
        tmp_path,
        public={"public_tests/test_app.py": "def test_add(): assert True\n"},
        sources={"App.java": "class App { int add() { return 1; } }\n", **source_tests},
    )
    plan = service.plan_tests("Java_to_Python", "sample")
    service._embedding_model = ExampleEncoder()
    seen_candidates = []

    def confirm(case, context, candidates, *args):
        seen_candidates.append([c["name"] for c in candidates])
        return candidates

    monkeypatch.setattr(mapping, "verify_candidates", confirm)
    assert [row["name"] for row in service.map_tests("sample", plan)[1]] == ["add"]
    assert seen_candidates == [["add"]]


def test_source_test_ranking_deduplicates_chunks_and_keeps_top_three():
    functions = [{"key": {"name": f"function_{i}", "filePath": "app.py", "startLine": i + 1}} for i in range(6)]
    vectors = torch.tensor([[0.2, 0.0], [0.9, 0.0], [0.8, 0.0], [0.7, 0.0], [0.6, 0.0], [0.5, 0.0], [0.4, 0.0]])
    result = mapping_retrieval._rank_with_symbol_bonus(
        torch.tensor([[1.0, 0.0]]),
        {"vectors": vectors, "owners": [0, 0, 1, 2, 3, 4, 5]},
        functions,
        set(),
        {},
    )
    assert len(result) == 3
    assert result[0]["name"] == "function_0" and result[0]["score"] == 0.9
    assert len({row["name"] for row in result}) == 3


def test_mapping_sends_all_business_candidates_to_review_without_encoding(tmp_path, monkeypatch):
    names = [f"operation{i}" for i in range(6)]
    methods = "\n".join(f" int {name}() {{ return {i}; }}" for i, name in enumerate(names))
    calls = "\n".join(f"  assert app.{name}() == {i};" for i, name in enumerate(names))
    service, _ = locator(
        tmp_path,
        source="Java",
        target="Python",
        public={"public_tests/test_app.py": "def test_operation(): assert True\n"},
        sources={
            "App.java": f"class App {{\n{methods}\n}}\n",
            "tests/AppTest.java": "import org.junit.Test;\nclass AppTest {\n"
            f" @Test void checksOperations() {{\n"
            f"  App app = new App();\n{calls}\n }}\n}}\n",
        },
    )
    encoding_calls = []

    class RecordingEncoder(ExampleEncoder):
        def encode(self, texts, *, query):
            encoding_calls.append(query)
            return super().encode(texts, query=query)

    def verify(case, context, candidates, records, source_language, target_language, evidence):
        assert sorted(candidate["name"] for candidate in candidates) == names
        return [mapping.symbol_key(candidates[-1])]

    service._embedding_model = RecordingEncoder()
    plan = service.plan_tests("Java_to_Python", "sample")
    monkeypatch.setattr(mapping, "verify_candidates", verify)
    assert service.map_tests("sample", plan) == {
        1: [{"name": "operation5", "filePath": "App.java", "startLine": 7}],
    }
    assert encoding_calls == [True, False]


def test_mapping_rejects_unknown_cases_and_detects_source_changes(tmp_path):
    service, _ = locator(
        tmp_path,
        source="Java",
        target="Python",
        public={
            "public_tests/test_app.py": "def test_add():\n    assert True\n",
        },
        sources={
            "App.java": "class App { int add(int x,int y) { return x+y; } }\n",
            "tests/AppTest.java": "import org.junit.Test;\nclass AppTest {\n"
            " @Test void checksAdd() { assert new App().add(1, 2) == 3; }\n}\n",
        },
    )
    plan = service.plan_tests("Java_to_Python", "sample")
    with pytest.raises(ValueError, match="unknown public test cases"):
        service.map_tests("sample", {1: [{"name": "missing", "filePath": "public_tests/test_app.py", "startLine": 1}]})
    with pytest.raises(ValueError, match="duplicate"):
        service.map_tests("sample", {1: plan[1], 2: plan[1]})


def test_embeddings_requires_existing_local_model_directory(tmp_path):
    settings = {"query_prompt": "query", "document_prompt": "document", "max_length": 512}
    with pytest.raises(FileNotFoundError):
        mapping_retrieval.JinaEmbeddings(tmp_path / "missing-model", settings=settings)


def test_encoder_chunks_cover_long_code_and_return_normalized_vectors(tmp_path, monkeypatch):
    seen, encoded = [], []

    class Tokenizer:
        def encode(self, text, **kwargs):
            encoded.append(text)
            return list(range(len(text.split())))

    class Model:
        def to(self, device):
            return self

        def eval(self):
            return self

        def __call__(self, input_ids, **kwargs):
            seen.append(input_ids[0].tolist())
            hidden = torch.stack((input_ids.float(), torch.ones_like(input_ids).float()), dim=-1)
            return SimpleNamespace(last_hidden_state=hidden)

    monkeypatch.setattr(mapping_retrieval.AutoTokenizer, "from_pretrained", lambda *args, **kwargs: Tokenizer())
    monkeypatch.setattr(mapping_retrieval.AutoModel, "from_pretrained", lambda *args, **kwargs: Model())
    monkeypatch.setattr(torch.cuda, "is_available", lambda: False)
    settings = {"query_prompt": "custom query\n", "document_prompt": "custom document\n", "max_length": 512}
    encoder = mapping_retrieval.JinaEmbeddings(tmp_path, settings=settings)
    result = encoder.encode([" ".join(["code"] * 1200), "short code"], query=False)
    vectors, owners = result["vectors"], result["owners"]
    assert len(seen) > 2 and all(len(ids) <= 512 for ids in seen)
    assert set(range(1200)) <= {token for ids in seen for token in ids}
    assert owners[-1] == 1 and owners.count(0) > 1
    assert torch.allclose(torch.linalg.vector_norm(vectors, dim=1), torch.ones(len(vectors)))
    assert encoded[0] == settings["document_prompt"]
    encoder.encode(["short code"], query=True)
    assert encoded[-2] == settings["query_prompt"]
    encoder.max_length = 258
    with pytest.raises(ValueError, match="mapping.max_length"):
        encoder.encode(["short code"], query=True)


def test_map_tests_filters_empty_source_tests_and_supplements_by_symbol_name(tmp_path, monkeypatch):
    service, _ = locator(
        tmp_path,
        source="Python",
        target="Rust",
        public={
            "tests/public_tests/test_api.rs": "#[test]\nfn test_make_code_err() {\n    let _ = goto::_make_code(None);\n}\n",
        },
        sources={
            "goto.py": "def _make_code(x): return x\ndef with_goto(f): return f\n",
            "tests/test_empty.py": (
                "def test_a(): assert True\ndef test_b(): assert True\ndef test_c(): assert True\n"
            ),
            "tests/test_real.py": (
                "from goto import _make_code, with_goto\n"
                "def test_with_goto_1(): return with_goto(1)\n"
                "def test_with_goto_2(): return with_goto(2)\n"
                "def test_with_goto_3(): return with_goto(3)\n"
                "def test_real_make_code(): return _make_code(None)\n"
            ),
        },
    )

    class RankedEncoder:
        def encode(self, texts, *, query):
            if query:
                return {"vectors": torch.tensor([[1.0, 0.0]]), "owners": [0]}
            vectors = []
            for text in texts:
                if "test_real_make_code" in text:
                    vectors.append([0.1, 1.0])
                else:
                    vectors.append([0.9, 0.0])
            return {"vectors": torch.tensor(vectors), "owners": list(range(len(texts)))}

    captured = {}

    def fake_review(case, context, shortlist, *args):
        captured["shortlist"] = [item["name"] for item in shortlist]
        return [item for item in shortlist if item["name"] == "test_real_make_code"]

    monkeypatch.setattr(mapping, "verify_source_tests", fake_review)
    monkeypatch.setattr(
        mapping,
        "verify_candidates",
        lambda case, context, candidates, *args: [c for c in candidates if c["name"] == "_make_code"],
    )
    service._embedding_model = RankedEncoder()
    plan = service.plan_tests("Python_to_Rust", "sample")
    mapped = service.map_tests("sample", plan)
    assert all(
        name in {"test_with_goto_1", "test_with_goto_2", "test_with_goto_3", "test_real_make_code"}
        for name in captured["shortlist"]
    )
    assert "test_a" not in captured["shortlist"]
    assert "test_real_make_code" in captured["shortlist"]
    assert [item["name"] for item in mapped[1]] == ["_make_code"]


@pytest.mark.xfail(
    strict=True,
    reason="Blocked on upstream codegraph_api issue 4: getCallees().references omits cross-file non-function symbol imports",
)
def test_map_tests_and_extract_source_support_non_function_symbol_entries(tmp_path, monkeypatch):
    service, _ = locator(
        tmp_path,
        source="Python",
        target="Rust",
        public={
            "tests/public_tests/test_meta.rs": "#[test]\nfn test_version() {\n    assert!(!VERSION.is_empty());\n    let _ = CustomError;\n}\n",
        },
        sources={
            "pkg/__init__.py": '__version__ = "1.2.3"\nclass CustomError(Exception):\n    pass\n',
            "tests/test_meta.py": 'from pkg import __version__, CustomError\ndef test_version():\n    assert __version__ == "1.2.3"\n    raise CustomError()\n',
        },
    )
    monkeypatch.setattr(mapping, "verify_source_tests", lambda case, ctx, shortlist, *a: shortlist[:1])
    monkeypatch.setattr(mapping, "verify_candidates", lambda case, ctx, candidates, *a: candidates)
    service._embedding_model = ExampleEncoder()
    plan = service.plan_tests("Python_to_Rust", "sample")
    mapped = service.map_tests("sample", plan)
    names = {item["name"] for item in mapped[1]}
    assert "__version__" in names
    assert "CustomError" in names
    extracted = service.extract_source("sample", mapped[1])
    entry_names = {row["name"] for row in extracted["entry_units"]}
    assert "__version__" in entry_names
    assert "CustomError" in entry_names
