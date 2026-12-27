"""Run regression tests against an isolated CodeGraph server rather than a developer port."""

import json
import os
import shutil
import socket
import subprocess
import tempfile
import time
from pathlib import Path

import pytest

from localization import llm, mapping, prompts
from localization.codegraph import CodeGraph


@pytest.fixture(autouse=True)
def basic_queries_only(monkeypatch):
    """Ensure migrated modules never fall back to the legacy enhanced HTTP endpoints."""
    original = CodeGraph.call

    def checked(self, method, *args, **kwargs):
        assert method not in {"getTestAnalysis", "getSourceUnit"}, method
        return original(self, method, *args, **kwargs)

    monkeypatch.setattr(CodeGraph, "call", checked)


@pytest.fixture(scope="session", autouse=True)
def upstream_service():
    root = Path(__file__).resolve().parents[2]
    candidates = sorted((root / ".runtime").glob("node-*/bin/node"))
    node = str(candidates[-1]) if candidates else shutil.which("node")
    if not node:
        pytest.fail("CodeGraph regression tests require Node.js 24 and installed codegraph_api dependencies")
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    original = CodeGraph.__init__
    configured_dir = os.environ.get("CODEGRAPH_API_DIR")
    if configured_dir:
        api_dir = Path(configured_dir).expanduser().resolve()
    elif (root.parent / "codegraph_api" / "src" / "server.js").is_file():
        api_dir = root.parent / "codegraph_api"
    else:
        api_dir = root / "codegraph_api"
    with (
        tempfile.TemporaryDirectory(prefix="codegraph-upstream-tests-") as temporary,
        (Path(temporary) / "http.log").open("w") as log,
    ):
        process = subprocess.Popen(
            [node, "src/server.js"],
            cwd=api_dir,
            stdin=subprocess.DEVNULL,
            stdout=log,
            stderr=subprocess.STDOUT,
            env={**os.environ, "HOST": "127.0.0.1", "PORT": str(port)},
        )
        try:
            for _ in range(100):
                if process.poll() is not None:
                    pytest.fail("Test CodeGraph service failed to start: " + (Path(temporary) / "http.log").read_text())
                with socket.socket() as probe:
                    if probe.connect_ex(("127.0.0.1", port)) == 0:
                        break
                time.sleep(0.1)
            else:
                pytest.fail("Test CodeGraph service did not become ready in time")

            def configured(instance, config):
                original(instance, {**config, "base_url": f"http://127.0.0.1:{port}"})

            CodeGraph.__init__ = configured
            yield
        finally:
            CodeGraph.__init__ = original
            process.terminate()
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=5)


@pytest.fixture(autouse=True)
def no_live_llm(monkeypatch):
    def respond(messages):
        payload = json.loads(messages[1]["content"])
        if messages[0]["content"] == prompts.PURE_PLAN_PROMPT:
            return {
                "content": json.dumps({"1": [case["number"] for case in payload["cases"]]}),
                "finish_reason": "stop",
            }
        if messages[0]["content"] == prompts.RANGE_ASSEMBLY_PROMPT:
            return {"content": {file["filePath"]: [[1, len(file["source"].splitlines())]] for file in payload["files"]}}
        raise AssertionError("Live LLM calls are forbidden in regression tests")

    monkeypatch.setattr(llm, "_call_model", respond)


@pytest.fixture
def confirmed_mapping(monkeypatch):
    """Stub mapping verification in shared-analysis tests; dedicated tests cover real review branches."""

    def first(case, context, candidates, records, source_language, target_language, evidence):
        return [{k: candidates[0][k] for k in ("name", "filePath", "startLine")}]

    monkeypatch.setattr(mapping, "verify_candidates", first)
    monkeypatch.setattr(mapping, "verify_source_tests", lambda case, context, shortlist, *args: shortlist[:1])
