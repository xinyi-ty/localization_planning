"""共享模型配置、HTTP调用与反馈重试。"""
from collections.abc import Callable
import json
import logging
import math
import os
from pathlib import Path
import re
import time
from typing import TypeVar
from urllib import request
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit, urlunsplit

from dotenv import dotenv_values

T = TypeVar('T')
logger = logging.getLogger(__name__)
ENV_FILE = Path(__file__).resolve().parent.parent / '.env'

TRANSPORT_MAX_RETRIES = 2
TRANSPORT_BACKOFF_SECONDS = (1.0, 2.0)
TRANSIENT_HTTP_STATUS = frozenset({429, 500, 502, 503, 504})
DEFAULT_FEEDBACK_RETRIES = 2
FEEDBACK_REPLY_LIMIT = 1200


def load_model_settings(env_file=None):
    """固定项目根目录读取.env；进程变量优先，不修改全局环境。"""
    values = {**dotenv_values(env_file or ENV_FILE, encoding='utf-8-sig', interpolate=False), **os.environ}
    required = ('LLM_ENDPOINT', 'LLM_MODEL', 'LLM_API_KEY',
                'LLM_TIMEOUT_SECONDS', 'LLM_TEMPERATURE', 'LLM_MAX_OUTPUT_TOKENS')
    missing = [name for name in required if not isinstance(values.get(name), str) or not values[name].strip()]
    if missing:
        raise ValueError('.env缺少配置：' + '、'.join(missing))
    endpoint, model, key = (values[n] for n in required[:3])
    url = urlsplit(endpoint)
    if url.scheme not in {'http', 'https'} or not url.netloc:
        raise ValueError('LLM_ENDPOINT须为完整HTTP接口地址')
    if url.path.rstrip('/') in {'', '/v1'}:
        endpoint = urlunsplit(url._replace(path=url.path.rstrip('/') + '/chat/completions'))
    timeout = float(values['LLM_TIMEOUT_SECONDS'])
    temperature = float(values['LLM_TEMPERATURE'])
    max_tokens = int(values['LLM_MAX_OUTPUT_TOKENS'])
    if not math.isfinite(timeout) or timeout <= 0 or not math.isfinite(temperature) or not 0 <= temperature <= 2 or max_tokens <= 0:
        raise ValueError('LLM超时、温度或输出Token上限不合法')
    raw_top_p = values.get('LLM_TOP_P')
    top_p = float(raw_top_p) if isinstance(raw_top_p, str) and raw_top_p.strip() else None
    if top_p is not None and (not math.isfinite(top_p) or not 0 < top_p <= 1):
        raise ValueError('LLM_TOP_P须在(0, 1]范围内')
    raw_pp = values.get('LLM_PRESENCE_PENALTY')
    presence_penalty = float(raw_pp) if isinstance(raw_pp, str) and raw_pp.strip() else None
    if presence_penalty is not None and (not math.isfinite(presence_penalty) or not -2 <= presence_penalty <= 2):
        raise ValueError('LLM_PRESENCE_PENALTY须在[-2, 2]范围内')
    thinking = values.get('LLM_THINKING')
    if thinking and thinking not in {'enabled', 'disabled'}:
        raise ValueError('LLM_THINKING只支持enabled或disabled')
    return {'endpoint': endpoint, 'model': model, 'key': key, 'timeout': timeout,
            'temperature': temperature, 'max_tokens': max_tokens, 'thinking': thinking,
            'top_p': top_p, 'presence_penalty': presence_penalty}


def _call_model(messages):
    """读取.env配置并调用模型，对瞬时网络/服务异常做有限退避重试。"""
    settings = load_model_settings()
    payload = {'model': settings['model'], 'messages': messages,
               'temperature': settings['temperature'], 'max_tokens': settings['max_tokens']}
    if settings['top_p'] is not None:
        payload['top_p'] = settings['top_p']
    if settings['presence_penalty'] is not None:
        payload['presence_penalty'] = settings['presence_penalty']
    if settings['thinking']:
        payload['thinking'] = {'type': settings['thinking']}
    body = json.dumps(payload).encode()
    for attempt in range(TRANSPORT_MAX_RETRIES + 1):
        req = request.Request(
            settings['endpoint'], data=body, method='POST',
            headers={'Content-Type': 'application/json', 'Authorization': 'Bearer ' + settings['key']},
        )
        try:
            with request.urlopen(req, timeout=settings['timeout']) as response:
                try:
                    raw = json.load(response)
                except (ValueError, UnicodeError) as exc:
                    raise OSError('模型接口未返回有效JSON') from exc
            break
        except HTTPError as exc:
            if exc.code not in TRANSIENT_HTTP_STATUS or attempt >= TRANSPORT_MAX_RETRIES:
                raise
            delay = TRANSPORT_BACKOFF_SECONDS[attempt]
            logger.warning('模型接口返回瞬时状态 %s，%.1fs 后第 %d 次重试', exc.code, delay, attempt + 1)
            time.sleep(delay)
        except (URLError, TimeoutError) as exc:
            if attempt >= TRANSPORT_MAX_RETRIES:
                raise
            delay = TRANSPORT_BACKOFF_SECONDS[attempt]
            logger.warning('模型接口传输异常（%s），%.1fs 后第 %d 次重试', exc, delay, attempt + 1)
            time.sleep(delay)

    choices = raw.get('choices') if isinstance(raw, dict) else None
    if not isinstance(choices, list) or not choices or not isinstance(choices[0], dict):
        raise OSError('模型接口响应缺少choices')
    message = choices[0].get('message')
    if not isinstance(message, dict) or not isinstance(message.get('content'), str):
        raise OSError('模型接口响应缺少文本content')
    return {'content': message['content'], 'finish_reason': choices[0].get('finish_reason'),
            'usage': raw.get('usage')}


class FeedbackError(ValueError):
    """模型已完成输出，但未通过格式或阶段校验，可反馈重试。"""


class ReplyFormatError(FeedbackError):
    """模型已完成输出，但回复格式未满足约定。"""


def _json_object(pairs):
    """检查模型JSON的重复键，避免后面的值静默覆盖前面的值。"""
    result = {}
    for key, value in pairs:
        if key in result:
            raise ReplyFormatError(f'模型JSON包含重复键：{key!r}')
        result[key] = value
    return result


def json_response(response: dict, *, expected: type[dict] | type[list] = dict) -> dict | list:
    """接受裸 JSON 或包住整个回复的一个 json 代码块。"""
    if not isinstance(response, dict) or 'content' not in response:
        raise ValueError('模型响应缺少content')
    if response.get('finish_reason') not in (None, 'stop'):
        raise ValueError(f"模型输出未完整结束：{response['finish_reason']}")
    content = response['content']
    if isinstance(content, str):
        fenced = re.fullmatch(r'```json[ \t]*\r?\n(.*?)\r?\n[ \t]*```', content.strip(),
                              flags=re.DOTALL | re.IGNORECASE)
        raw_text = fenced[1] if fenced else content
        try:
            content = json.loads(raw_text, object_pairs_hook=_json_object)
        except json.JSONDecodeError as exc:
            snippet = raw_text[max(0, exc.pos - 40):exc.pos + 40].replace('\n', '\\n')
            raw_hint = r'；注意 Rust 原始字符串 r#"..."# 写在 JSON 字符串值内时，其中的双引号同样必须转义为 r#\"...\"#' if 'r#"' in snippet else ''
            raise ReplyFormatError(f'模型JSON格式无效：{exc}；出错位置附近：{snippet!r}（若代码字符串内包含双引号 " 或反斜杠 \\，请转义为 \\" 和 \\\\）{raw_hint}') from exc
    if not isinstance(content, expected):
        raise ReplyFormatError('模型须返回JSON对象' if expected is dict else '模型须返回JSON数组')
    return content


def _default_feedback_messages(
    messages: list[dict[str, str]],
    response: dict,
    exc: FeedbackError,
    attempt: int,
) -> list[dict[str, str]]:
    """构造统一反馈消息，附带上一轮截断片段与精确报错。"""
    notes = getattr(exc, '__notes__', ())
    detail = '\n'.join([str(exc), *notes]) if notes else str(exc)
    raw = response.get('content')
    preview = raw if isinstance(raw, str) else json.dumps(raw, ensure_ascii=False)
    if len(preview) > FEEDBACK_REPLY_LIMIT:
        preview = preview[:FEEDBACK_REPLY_LIMIT] + '...(truncated)'
    return [
        *messages,
        {'role': 'assistant', 'content': preview},
        {
            'role': 'user',
            'content': (
                f'Your previous reply (attempt {attempt + 1}) failed validation:\n{detail}\n'
                'Fix the reported issue and return the complete answer again in the exact JSON format required above. '
                'Omit Markdown fences and explanations.'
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
    """统一执行模型请求与校验反馈重试，仅对可修正的 FeedbackError 重试。"""
    send = send or _call_model
    make_feedback = build_feedback or _default_feedback_messages
    current_messages = messages
    attempt = 0
    while True:
        response = send(current_messages)
        try:
            result = validate(response)
            if attempt > 0:
                logger.info('%s反馈修正第 %d 次通过：%r', stage, attempt, response)
            return result, response
        except FeedbackError as exc:
            if attempt >= max_retries or response.get('finish_reason') not in (None, 'stop'):
                logger.error('%s反馈修正未通过（已尝试 %d 次）：%s。最后回复：%r',
                             stage, attempt + 1, exc, response)
                raise
            logger.warning('%s未通过校验，发起第 %d 次反馈修正：%s。原回复：%r',
                           stage, attempt + 1, exc, response)
            current_messages = make_feedback(messages, response, exc, attempt)
            attempt += 1
        except ValueError as exc:
            logger.error('%s校验异常中止：%s。回复：%r', stage, exc, response)
            raise
