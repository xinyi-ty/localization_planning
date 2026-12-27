"""Regression tests for LLM line-range selection, rendering, and validation."""

import json
from pathlib import Path

import pytest
from test_upstream_only import locator

from localization import assembly, llm


@pytest.mark.parametrize(
    "selection",
    [
        {"unknown.py": [[1, 1]]},
        {"public_tests/test_app.py": []},
        {"public_tests/test_app.py": [[True, 2]]},
        {"public_tests/test_app.py": [[1, 3]]},
        {"public_tests/test_app.py": [[1, 2], [2, 2]]},
        {"public_tests/test_app.py": [[2, 2], [1, 1]]},
        {"public_tests/test_app.py": [{"line": 1}]},
    ],
)
def test_rejects_invalid_range_or_binding(selection):
    analysis = {
        "language": "Python",
        "files": {"public_tests/test_app.py": {"source": "import app\ndef test_first(): assert True\n"}},
    }
    with pytest.raises(ValueError):
        assembly.render_ranges(selection, analysis, {})


def test_range_render_preserves_original_line_endings_and_aliases():
    name = "public_tests/test_app.py"
    original = "from app import First as Chosen, Second\r\n\r\ndef test_first(): assert Chosen"
    analysis = {
        "language": "Python",
        "files": {name: {"source": original}},
        "imports": {
            name: [
                {
                    "startLine": 1,
                    "endLine": 1,
                    "source": "from app import First as Chosen, Second",
                    "moduleSpecifier": "app",
                    "bindings": [
                        {"importedName": "First", "localName": "Chosen", "isWildcard": False},
                        {"importedName": "Second", "localName": "Second", "isWildcard": False},
                    ],
                    "resolution": {"kind": "unresolved"},
                }
            ]
        },
    }
    chosen = assembly.render_ranges({name: [[1, 1], [3, 3]]}, analysis, {})
    assert chosen[name] == "from app import First as Chosen\r\ndef test_first(): assert Chosen"


def test_range_assembly_restores_graph_confirmed_helper(tmp_path, monkeypatch):
    path = "public_tests/test_app.py"
    original = "def helper(): return 1\ndef test_first(): assert helper() == 1\n"
    service, repo = locator(tmp_path, public={path: original})
    batches = service.plan_tests("Java_to_Python", "sample")
    requests = []

    def reply(messages):
        payload = json.loads(messages[1]["content"])
        requests.append(payload)
        assert payload["constraints"]["fixed_lines"] == {path: [1, 2]}
        return {"content": {}}

    monkeypatch.setattr(llm, "_call_model", reply)
    rounds = service.assemble_tests(batches, repo / "target_project/public_tests", output_dir=tmp_path / "rounds")
    assert len(requests) == 1
    assert Path(rounds[1][0]).read_bytes() == original.encode()


def test_range_assembly_preserves_rust_commented_module_declaration(tmp_path, monkeypatch):
    entry = "public_tests/main.rs"
    test_file = "public_tests/checks.rs"
    original = "// keep original comment mod test_public_base;\nmod checks;\n"
    body = "#[test]\nfn test_first() { assert!(true); }\n"
    service, repo = locator(tmp_path, "Python", "Rust", {entry: original, test_file: body})
    batches = service.plan_tests("Python_to_Rust", "sample")
    monkeypatch.setattr(llm, "_call_model", lambda messages: {"content": {entry: [[1, 2]], test_file: [[1, 2]]}})
    rounds = service.assemble_tests(batches, repo / "target_project/public_tests", output_dir=tmp_path / "rounds")
    assert Path(rounds[1][0]).with_name("main.rs").read_bytes() == original.encode()


def test_range_assembly_keeps_original_python_class_bodies(tmp_path, monkeypatch):
    path = "public_tests/test_app.py"
    source = (
        "class ExpectedError(Exception):\n"
        "    pass\n\n"
        "class Helper:\n"
        "    def result(self):\n"
        "        return 7\n\n"
        "class TestApp:\n"
        "    def test_first(self):\n"
        "        assert issubclass(ExpectedError, Exception)\n"
        "        assert Helper().result() == 7\n"
        "    def test_second(self):\n"
        "        assert True\n"
    )
    service, repo = locator(tmp_path, public={path: source})
    refs = service.plan_tests("Java_to_Python", "sample")[1]
    batches = {index: [ref] for index, ref in enumerate(refs, 1)}

    def reply(messages):
        payload = json.loads(messages[1]["content"])
        return {"content": {path: [[1, 11 if len(payload["cases"]) == 1 else 13]]}}

    monkeypatch.setattr(llm, "_call_model", reply)
    rounds = service.assemble_tests(batches, repo / "target_project/public_tests", output_dir=tmp_path / "rounds")
    first = Path(rounds[1][0]).read_text(encoding="utf-8")
    assert "    pass\n" in first and "    def result(self):\n        return 7\n" in first
    assert "test_second" not in first
    scope = {}
    exec(first, scope)
    scope["TestApp"]().test_first()
    assert Path(rounds[2][0]).read_bytes() == source.encode()


def test_python_keeps_test_class_header_and_setup_without_model_ranges(tmp_path, monkeypatch):
    path = "public_tests/test_app.py"
    source = (
        "class TestApp(\n"
        "    object,\n"
        "):\n"
        "    def setup_method(self):\n"
        "        self.value = 7\n"
        "    def test_first(self):\n"
        "        assert self.value == 7\n"
        "    def test_future(self):\n"
        "        assert False\n"
    )
    service, repo = locator(tmp_path, public={path: source})
    cases = service.plan_tests("Java_to_Python", "sample")[1]
    batches = {number: [case] for number, case in enumerate(cases, 1)}

    def reply(messages):
        payload = json.loads(messages[1]["content"])
        assert {1, 2, 3, 4, 5} <= set(payload["constraints"]["fixed_lines"][path])
        return {"content": "{}"}

    monkeypatch.setattr(llm, "_call_model", reply)
    rounds = service.assemble_tests(batches, repo / "target_project/public_tests", output_dir=tmp_path / "rounds")
    first = Path(rounds[1][0]).read_text(encoding="utf-8")
    assert first == "".join(source.splitlines(keepends=True)[:7])


def test_assembly_preserves_nested_containers_hooks_and_cpp_fixture(tmp_path, monkeypatch):
    java_path = "src/test/java/demo/public_tests/OuterTest.java"
    java_src = (
        "package demo.public_tests;\n"
        "import org.junit.jupiter.api.BeforeEach;\n"
        "import org.junit.jupiter.api.Test;\n"
        "class OuterTest {\n"
        "    @BeforeEach void init() {}\n"
        "    class Inner {\n"
        "        @Test void first() {}\n"
        "        @Test void second() {}\n"
        "    }\n"
        "}\n"
    )
    service, repo = locator(tmp_path / "j", source="Python", target="Java", public={java_path: java_src})
    batches = {
        1: [c for r in service.plan_tests("Python_to_Java", "sample").values() for c in r if c["name"] == "first"],
        2: [c for r in service.plan_tests("Python_to_Java", "sample").values() for c in r if c["name"] == "second"],
    }
    monkeypatch.setattr(
        llm,
        "_call_model",
        lambda messages: {
            "content": {java_path: [[2, 3]]} if len(json.loads(messages[1]["content"])["cases"]) == 1 else {}
        },
    )
    rounds = service.assemble_tests(
        batches, repo / "target_project/src/test/java/demo/public_tests", output_dir=tmp_path / "j_rounds"
    )
    round1_java = Path(rounds[1][0]).read_text(encoding="utf-8")
    assert "package demo.public_tests;" in round1_java
    assert "class OuterTest" in round1_java and "@BeforeEach void init()" in round1_java
    assert "class Inner" in round1_java and "void first()" in round1_java and "second" not in round1_java

    py_path = "public_tests/test_nested.py"
    py_src = (
        "import pytest\n"
        "@pytest.mark.slow\n"
        "class Outer:\n"
        "    class TestInner:\n"
        "        def setup_method(self):\n"
        "            self.val = 1\n"
        "        def test_one(self):\n"
        "            assert self.val == 1\n"
        "        def test_two(self):\n"
        "            assert True\n"
    )
    py_svc, py_repo = locator(tmp_path / "p", public={py_path: py_src})
    py_analysis = py_svc._test_analysis(py_svc._project("sample"))
    py_cases = [row["case"] for row in py_analysis["cases"]]
    py_batches = {
        1: [next(c for c in py_cases if c["name"] == "test_one")],
        2: [next(c for c in py_cases if c["name"] == "test_two")],
    }
    monkeypatch.setattr(llm, "_call_model", lambda messages: {"content": {}})
    py_rounds = py_svc.assemble_tests(
        py_batches, py_repo / "target_project/public_tests", output_dir=tmp_path / "p_rounds"
    )
    round1_py = Path(py_rounds[1][0]).read_text(encoding="utf-8")
    assert "@pytest.mark.slow" in round1_py and "class Outer:" in round1_py and "class TestInner:" in round1_py
    assert "def setup_method(self):" in round1_py and "test_two" not in round1_py

    cpp_path = "public_tests/test_box.cpp"
    cpp_src = (
        "#include <gtest/gtest.h>\n"
        "class BoxFixture : public ::testing::Test {\n"
        "protected:\n"
        "    void SetUp() override {}\n"
        "};\n"
        "TEST_F(BoxFixture, First) { EXPECT_TRUE(true); }\n"
        "TEST_F(BoxFixture, Second) { EXPECT_TRUE(true); }\n"
    )
    cpp_svc, cpp_repo = locator(tmp_path / "c", source="Python", target="C++", public={cpp_path: cpp_src})
    cpp_analysis = cpp_svc._test_analysis(cpp_svc._project("sample"))
    cpp_cases = [row["case"] for row in cpp_analysis["cases"]]
    cpp_batches = {1: [cpp_cases[0]], 2: [cpp_cases[1]]}
    monkeypatch.setattr(
        llm,
        "_call_model",
        lambda messages: {
            "content": {cpp_path: [[1, 1]]} if len(json.loads(messages[1]["content"])["cases"]) == 1 else {}
        },
    )
    cpp_rounds = cpp_svc.assemble_tests(
        cpp_batches, cpp_repo / "target_project/public_tests", output_dir=tmp_path / "c_rounds"
    )
    round1_cpp = Path(cpp_rounds[1][0]).read_text(encoding="utf-8")
    assert "class BoxFixture" in round1_cpp and "SetUp()" in round1_cpp and "Second" not in round1_cpp
