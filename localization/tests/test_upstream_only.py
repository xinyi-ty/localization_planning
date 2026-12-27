"""Synthetic checks for upstream-only graph queries and static/LLM fallbacks."""

import ast
import builtins
from pathlib import Path

import pytest

from localization import Localization
from localization.codegraph import CodeGraph
from localization.config import load_config
from localization.file_context import SourceText, check_snapshot
from localization.public_test_analysis import analyze_tests

SAMPLES = {
    "Python": (
        "test_numbers.py",
        "from app import add\ndef test_first(): assert add(1, 2) == 3\ndef test_second(): assert add(0, 0) == 0\n",
    ),
    "Java": (
        "NumbersTest.java",
        "import org.junit.Test;\nclass NumbersTest {\n @Test void first() { App.add(1, 2); }\n @Test void second() { App.add(0, 0); }\n}\n",
    ),
    "C#": (
        "NumbersTest.cs",
        "using Xunit;\nclass NumbersTest {\n [Fact] public void First() { App.Add(1, 2); }\n [Fact] public void Second() { App.Add(0, 0); }\n}\n",
    ),
    "C++": (
        "numbers_test.cpp",
        "#include <gtest/gtest.h>\nTEST(Numbers, First) { EXPECT_EQ(add(1, 2), 3); }\nTEST(Numbers, Second) { EXPECT_EQ(add(0, 0), 0); }\n",
    ),
    "Rust": (
        "numbers_test.rs",
        "use app::add;\n#[test]\nfn first() { assert_eq!(add(1, 2), 3); }\n#[test]\nfn second() { assert_eq!(add(0, 0), 0); }\n",
    ),
}


_BASE_IMAGES = {
    "Python": "repo-trans-base-python:latest",
    "Java": "repo-trans-base-java:latest",
    "C#": "repo-trans-base-csharp:latest",
    "C++": "repo-trans-base-cpp:latest",
    "Rust": "repo-trans-base-rust:latest",
}


def locator(tmp_path, source="Java", target="Python", public=None, sources=None):
    pair = source + "_to_" + target
    root = tmp_path / "dataset" / pair / "sample"
    env_root = root / "environment"
    env_root.mkdir(parents=True, exist_ok=True)
    (root / "task.toml").write_text(
        'version = "1.0"\n\n[metadata]\n'
        'project = "sample"\ntask_name = "sample"\n'
        f'translation_pair = "{pair}"\n'
        f'source_language = "{source}"\n'
        f'target_language = "{target}"\n'
        f'base_image = "{_BASE_IMAGES[target]}"\n'
        "has_public_tests = true\n",
        encoding="utf-8",
    )
    for directory, files in [("target_project", public or {}), ("source_project", sources or {})]:
        (env_root / directory).mkdir(parents=True, exist_ok=True)
        for file, text in files.items():
            path = env_root / directory / file
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(text.encode())
    config = load_config()
    config["dataset"] = {"path": str(tmp_path / "dataset"), "source_lang": source, "target_lang": target}
    return Localization(config), env_root


def source_key(service, name, file):
    project = service._project("sample")
    records = service._source_analysis(project)["functions"]
    matches = [
        record["key"] for record in records if record["key"]["name"] == name and record["key"]["filePath"] == file
    ]
    assert len(matches) == 1, matches
    return matches[0]


@pytest.fixture(autouse=True)
def prohibit_local_parsers(monkeypatch):
    original = builtins.__import__

    def checked(name, *args, **kwargs):
        if name == "ast" or name.startswith("tree_sitter"):
            raise AssertionError("Local syntax parsing is forbidden in localization modules: " + name)
        return original(name, *args, **kwargs)

    # Block direct imports inside localization modules while leaving pytest assertion rewriting intact.
    def scoped(name, globals=None, *args, **kwargs):
        if globals and globals.get("__name__", "").startswith("localization"):
            return checked(name, globals, *args, **kwargs)
        return original(name, globals, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", scoped)


def test_source_dependencies_and_missing_entry(tmp_path):
    service, _ = locator(
        tmp_path,
        source="Python",
        target="Java",
        sources={
            "service.py": "from dependency import Helper\nclass Service:\n    def run(self): return Helper().value()\n",
            "dependency.py": "class Helper:\n    def value(self): return 3\n",
        },
    )
    result = service.extract_source("sample", [source_key(service, "run", "service.py")])
    assert result["entry_units"][0]["filePath"] == "service.py"
    assert any(row["filePath"] == "dependency.py" for row in result["dependencies"]["project"])
    with pytest.raises(ValueError, match="Entry function not found"):
        service.extract_source("sample", [{"name": "missing", "filePath": "service.py", "startLine": 1}])


def test_source_module_qualified_names_and_namespace_ambiguity(tmp_path):
    service, _ = locator(
        tmp_path,
        source="Python",
        target="Java",
        sources={
            "pkg/service.py": "class Service:\n    def run(self): return 3\n",
            "other/service.py": "class Service:\n    def run(self): return 4\n",
        },
    )
    result = service.extract_source("sample", [source_key(service, "run", "pkg/service.py")])
    assert result and {row["filePath"] for row in result["entry_units"]} == {"pkg/service.py"}
    assert service.extract_source("sample", [source_key(service, "run", "other/service.py")])


def test_source_short_namespace_keeps_owning_class(tmp_path):
    service, _ = locator(
        tmp_path,
        source="C++",
        target="Python",
        sources={
            "worker.hpp": "namespace outer { namespace inner {\nclass Worker { public: int run() { return 3; } };\n}}\n"
        },
    )
    result = service.extract_source("sample", [source_key(service, "run", "worker.hpp")])
    assert result and result["entry_units"][0]["filePath"] == "worker.hpp"


def test_source_includes_parent_package_initialization(tmp_path):
    service, _ = locator(
        tmp_path,
        source="Python",
        target="Java",
        sources={
            "pkg/__init__.py": "from .startup import boot\nboot()\n",
            "pkg/startup.py": "def boot(): return 3\n",
            "pkg/service.py": "def run(): return 4\n",
        },
    )
    result = service.extract_source("sample", [source_key(service, "run", "pkg/service.py")])
    assert result and "pkg/__init__.py" in {r["filePath"] for r in result["dependencies"]["project"]}


def test_source_only_follows_used_python_reexports_and_package_startup(tmp_path):
    service, _ = locator(
        tmp_path,
        "Python",
        "Java",
        sources={
            "pkg/__init__.py": "from .parsing import parse\nfrom .formatting import format_value as format\n"
            "from .startup import boot\nboot()\ndef unrelated(): return parse()\n"
            "from . import parsing\nparse_alias = parsing.parse\n",
            "pkg/formatting.py": "def format_value(): return 3\n",
            "pkg/parsing.py": "def parse(): return 9\n",
            "pkg/startup.py": "def boot(): return 0\n",
            "pkg/main.py": "from . import format\ndef run(): return format()\n",
        },
    )
    result = service.extract_source("sample", [source_key(service, "run", "pkg/main.py")])
    project = result["dependencies"]["project"]
    assert {r["filePath"] for r in project} == {"pkg/main.py", "pkg/__init__.py", "pkg/formatting.py", "pkg/startup.py"}
    lines = {
        line for r in project if r["filePath"] == "pkg/__init__.py" for line in range(r["startLine"], r["endLine"] + 1)
    }
    assert lines == {2, 3, 4}


def test_source_python_class_binding_uses_explicit_import(tmp_path):
    service, _ = locator(
        tmp_path,
        "Python",
        "Java",
        sources={
            "app.py": "from chosen import digest as selected\nfrom other import unused\n"
            "def local_digest(): return selected()\n\n"
            "class Signer:\n    digest = staticmethod(local_digest)\n"
            "    def run(self): return self.digest()\n",
            "chosen.py": "def digest(): return 4\n",
            "other.py": "def digest(): return 9\ndef unused(): return 10\n",
        },
    )
    result = service.extract_source("sample", [source_key(service, "run", "app.py")])
    project = result["dependencies"]["project"]
    assert {r["filePath"] for r in project} == {"app.py", "chosen.py"}
    assert any(r["name"].endswith("local_digest") for r in project)
    assert not any(r["filePath"] == "app.py" and r["startLine"] == 2 for r in project)


def test_source_python_keeps_complete_decorators_and_follows_their_dependencies(tmp_path):
    service, _ = locator(
        tmp_path,
        "Python",
        "Java",
        sources={
            "app.py": "from dataclasses import dataclass\n"
            "from decorators import decorate\n\n"
            "@dataclass\n@decorate(\n    True,\n)\n"
            "class Timer:\n    seconds: int\n    def run(self): return self.seconds\n",
            "decorators.py": "def decorate(enabled):\n    return lambda cls: cls\n",
        },
    )
    result = service.extract_source("sample", [source_key(service, "run", "app.py")])
    assert result["entry_units"][0]["startLine"] == 4
    assert any(r["filePath"] == "decorators.py" and r["startLine"] == 1 for r in result["dependencies"]["project"])
    assert [row["name"] for row in result["dependencies"]["external"]] == ["dataclasses"]


def test_source_python_preserves_guarded_type_definitions(tmp_path):
    service, _ = locator(
        tmp_path,
        "Python",
        "Java",
        sources={
            "app.py": "from typing import TYPE_CHECKING\n"
            "if TYPE_CHECKING:\n    class Value:\n        pass\n"
            "else:\n    class Value:\n        pass\n"
            "def run(value: Value): return value\n",
        },
    )
    result = service.extract_source("sample", [source_key(service, "run", "app.py")])
    assert [(row["startLine"], row["endLine"]) for row in result["dependencies"]["project"]] == [(1, 1), (2, 7)]


def test_source_literal_headers_missing_from_symbol_index(tmp_path):
    service, _ = locator(
        tmp_path,
        source="C++",
        target="Python",
        sources={
            "include/worker.hh": "#pragma once\nclass Worker { public: Worker(); };\n",
            "worker.cc": '#include "include/worker.hh"\nWorker::Worker() {}\n',
        },
    )
    result = service.extract_source("sample", [source_key(service, "Worker", "worker.cc")])
    assert result and "include/worker.hh" in {
        r["filePath"] for r in result["entry_units"] + result["dependencies"]["project"]
    }
    assert "worker.cc" in {r["filePath"] for r in result["entry_units"]}
    # The .hh type is indexed now: its declaration is an entry, not an unknown-header fallback.


def test_project_angle_include_is_not_also_external(tmp_path):
    service, repo = locator(
        tmp_path,
        source="C++",
        target="Python",
        sources={
            "include/worker.hh": "struct Worker { int value() { return 1; } };\n",
            "main.cc": "#include <worker.hh>\n#include <vector>\nint run(Worker& w) { return w.value(); }\n",
        },
    )
    result = service.extract_source("sample", [source_key(service, "run", "main.cc")])
    assert [row["name"] for row in result["dependencies"]["external"]] == ["vector"]
    assert any(row["filePath"] == "include/worker.hh" for row in result["dependencies"]["project"])
    imports = service.graph.file_imports(repo / "source_project", "main.cc")["imports"]
    assert [(i["moduleSpecifier"], i["resolution"]["kind"]) for i in imports] == [
        ("worker.hh", "project"),
        ("vector", "external"),
    ]


def test_java_multi_wildcard_uses_upstream_test_identity(tmp_path):
    java_path = "src/test/java/demo/public_tests/WildcardTest.java"
    java_src = (
        "package demo.public_tests;\n"
        "import org.junit.jupiter.api.*;\n"
        "import static org.junit.jupiter.api.Assertions.*;\n"
        "class WildcardTest {\n"
        "    @BeforeEach void init() {}\n"
        "    @Test void check() { assertTrue(true); }\n"
        "}\n"
    )
    service, _ = locator(tmp_path, source="Python", target="Java", public={java_path: java_src})
    analysis = service._test_analysis(service._project("sample"))
    assert len(analysis["cases"]) == 1
    assert analysis["cases"][0]["testIdentity"] == {
        "framework": "junit",
        "role": "case",
        "suite": "demo.public_tests::WildcardTest",
        "name": "check",
        "displayName": "demo.public_tests::WildcardTest.check",
    }
    assert any(
        u["kind"] == "helper" and (u["node"].get("testIdentity") or {}).get("role") == "hook" for u in analysis["units"]
    )


@pytest.mark.parametrize(
    "source,target,files",
    [
        (
            "C#",
            "Java",
            {
                "one/Worker.cs": "class Worker { public int Run() { return 3; } }\n",
                "two/Worker.cs": "class Worker { public int Run() { return 3; } }\n",
            },
        ),
        (
            "Python",
            "Java",
            {
                "one.py": "class Worker:\n    def Run(self): return 3\n",
                "two.py": "class Worker:\n    def Run(self): return 3\n",
            },
        ),
    ],
)
def test_identical_class_text_does_not_resolve_ambiguity(tmp_path, source, target, files):
    service, _ = locator(tmp_path, source, target, sources=files)
    assert all(service.extract_source("sample", [source_key(service, "Run", file)]) for file in files)


def test_package_has_no_parser_dependency():
    root = Path(__file__).resolve().parents[2]
    assert '"tree-sitter' not in (root / "pyproject.toml").read_text()
    for path in (root / "localization").glob("*.py"):
        source = path.read_text(encoding="utf-8")
        assert "import ast" not in source and "from tree_sitter" not in source


def test_package_imports_are_at_module_top():
    root = Path(__file__).resolve().parents[2] / "localization"
    for path in root.glob("*.py"):
        module = ast.parse(path.read_text(encoding="utf-8"))
        imports = [node for node in ast.walk(module) if isinstance(node, (ast.Import, ast.ImportFrom))]
        top_level = list(module.body)
        for statement in module.body:
            if (
                isinstance(statement, ast.If)
                and isinstance(statement.test, ast.Name)
                and statement.test.id == "TYPE_CHECKING"
            ):
                top_level.extend(statement.body)
        assert all(node in top_level for node in imports), path.name


@pytest.mark.parametrize(
    "raw",
    [
        b"\xef\xbb\xbfvalue = 1\n",
        b'# coding: latin-1\nvalue = "caf\xe9"\r\n',
    ],
)
def test_shared_decoder_preserves_source_encoding(raw):
    source = SourceText(raw, python=True)
    assert source.text.encode(source.encoding) == raw


@pytest.mark.parametrize("container", [None, {"name": "App", "filePath": "app.py", "startLine": 1}])
def test_location_uses_native_response_without_content_recovery(monkeypatch, container):
    graph = CodeGraph(load_config()["codegraph"])
    key = {"name": "run", "filePath": "app.py", "startLine": 2}
    response = {
        "key": key,
        "filePath": "app.py",
        "container": container,
        "containers": [] if container is None else [{**container, "kind": "class"}],
    }
    calls = []

    def call(method, root, **parameters):
        calls.append((method, parameters))
        assert method == "getLocation"
        return response

    monkeypatch.setattr(graph, "call", call)
    assert graph.location("example", key) == response
    assert calls == [("getLocation", {"key": key})]


@pytest.mark.parametrize(
    "source,target,files,entry",
    [
        ("Java", "Python", {"App.java": "class App { int run() { return 3; } }\n"}, "run"),
        (
            "C#",
            "Java",
            {
                "Worker.cs": "partial class Worker { public int Run() { return Other(); } }\n",
                "Worker.More.cs": "partial class Worker { int Other() { return 3; } }\n",
            },
            "Run",
        ),
        (
            "C++",
            "Python",
            {
                "worker.h": "class Worker { public: int run(); };\n",
                "worker.cpp": '#include "worker.h"\nint Worker::run() { return 3; }\n',
            },
            "run",
        ),
    ],
)
def test_source_languages_and_cross_file_content(tmp_path, source, target, files, entry):
    service, _ = locator(tmp_path, source, target, sources=files)
    result = service.extract_source(
        "sample", [source_key(service, entry, {"Java": "App.java", "C#": "Worker.cs", "C++": "worker.cpp"}[source])]
    )
    assert result and result["entry_units"]
    included = {row["filePath"] for row in result["entry_units"] + result["dependencies"]["project"]}
    assert set(files) <= included


def test_snapshot_and_two_public_roots(tmp_path):
    service, repo = locator(
        tmp_path,
        public={
            "one/public_tests/test_x.py": "def test_one(): assert True\n",
            "two/public_tests/test_x.py": "def test_two(): assert True\n",
        },
    )
    roots = [repo / "target_project/one/public_tests", repo / "target_project/two/public_tests"]
    analysis = analyze_tests(roots, "Python", service.graph)
    assert len(analysis["cases"]) == 2
    check_snapshot(analysis["snapshot"])
    (roots[0] / "test_x.py").write_text("def test_one(): assert False\n")
    with pytest.raises(ValueError, match="SOURCE_CHANGED"):
        check_snapshot(analysis["snapshot"])


def test_source_ranges_exclude_unrelated_definitions_in_same_file(tmp_path):
    service, _ = locator(
        tmp_path,
        source="Python",
        target="Java",
        sources={
            "app.py": "def helper():\n    return 3\n\ndef run():\n    return helper()\n\n"
            "def unrelated():\n    return 99\n",
        },
    )
    result = service.extract_source("sample", [source_key(service, "run", "app.py")])
    assert result["entry_units"] == [{"filePath": "app.py", "name": "run", "startLine": 4, "endLine": 5}]
    assert [(r["startLine"], r["endLine"]) for r in result["dependencies"]["project"]] == [(1, 2)]


@pytest.mark.xfail(
    strict=True,
    reason="Blocked on upstream codegraph_api issue 7: getCallees should filter synthesizedBy=interface-impl edges",
)
def test_source_file_dependency_candidates_require_references(tmp_path):
    service, _ = locator(
        tmp_path,
        source="Java",
        target="Python",
        sources={
            "Store.java": "interface Store {\n int get();\n}\n",
            "Selected.java": "class Selected implements Store {\n public int get() { return 3; }\n}\n",
            "Unrelated.java": "class Unrelated implements Store {\n public int get() { return 4; }\n}\n",
        },
    )
    result = service.extract_source("sample", [source_key(service, "get", "Selected.java")])
    assert result
    files = {row["filePath"] for row in result["entry_units"] + result["dependencies"]["project"]}
    assert files == {"Selected.java", "Store.java"}


def test_source_dependencies_follow_transitive_units_without_siblings(tmp_path):
    service, _ = locator(
        tmp_path,
        source="Python",
        target="Java",
        sources={
            "app.py": "from helper import build\ndef run():\n    return build()\n",
            "helper.py": "from leaf import value\ndef build():\n    return value()\n\ndef unrelated():\n    return 9\n",
            "leaf.py": "def value():\n    return 3\n",
        },
    )
    result = service.extract_source("sample", [source_key(service, "run", "app.py")])
    assert result
    spans = result["entry_units"] + result["dependencies"]["project"]
    assert {"app.py", "helper.py", "leaf.py"} == {r["filePath"] for r in spans}
    assert not any(r["filePath"] == "helper.py" and r["endLine"] >= 6 for r in spans)


def test_source_partial_classes_preserve_fragments_without_file_siblings(tmp_path):
    service, _ = locator(
        tmp_path,
        source="C#",
        target="Java",
        sources={
            "Worker.cs": "partial class Worker {\n public int Run() { return Other(); }\n}\n"
            "class Unrelated { public int Ignore() { return 99; } }\n",
            "Worker.More.cs": "partial class Worker {\n int Other() { return 3; }\n}\n"
            "class AlsoUnrelated { public int Ignore() { return 99; } }\n",
        },
    )
    result = service.extract_source("sample", [source_key(service, "Run", "Worker.cs")])
    assert result
    assert {(r["filePath"], r["startLine"], r["endLine"]) for r in result["entry_units"]} == {
        ("Worker.cs", 1, 3),
        ("Worker.More.cs", 1, 3),
    }
    assert not any(r["endLine"] > 3 for r in result["dependencies"]["project"])


def test_source_extract_follows_python_variable_reference_and_file_symbols(tmp_path):
    py_svc, py_repo = locator(
        tmp_path / "py",
        source="Python",
        target="Java",
        sources={
            "app.py": "LIMIT = 42\ndef run():\n    return LIMIT\n",
        },
    )
    py_result = py_svc.extract_source("sample", [source_key(py_svc, "run", "app.py")])
    assert any(r["filePath"] == "app.py" and r["startLine"] == 1 for r in py_result["dependencies"]["project"])
    py_root = py_repo / "source_project"
    assert any(
        sym["kind"] == "variable" and sym["key"]["name"] == "LIMIT"
        for sym in py_svc.graph.file_symbols(py_root, "app.py")["symbols"]
    )


@pytest.mark.xfail(
    strict=True,
    reason="Blocked on upstream codegraph_api issue 3: node-cache and getContent should support enum/enum_member symbols",
)
def test_source_extract_follows_cpp_enum_member_reference(tmp_path, monkeypatch):
    cpp_svc, cpp_repo = locator(
        tmp_path / "cpp",
        source="C++",
        target="Python",
        sources={
            "types.hpp": "enum Mode { Fast = 1, Slow = 2 };\n",
            "worker.cpp": '#include "types.hpp"\nint run(Mode m) { return m == Fast ? 1 : 0; }\n',
        },
    )
    run_key = source_key(cpp_svc, "run", "worker.cpp")
    cpp_root = cpp_repo / "source_project"
    assert any(
        imp["resolution"]["kind"] == "project" for imp in cpp_svc.graph.file_imports(cpp_root, "worker.cpp")["imports"]
    )
    symbols = cpp_svc.graph.file_symbols(cpp_root, "types.hpp")["symbols"]
    fast_key = next(sym["key"] for sym in symbols if sym["kind"] == "enum_member" and sym["key"]["name"] == "Fast")
    original_callees = cpp_svc.graph.callees

    def callees_with_enum(root, node):
        res = original_callees(root, node)
        if node["name"] == "run":
            return {**res, "references": [*res["references"], fast_key]}
        return res

    monkeypatch.setattr(cpp_svc.graph, "callees", callees_with_enum)
    cpp_result = cpp_svc.extract_source("sample", [run_key])
    assert any(r["filePath"] == "types.hpp" and r["startLine"] == 1 for r in cpp_result["dependencies"]["project"])


@pytest.mark.xfail(
    strict=True,
    reason="Blocked on upstream codegraph_api issue 3: node-cache and getContent should support enum/union/trait symbols",
)
def test_extract_source_accepts_non_function_enum_and_type_alias_entries(tmp_path):
    service, _ = locator(
        tmp_path,
        source="C++",
        target="Python",
        sources={
            "defs.hpp": "enum Color { RED, BLUE };\nusing IntVal = int;\n",
        },
    )
    extracted = service.extract_source(
        "sample",
        [
            {"name": "Color", "filePath": "defs.hpp", "startLine": 1},
            {"name": "IntVal", "filePath": "defs.hpp", "startLine": 2},
        ],
    )
    names = {row["name"] for row in extracted["entry_units"]}
    assert {"Color", "IntVal"} <= names
