"""Import restoration and compiler-directive constraints for line-range assembly."""

import pytest
from test_upstream_only import locator

from localization import assembly

SOURCE = (
    "from app import BasicService, AdvancedService\n\n"
    "def test_basic():\n    assert BasicService().ready()\n\n"
    "def test_advanced():\n    assert AdvancedService().ready()\n"
)


def stages(tmp_path, source=SOURCE):
    service, repo = locator(
        tmp_path,
        public={"public_tests/test_app.py": source},
        sources={"App.java": "class App { int add() { return 1; } }\n"},
    )
    analysis = service._test_analysis(service._project("sample"))
    batches = {i: [row["case"]] for i, row in enumerate(analysis["cases"], 1)}
    return service, repo, analysis, batches


def test_multiline_compiler_directive_is_preserved(tmp_path):
    directive = "from __future__ import (\n    annotations,\n)\n"
    file = "public_tests/test_app.py"
    service, _, analysis, batches = stages(tmp_path, directive + SOURCE)
    stage = assembly.prepare_round(batches, 1, {}, analysis, service.graph)
    files = assembly.render_ranges({file: [[4, 7]]}, analysis, stage["constraints"]["fixed_lines"])
    assert directive in files[file]
    assembly._validate_files(files, stage["constraints"], analysis, service.graph)


def test_render_ranges_rejects_flat_pair_and_preserves_rust_grouped_use(tmp_path):
    rust_source = (
        "use std::collections::{HashMap, HashSet};\n"
        "pub use crate::goto;\n"
        "use std::fmt::Debug;\n\n"
        "#[test]\n"
        "fn test_first() {\n"
        "    let _m: HashMap<i32, i32> = HashMap::new();\n"
        "    let _ = goto::run();\n"
        "}\n"
        "#[test]\n"
        "fn test_second() { let _ = std::any::TypeId::of::<()>(); }\n"
    )
    service, _ = locator(
        tmp_path,
        source="Python",
        target="Rust",
        public={
            "tests/public_tests/test_goto.rs": rust_source,
        },
    )
    analysis = service._test_analysis(service._project("sample"))
    first_case = next(row["case"] for row in analysis["cases"] if row["case"]["name"] == "test_first")
    second_case = next(row["case"] for row in analysis["cases"] if row["case"]["name"] == "test_second")
    batches = {1: [first_case], 2: [second_case]}
    stage = assembly.prepare_round(batches, 1, {}, analysis, service.graph)
    with pytest.raises(ValueError, match=r"\[startLine, endLine\]"):
        assembly.render_ranges(
            {"tests/public_tests/test_goto.rs": [5, 9]}, analysis, stage["constraints"]["fixed_lines"]
        )
    files = assembly.render_ranges(
        {"tests/public_tests/test_goto.rs": [[5, 9]]}, analysis, stage["constraints"]["fixed_lines"]
    )
    rendered = files["tests/public_tests/test_goto.rs"]
    assert "use std::collections::{HashMap, HashSet};" in rendered
    assert "pub use crate::goto;" in rendered
    assert "use std::fmt::Debug;" not in rendered
    assembly._validate_files(files, stage["constraints"], analysis, service.graph)


def test_prepare_round_keeps_full_file_without_future_cases_and_preserves_java_wildcard_imports(tmp_path):
    java_single = (
        "package com.scrapinghub.adblockparser.public_tests;\n"
        "import com.scrapinghub.adblockparser.*;\n"
        "import org.junit.jupiter.api.Test;\n"
        "import static org.junit.jupiter.api.Assertions.*;\n"
        "public class TestPublicApi {\n"
        '    @Test public void testOne() { assertNotNull(new AdblockRule("/a")); }\n'
        "}\n"
    )
    service, _ = locator(
        tmp_path,
        source="Python",
        target="Java",
        public={
            "src/test/java/com/scrapinghub/adblockparser/public_tests/TestPublicApi.java": java_single,
        },
    )
    analysis = service._test_analysis(service._project("sample"))
    batches = {1: [analysis["cases"][0]["case"]]}
    stage = assembly.prepare_round(batches, 1, {}, analysis, service.graph)
    files = assembly.render_ranges({}, analysis, stage["constraints"]["fixed_lines"])
    path = "src/test/java/com/scrapinghub/adblockparser/public_tests/TestPublicApi.java"
    assert files[path] == java_single

    java_split = java_single.replace(
        "}\n",
        "    @Test public void testTwo() { assertTrue(true); }\n}\n",
    )
    service2, _ = locator(tmp_path / "split", source="Python", target="Java", public={path: java_split})
    analysis2 = service2._test_analysis(service2._project("sample"))
    by_name = {row["case"]["name"]: row["case"] for row in analysis2["cases"]}
    batches2 = {1: [by_name["testOne"]], 2: [by_name["testTwo"]]}
    stage2 = assembly.prepare_round(batches2, 1, {}, analysis2, service2.graph)
    files2 = assembly.render_ranges({}, analysis2, stage2["constraints"]["fixed_lines"])
    assert "import com.scrapinghub.adblockparser.*;" in files2[path]
    assert "import static org.junit.jupiter.api.Assertions.*;" in files2[path]


JAVA_NESTED = (
    "package com.example.demo.public_tests;\n"
    "import com.example.demo.operators.BaseType;\n"
    "import org.junit.jupiter.api.Test;\n"
    "import static org.junit.jupiter.api.Assertions.*;\n"
    "public class PublicOperatorsClassTest {\n"
    "    public static class DummyBaseType extends BaseType {}\n"
    "    @Test public void testFirst() { assertEquals(0, DummyBaseType.getAllOperators().size()); }\n"
    "    @Test public void testSecond() { assertEquals(0, DummyBaseType.getAllOperators().size()); }\n"
    "}\n"
)


def test_nested_declaration_referenced_by_retained_case_is_restored(tmp_path):
    """Restore same-file nested type declarations and their imports when referenced by kept code."""
    path = "src/test/java/com/example/demo/public_tests/PublicOperatorsClassTest.java"
    service, _ = locator(tmp_path, source="Python", target="Java", public={path: JAVA_NESTED})
    analysis = service._test_analysis(service._project("sample"))
    by_name = {row["case"]["name"]: row["case"] for row in analysis["cases"]}
    batches = {1: [by_name["testFirst"]], 2: [by_name["testSecond"]]}
    stage = assembly.prepare_round(batches, 1, {}, analysis, service.graph)
    files = assembly.render_ranges(
        {},
        analysis,
        stage["constraints"]["fixed_lines"],
        declarations=stage["file_declarations"],
        blocked_lines=stage["blocked_lines"],
    )
    rendered = files[path]
    assert "public static class DummyBaseType extends BaseType {}" in rendered
    assert "import com.example.demo.operators.BaseType;" in rendered
    assert "testSecond" not in rendered
    assembly._validate_files(files, stage["constraints"], analysis, service.graph)


def test_unreferenced_nested_declaration_is_not_restored(tmp_path):
    """Do not pull in unreferenced same-file declarations."""
    java = (
        "package com.example.demo.public_tests;\n"
        "import org.junit.jupiter.api.Test;\n"
        "import static org.junit.jupiter.api.Assertions.*;\n"
        "public class PublicDemoTest {\n"
        "    public static class Unused {}\n"
        "    @Test public void testFirst() { assertTrue(true); }\n"
        "    @Test public void testSecond() { assertTrue(true); }\n"
        "}\n"
    )
    path = "src/test/java/com/example/demo/public_tests/PublicDemoTest.java"
    service, _ = locator(tmp_path, source="Python", target="Java", public={path: java})
    analysis = service._test_analysis(service._project("sample"))
    by_name = {row["case"]["name"]: row["case"] for row in analysis["cases"]}
    batches = {1: [by_name["testFirst"]], 2: [by_name["testSecond"]]}
    stage = assembly.prepare_round(batches, 1, {}, analysis, service.graph)
    files = assembly.render_ranges({}, analysis, stage["constraints"]["fixed_lines"])
    assert "Unused" not in files[path]
    assembly._validate_files(files, stage["constraints"], analysis, service.graph)


def test_python_multiline_import_missing_from_selection_is_reconstructed(tmp_path):
    """Reconstruct referenced names from omitted multi-line imports without pulling unused symbols."""
    source = (
        "from __future__ import annotations\n"
        "from src.gpu_burn_drv import (\n"
        "    CUDA_SUCCESS,\n"
        "    checkError,\n"
        "    UNUSED_FUTURE_SYMBOL,\n"
        ")\n\n"
        "def test_first():\n"
        "    assert checkError(0) is None\n\n"
        "def test_second():\n"
        "    assert UNUSED_FUTURE_SYMBOL == 1\n"
    )
    service, _, analysis, batches = stages(tmp_path, source=source)
    stage = assembly.prepare_round(batches, 1, {}, analysis, service.graph)
    files = assembly.render_ranges(
        {"public_tests/test_app.py": [[8, 9]]}, analysis, stage["constraints"]["fixed_lines"]
    )
    rendered = files["public_tests/test_app.py"]
    assert "from __future__ import annotations" in rendered
    assert "from src.gpu_burn_drv import checkError" in rendered
    assert "UNUSED_FUTURE_SYMBOL" not in rendered
    assert "CUDA_SUCCESS" not in rendered
    assembly._validate_files(files, stage["constraints"], analysis, service.graph)


def test_python_multiline_import_partial_selection_does_not_leave_half_block(tmp_path):
    """Reconstruct a partially selected multi-line import cleanly without syntax errors."""
    source = (
        "from src.gpu_burn_drv import (\n"
        "    CUDA_SUCCESS,\n"
        "    checkError,\n"
        "    UNUSED_FUTURE_SYMBOL,\n"
        ")\n\n"
        "def test_first():\n"
        "    assert checkError(0) is None\n\n"
        "def test_second():\n"
        "    assert UNUSED_FUTURE_SYMBOL == 1\n"
    )
    service, _, analysis, batches = stages(tmp_path, source=source)
    stage = assembly.prepare_round(batches, 1, {}, analysis, service.graph)
    # Deliberately select middle lines (2..3) of a multi-line import to simulate a partial slice.
    files = assembly.render_ranges(
        {"public_tests/test_app.py": [[2, 3], [7, 8]]}, analysis, stage["constraints"]["fixed_lines"]
    )
    rendered = files["public_tests/test_app.py"]
    assert "from src.gpu_burn_drv import checkError" in rendered
    assert "(" not in rendered.split("def test_first", 1)[0]
    assembly._validate_files(files, stage["constraints"], analysis, service.graph)


@pytest.mark.xfail(
    strict=True, reason="Blocked on upstream codegraph_api issue 2: unaliased import pkg.sub reports wrong localName"
)
def test_python_dotted_import_preserved_without_spurious_alias(tmp_path):
    """Unaliased dotted import pkg.sub must not be rewritten as import pkg.sub as pkg."""
    source = (
        "import pkg.sub\n"
        "import unused_mod\n\n"
        "def test_first():\n"
        "    assert pkg.sub.run() == 1\n\n"
        "def test_second():\n"
        "    assert unused_mod.val() == 2\n"
    )
    service, _, analysis, batches = stages(tmp_path, source=source)
    stage = assembly.prepare_round(batches, 1, {}, analysis, service.graph)
    files = assembly.render_ranges(
        {"public_tests/test_app.py": [[1, 2], [4, 5]]}, analysis, stage["constraints"]["fixed_lines"]
    )
    rendered = files["public_tests/test_app.py"]
    assert "import pkg.sub\n" in rendered
    assert " as pkg" not in rendered
    assert "unused_mod" not in rendered
    assembly._validate_files(files, stage["constraints"], analysis, service.graph)
