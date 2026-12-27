"""Shared model configuration, HTTP client, usage tracking, and feedback retries."""

import json
import logging
import math
import os
import re
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from pathlib import Path
from typing import TypeVar
from urllib import request
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit, urlunsplit

from dotenv import dotenv_values

T = TypeVar("T")
logger = logging.getLogger(__name__)
ENV_FILE = Path(__file__).resolve().parent.parent / ".env"

TRANSPORT_MAX_RETRIES = 2
TRANSPORT_BACKOFF_SECONDS = (1.0, 2.0)
TRANSIENT_HTTP_STATUS = frozenset({429, 500, 502, 503, 504})
DEFAULT_FEEDBACK_RETRIES = 2
FEEDBACK_REPLY_LIMIT = 1200


def _stage_bucket(stage: str) -> str:
    return stage.split(":", 1)[0].split("_", 1)[0].split(" ", 1)[0] or "unknown"


@dataclass
class LLMUsageTracker:
    """Aggregates LLM call counts, token usage, and latency within a usage scope."""

    calls: int = 0
    prompt_tokens: int = 0
    completion_tokens: int = 0
    total_tokens: int = 0
    elapsed_seconds: float = 0.0
    by_stage: dict[str, dict[str, int | float]] = field(default_factory=dict)

    def record(self, stage: str, usage: dict | None, elapsed: float) -> None:
        prompt = int(usage.get("prompt_tokens") or 0) if isinstance(usage, dict) else 0
        completion = int(usage.get("completion_tokens") or 0) if isinstance(usage, dict) else 0
        total = int(usage.get("total_tokens") or (prompt + completion)) if isinstance(usage, dict) else 0
        self.calls += 1
        self.prompt_tokens += prompt
        self.completion_tokens += completion
        self.total_tokens += total
        self.elapsed_seconds += elapsed
        bucket = _stage_bucket(stage)
        entry = self.by_stage.setdefault(
            bucket,
            {
                "calls": 0,
                "prompt_tokens": 0,
                "completion_tokens": 0,
                "total_tokens": 0,
                "elapsed_seconds": 0.0,
            },
        )
        entry["calls"] += 1
        entry["prompt_tokens"] += prompt
        entry["completion_tokens"] += completion
        entry["total_tokens"] += total
        entry["elapsed_seconds"] += elapsed

    def snapshot(self) -> dict:
        return {
            "calls": self.calls,
            "prompt_tokens": self.prompt_tokens,
            "completion_tokens": self.completion_tokens,
            "total_tokens": self.total_tokens,
            "elapsed_seconds": round(self.elapsed_seconds, 3),
            "by_stage": {
                name: {
                    "calls": entry["calls"],
                    "prompt_tokens": entry["prompt_tokens"],
                    "completion_tokens": entry["completion_tokens"],
                    "total_tokens": entry["total_tokens"],
                    "elapsed_seconds": round(entry["elapsed_seconds"], 3),
                }
                for name, entry in self.by_stage.items()
            },
        }


_usage_trackers: ContextVar[tuple[LLMUsageTracker, ...]] = ContextVar(
    "localization_llm_usage",
    default=(),
)


@contextmanager
def usage_scope() -> Iterator[LLMUsageTracker]:
    """Collect LLM usage across nested scopes without double counting."""
    tracker = LLMUsageTracker()
    token = _usage_trackers.set((*_usage_trackers.get(), tracker))
    try:
        yield tracker
    finally:
        _usage_trackers.reset(token)


def _response_meta(response: dict | None) -> str:
    if not isinstance(response, dict):
        return f"type={type(response).__name__}"
    content = response.get("content")
    chars = len(content) if isinstance(content, str) else len(json.dumps(content, ensure_ascii=False))
    return f"chars={chars} finish_reason={response.get('finish_reason')}"


def load_model_settings(env_file: str | Path | None = None) -> dict:
    """Load LLM settings from .env at project root; process environment takes precedence."""
    values = {**dotenv_values(env_file or ENV_FILE, encoding="utf-8-sig", interpolate=False), **os.environ}
    required = (
        "LLM_ENDPOINT",
        "LLM_MODEL",
        "LLM_API_KEY",
        "LLM_TIMEOUT_SECONDS",
        "LLM_TEMPERATURE",
        "LLM_MAX_OUTPUT_TOKENS",
    )
    missing = [name for name in required if not isinstance(values.get(name), str) or not values[name].strip()]
    if missing:
        raise ValueError("Missing required .env settings: " + ", ".join(missing))
    endpoint, model, key = (values[n] for n in required[:3])
    url = urlsplit(endpoint)
    if url.scheme not in {"http", "https"} or not url.netloc:
        raise ValueError("LLM_ENDPOINT must be a complete HTTP(S) URL")
    if url.path.rstrip("/") in {"", "/v1"}:
        endpoint = urlunsplit(url._replace(path=url.path.rstrip("/") + "/chat/completions"))
    timeout = float(values["LLM_TIMEOUT_SECONDS"])
    temperature = float(values["LLM_TEMPERATURE"])
    max_tokens = int(values["LLM_MAX_OUTPUT_TOKENS"])
    if (
        not math.isfinite(timeout)
        or timeout <= 0
        or not math.isfinite(temperature)
        or not 0 <= temperature <= 2
        or max_tokens <= 0
    ):
        raise ValueError("Invalid LLM timeout, temperature, or max_tokens setting")
    raw_top_p = values.get("LLM_TOP_P")
    top_p = float(raw_top_p) if isinstance(raw_top_p, str) and raw_top_p.strip() else None
    if top_p is not None and (not math.isfinite(top_p) or not 0 < top_p <= 1):
        raise ValueError("LLM_TOP_P must be in (0, 1]")
    raw_pp = values.get("LLM_PRESENCE_PENALTY")
    presence_penalty = float(raw_pp) if isinstance(raw_pp, str) and raw_pp.strip() else None
    if presence_penalty is not None and (not math.isfinite(presence_penalty) or not -2 <= presence_penalty <= 2):
        raise ValueError("LLM_PRESENCE_PENALTY must be in [-2, 2]")
    thinking = values.get("LLM_THINKING")
    if thinking and thinking not in {"enabled", "disabled"}:
        raise ValueError("LLM_THINKING only supports enabled or disabled")
    return {
        "endpoint": endpoint,
        "model": model,
        "key": key,
        "timeout": timeout,
        "temperature": temperature,
        "max_tokens": max_tokens,
        "thinking": thinking,
        "top_p": top_p,
        "presence_penalty": presence_penalty,
    }


def _call_model(messages):
    """Call the configured LLM endpoint with bounded backoff for transient errors."""
    settings = load_model_settings()
    payload = {
        "model": settings["model"],
        "messages": messages,
        "temperature": settings["temperature"],
        "max_tokens": settings["max_tokens"],
    }
    if settings["top_p"] is not None:
        payload["top_p"] = settings["top_p"]
    if settings["presence_penalty"] is not None:
        payload["presence_penalty"] = settings["presence_penalty"]
    if settings["thinking"]:
        payload["thinking"] = {"type": settings["thinking"]}
    body = json.dumps(payload).encode()
    for attempt in range(TRANSPORT_MAX_RETRIES + 1):
        req = request.Request(
            settings["endpoint"],
            data=body,
            method="POST",
            headers={"Content-Type": "application/json", "Authorization": "Bearer " + settings["key"]},
        )
        try:
            with request.urlopen(req, timeout=settings["timeout"]) as response:
                try:
                    raw = json.load(response)
                except (ValueError, UnicodeError) as exc:
                    raise OSError("Model endpoint did not return valid JSON") from exc
            break
        except HTTPError as exc:
            if exc.code not in TRANSIENT_HTTP_STATUS or attempt >= TRANSPORT_MAX_RETRIES:
                raise
            delay = TRANSPORT_BACKOFF_SECONDS[attempt]
            logger.warning(
                "Transient HTTP %s from model endpoint; retrying in %.1fs (attempt %d)", exc.code, delay, attempt + 1
            )
            time.sleep(delay)
        except (URLError, TimeoutError) as exc:
            if attempt >= TRANSPORT_MAX_RETRIES:
                raise
            delay = TRANSPORT_BACKOFF_SECONDS[attempt]
            logger.warning(
                "Transport error calling model endpoint (%s); retrying in %.1fs (attempt %d)", exc, delay, attempt + 1
            )
            time.sleep(delay)

    choices = raw.get("choices") if isinstance(raw, dict) else None
    if not isinstance(choices, list) or not choices or not isinstance(choices[0], dict):
        raise OSError("Model response is missing choices")
    message = choices[0].get("message")
    if not isinstance(message, dict) or not isinstance(message.get("content"), str):
        raise OSError("Model response is missing text content")
    return {"content": message["content"], "finish_reason": choices[0].get("finish_reason"), "usage": raw.get("usage")}


class FeedbackError(ValueError):
    """Model completed output but failed format or stage validation and may be retried."""


class ReplyFormatError(FeedbackError):
    """Model completed output but violated the required reply format."""


def _json_object(pairs):
    """Reject duplicate JSON keys so later values cannot silently overwrite earlier ones."""
    result = {}
    for key, value in pairs:
        if key in result:
            raise ReplyFormatError(f"Model JSON contains duplicate key: {key!r}")
        result[key] = value
    return result


def json_response(response: dict, *, expected: type[dict] | type[list] = dict) -> dict | list:
    """Accept raw JSON or a single fenced json code block wrapping the entire reply."""
    if not isinstance(response, dict) or "content" not in response:
        raise ValueError("Model response is missing content")
    if response.get("finish_reason") not in (None, "stop"):
        raise ValueError(f"Model output did not finish cleanly: {response['finish_reason']}")
    content = response["content"]
    if isinstance(content, str):
        fenced = re.fullmatch(
            r"```json[ \t]*\r?\n(.*?)\r?\n[ \t]*```", content.strip(), flags=re.DOTALL | re.IGNORECASE
        )
        raw_text = fenced[1] if fenced else content
        try:
            content = json.loads(raw_text, object_pairs_hook=_json_object)
        except json.JSONDecodeError as exc:
            snippet = raw_text[max(0, exc.pos - 40) : exc.pos + 40].replace("\n", "\\n")
            raise ReplyFormatError(
                f"Invalid JSON syntax: {exc}; near: {snippet!r} "
                '(escape double quotes and backslashes inside strings as \\" and \\\\)'
            ) from exc
    if not isinstance(content, expected):
        expected_label = "object" if expected is dict else "array"
        raise ReplyFormatError(f"Model must return a JSON {expected_label}")
    return content


def _default_feedback_messages(
    messages: list[dict[str, str]],
    response: dict,
    exc: FeedbackError,
    attempt: int,
) -> list[dict[str, str]]:
    """Build a uniform feedback prompt containing a truncated preview and exact error."""
    notes = getattr(exc, "__notes__", ())
    detail = "\n".join([str(exc), *notes]) if notes else str(exc)
    raw = response.get("content")
    preview = raw if isinstance(raw, str) else json.dumps(raw, ensure_ascii=False)
    if len(preview) > FEEDBACK_REPLY_LIMIT:
        preview = preview[:FEEDBACK_REPLY_LIMIT] + "...(truncated)"
    return [
        *messages,
        {"role": "assistant", "content": preview},
        {
            "role": "user",
            "content": (
                f"Your previous reply (attempt {attempt + 1}) failed validation:\n{detail}\n"
                "Fix the reported issue and return the complete answer again in the exact JSON format required above. "
                "Omit Markdown fences and explanations."
            ),
        },
    ]


def request_with_feedback(
    messages: list[dict[str, str]],
    validate: Callable[[dict], T],
    stage: str,
    *,
    max_retries: int = DEFAULT_FEEDBACK_RETRIES,
    send: Callable[[list[dict[str, str]]], dict] | None = None,
    build_feedback: Callable[[list[dict[str, str]], dict, FeedbackError, int], list[dict[str, str]]] | None = None,
) -> tuple[T, dict]:
    """Execute model calls with validation feedback retries; retry only FeedbackError."""
    send = send or _call_model
    make_feedback = build_feedback or _default_feedback_messages
    current_messages = messages
    attempt = 0
    while True:
        started = time.perf_counter()
        response = send(current_messages)
        elapsed = time.perf_counter() - started
        usage = response.get("usage") if isinstance(response, dict) else None
        for tracker in _usage_trackers.get():
            tracker.record(stage, usage, elapsed)
        try:
            result = validate(response)
            if attempt > 0:
                logger.info("[%s] Feedback retry %d succeeded (%s)", stage, attempt, _response_meta(response))
            return result, response
        except FeedbackError as exc:
            if attempt >= max_retries or response.get("finish_reason") not in (None, "stop"):
                logger.error(
                    "[%s] Feedback retries exhausted after %d attempt(s): %s (%s)",
                    stage,
                    attempt + 1,
                    exc,
                    _response_meta(response),
                )
                raise
            logger.warning(
                "[%s] Validation failed; starting feedback retry %d: %s (%s)",
                stage,
                attempt + 1,
                exc,
                _response_meta(response),
            )
            current_messages = make_feedback(messages, response, exc, attempt)
            attempt += 1
        except ValueError as exc:
            logger.error("[%s] Validation aborted: %s (%s)", stage, exc, _response_meta(response))
            raise
