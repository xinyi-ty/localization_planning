from pathlib import Path

from test_upstream_only import locator, source_key

from localization.codegraph import index_identity, symbol_key
from localization.mapping import source_business_calls, source_tests


def test_decorator_and_constructor_stay_review_evidence(tmp_path):
    service, _ = locator(
        tmp_path,
        source="Python",
        target="Rust",
        sources={
            "timer.py": "class Timer:\n    def __call__(self,fn): return fn\n",
            "tests/test_timer.py": "from timer import Timer\n@Timer()\ndef wrapped(): pass\ndef test_timer():\n    wrapped()\n",
        },
    )
    project = service._project("sample")
    inventory = service._source_analysis(project)
    root = Path(inventory["root"])
    records = {index_identity(row["key"]): row for row in inventory["functions"]}
    tests = source_tests(inventory)
    candidates, evidence = source_business_calls(
        tests[0], service.graph, root, service.source, records, {row["key"]["filePath"] for row in tests}
    )
    assert candidates == []
    assert ("decorates", "Timer") in {(row["kind"], row["target"]["name"]) for row in evidence}


def test_type_context_keeps_confirmed_bindings_and_initializers(tmp_path):
    service, repo = locator(
        tmp_path,
        source="Python",
        target="Rust",
        sources={
            "bindings.py": 'class Base: pass\nclass Meta(type): pass\nWorkflow=Meta("Workflow",(Base,),{})\n',
            "fields.py": "class Field: pass\nclass Irrelevant: pass\n",
            "app.py": "import bindings\nfrom fields import Field\n"
            "class Local(bindings.Workflow): pass\n"
            "class Holder:\n    field = Field()\n    workflow = Local()\n"
            "    def run(self): return self.field\n",
        },
    )
    function = source_key(service, "run", "app.py")
    result = service.extract_source("sample", [symbol_key(function)])
    assert result["entry_units"][0]["name"] == "Holder"
    rows = result["entry_units"] + result["dependencies"]["project"]
    root = repo / "source_project"
    text = "\n".join(
        "\n".join((root / row["filePath"]).read_text().splitlines()[row["startLine"] - 1 : row["endLine"]])
        for row in rows
    )
    assert all(item in text for item in ("class Meta", "class Base", "Workflow=Meta", "class Field"))
    assert "class Irrelevant" not in text


def test_cpp_resolver_keeps_same_line_symbol_id(tmp_path):
    service, repo = locator(
        tmp_path,
        source="C++",
        target="Python",
        sources={
            "worker.hh": "class Worker { public: Worker(); };\n",
            "worker.cc": '#include "worker.hh"\nWorker::Worker() {}\n',
        },
    )
    root = repo / "source_project"
    inventory = service._source_analysis(service._project("sample"))
    declaration = next(row for row in inventory["functions"] if row["key"]["filePath"] == "worker.hh")
    assert declaration["key"]["symbolId"] == declaration["node"]["id"]
    owner = service.graph.location(root, declaration["key"])["container"]
    assert owner["symbolId"] != declaration["key"]["symbolId"]
    assert service.graph.content(root, node=owner)["node"]["kind"] == "class"
    assert service.extract_source("sample", [symbol_key(declaration["key"])])["entry_units"]


def test_instantiates_resolves_direct_and_inherited_constructors_and_skips_test_classes(tmp_path):
    service, _ = locator(
        tmp_path,
        source="Python",
        target="Java",
        sources={
            "models.py": (
                "class Base:\n    def __init__(self, name): self.name = name\n"
                "class Child(Base):\n    pass\n"
                "class Rule:\n    def __init__(self, text): self.text = text\n"
            ),
            "tests/test_models.py": (
                "from models import Child, Rule\n"
                "def test_instantiation():\n"
                "    class Dummy:\n        def __init__(self): pass\n"
                "    _ = Dummy()\n"
                '    _ = Rule("adv")\n'
                '    _ = Child("ok")\n'
            ),
        },
    )
    project = service._project("sample")
    inventory = service._source_analysis(project)
    root = Path(inventory["root"])
    records = {index_identity(row["key"]): row for row in inventory["functions"]}
    tests = source_tests(inventory)
    candidates, evidence = source_business_calls(
        tests[0],
        service.graph,
        root,
        service.source,
        records,
        {row["key"]["filePath"] for row in tests},
    )
    qualified = {row["node"].get("qualifiedName") for row in candidates}
    assert "Rule::__init__" in qualified
    assert "Base::__init__" in qualified
    assert all("Dummy" not in (name or "") for name in qualified)
    assert ("base_member", "Child", "Base") in {
        (row["kind"], row["source"]["name"], row["target"]["name"]) for row in evidence
    }
