"""Unit tests for unified LLM transport retries, feedback retries, and usage tracking."""

import io
import json
import urllib.error

import pytest

from localization import llm

REAL_CALL_MODEL = llm._call_model


def test_call_model_retries_transient_errors_and_fails_fast_on_400(monkeypatch):
    monkeypatch.setenv("LLM_API_KEY", "test-key")
    monkeypatch.setenv("LLM_MODEL", "test-model")
    monkeypatch.setenv("LLM_BASE_URL", "https://example.invalid/v1")
    monkeypatch.setattr(llm.time, "sleep", lambda _: None)

    attempts = 0

    class FakeResp:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def read(self):
            return json.dumps({"choices": [{"message": {"content": '{"ok": true}'}, "finish_reason": "stop"}]}).encode(
                "utf-8"
            )

    def fake_urlopen(req, timeout=None):
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise urllib.error.URLError("temporary network reset")
        if attempts == 2:
            raise urllib.error.HTTPError(req.full_url, 503, "Service Unavailable", {}, io.BytesIO(b"busy"))
        return FakeResp()

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
    reply = REAL_CALL_MODEL([{"role": "user", "content": "hi"}])
    assert attempts == 3
    assert reply == {"content": '{"ok": true}', "finish_reason": "stop", "usage": None}

    bad_attempts = 0

    def fake_400(req, timeout=None):
        nonlocal bad_attempts
        bad_attempts += 1
        raise urllib.error.HTTPError(req.full_url, 400, "Bad Request", {}, io.BytesIO(b"invalid prompt"))

    monkeypatch.setattr(urllib.request, "urlopen", fake_400)
    with pytest.raises(OSError, match="400"):
        REAL_CALL_MODEL([{"role": "user", "content": "hi"}])
    assert bad_attempts == 1


def test_request_with_feedback_retries_and_skips_length_truncation():
    calls = []
    replies = iter(
        [
            {"content": '{"bad": [1, }', "finish_reason": "stop"},
            {"content": '{"value": -1}', "finish_reason": "stop"},
            {"content": '{"value": 42}', "finish_reason": "stop"},
        ]
    )

    def send(messages):
        calls.append(messages)
        return next(replies)

    def validate(reply):
        data = llm.json_response(reply)
        if data.get("value", 0) <= 0:
            raise llm.FeedbackError("value must be greater than 0")
        return data["value"]

    result, _ = llm.request_with_feedback(
        [{"role": "user", "content": "return json"}],
        validate,
        "unit_test",
        send=send,
    )
    assert result == 42
    assert len(calls) == 3
    assert "Invalid JSON syntax" in calls[1][-1]["content"]
    assert "value must be greater than 0" in calls[2][-1]["content"]

    trunc_calls = []

    def send_trunc(messages):
        trunc_calls.append(messages)
        return {"content": '{"value":', "finish_reason": "length"}

    with pytest.raises(ValueError, match="did not finish cleanly"):
        llm.request_with_feedback(
            [{"role": "user", "content": "return json"}],
            validate,
            "unit_test",
            send=send_trunc,
        )
    assert len(trunc_calls) == 1


def test_json_response_escape_hint_helps_repair_unescaped_quotes():
    calls = []
    replies = iter(
        [
            {
                "content": '{"files": {"src/lib.rs": "let s = "hello";"}, "missing": [], "implemented": []}',
                "finish_reason": "stop",
            },
            {
                "content": '{"files": {"src/lib.rs": "let s = \\"hello\\";"}, "missing": [], "implemented": []}',
                "finish_reason": "stop",
            },
        ]
    )

    def send(messages):
        calls.append(messages)
        return next(replies)

    parsed, _ = llm.request_with_feedback(
        [{"role": "user", "content": "return json"}],
        lambda reply: llm.json_response(reply),
        "escape_hint_test",
        send=send,
    )
    assert parsed["files"]["src/lib.rs"] == 'let s = "hello";'
    assert len(calls) == 2
    assert '"' in calls[1][-1]["content"]
    assert "\\" in calls[1][-1]["content"]


def test_load_model_settings_and_call_model_optional_sampling_params(tmp_path, monkeypatch):
    env_file = tmp_path / ".env"
    env_file.write_text(
        "LLM_ENDPOINT=http://127.0.0.1:8001/v1/chat/completions\n"
        "LLM_MODEL=test-model\n"
        "LLM_API_KEY=test-key\n"
        "LLM_TIMEOUT_SECONDS=30\n"
        "LLM_TEMPERATURE=0\n"
        "LLM_MAX_OUTPUT_TOKENS=1024\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(llm, "ENV_FILE", env_file)
    for var in ("LLM_TOP_P", "LLM_PRESENCE_PENALTY", "LLM_THINKING"):
        monkeypatch.delenv(var, raising=False)

    sent_payloads = []

    class FakeResp:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def read(self):
            return json.dumps({"choices": [{"message": {"content": '{"ok": true}'}, "finish_reason": "stop"}]}).encode(
                "utf-8"
            )

    def fake_urlopen(req, timeout=None):
        sent_payloads.append(json.loads(req.data.decode("utf-8")))
        return FakeResp()

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)

    # 1. Omit top_p / presence_penalty when unset
    settings = llm.load_model_settings(env_file)
    assert settings["top_p"] is None and settings["presence_penalty"] is None
    REAL_CALL_MODEL([{"role": "user", "content": "hi"}])
    assert "top_p" not in sent_payloads[-1]
    assert "presence_penalty" not in sent_payloads[-1]

    # 2. Forward parsed float values when set
    monkeypatch.setenv("LLM_TOP_P", "0.8")
    monkeypatch.setenv("LLM_PRESENCE_PENALTY", "1.2")
    settings = llm.load_model_settings(env_file)
    assert settings["top_p"] == 0.8 and settings["presence_penalty"] == 1.2
    REAL_CALL_MODEL([{"role": "user", "content": "hi"}])
    assert sent_payloads[-1]["top_p"] == 0.8
    assert sent_payloads[-1]["presence_penalty"] == 1.2

    # 3. Raise ValueError for out-of-range values
    for bad_top_p in ("0", "1.5"):
        monkeypatch.setenv("LLM_TOP_P", bad_top_p)
        with pytest.raises(ValueError, match="LLM_TOP_P"):
            llm.load_model_settings(env_file)
    monkeypatch.setenv("LLM_TOP_P", "0.8")
    monkeypatch.setenv("LLM_PRESENCE_PENALTY", "3")
    with pytest.raises(ValueError, match="LLM_PRESENCE_PENALTY"):
        llm.load_model_settings(env_file)


def test_usage_scope_tracks_nested_stages_and_omits_raw_reply_from_logs(caplog):
    """Nested usage_scope() aggregates calls/tokens/latency by stage without dumping raw replies to logs."""
    import logging

    sentinel = "SECRET_RAW_CODE_PAYLOAD_SHOULD_NOT_BE_LOGGED"
    replies = iter(
        [
            {
                "content": f"not-json {sentinel}",
                "finish_reason": "stop",
                "usage": {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15},
            },
            {"content": '{"ok": true}', "finish_reason": "stop", "usage": None},
        ]
    )
    caplog.set_level(logging.INFO, logger="localization.llm")
    with llm.usage_scope() as outer, llm.usage_scope() as inner:
        result, _ = llm.request_with_feedback(
            [{"role": "user", "content": "go"}],
            llm.json_response,
            "assembly_round_1",
            max_retries=1,
            send=lambda _msgs: next(replies),
        )
    assert result == {"ok": True}
    for tracker in (outer, inner):
        snap = tracker.snapshot()
        assert snap["calls"] == 2
        assert snap["prompt_tokens"] == 10
        assert snap["completion_tokens"] == 5
        assert snap["total_tokens"] == 15
        assert snap["elapsed_seconds"] >= 0.0
        assert snap["by_stage"]["assembly"]["calls"] == 2
    assert sentinel not in caplog.text
    assert "Feedback retry 1 succeeded" in caplog.text
