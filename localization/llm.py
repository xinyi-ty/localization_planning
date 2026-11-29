"""共享模型配置、HTTP调用与JSON回复检查。"""
from collections.abc import Callable
import json
import logging
import math
import os
from pathlib import Path
import re
from typing import TypeVar
from urllib import request
from urllib.parse import urlsplit, urlunsplit

from dotenv import dotenv_values

T = TypeVar('T')
logger = logging.getLogger(__name__)
ENV_FILE = Path(__file__).resolve().parent.parent / '.env'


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
    thinking = values.get('LLM_THINKING')
    if thinking and thinking not in {'enabled', 'disabled'}:
        raise ValueError('LLM_THINKING只支持enabled或disabled')
    return {'endpoint': endpoint, 'model': model, 'key': key, 'timeout': timeout,
            'temperature': temperature, 'max_tokens': max_tokens, 'thinking': thinking}


def _call_model(messages):
    """读取.env配置并调用模型，返回回复内容、结束原因和用量。"""
    settings = load_model_settings()
    payload = {'model': settings['model'], 'messages': messages,
               'temperature': settings['temperature'], 'max_tokens': settings['max_tokens']}
    if settings['thinking']:
        payload['thinking'] = {'type': settings['thinking']}
    req = request.Request(settings['endpoint'], data=json.dumps(payload).encode(), method='POST',
        headers={'Content-Type': 'application/json', 'Authorization': 'Bearer ' + settings['key']})
    with request.urlopen(req, timeout=settings['timeout']) as response:
        try:
            raw = json.load(response)
        except (ValueError, UnicodeError) as exc:
            raise OSError('模型接口未返回有效JSON') from exc
    choices = raw.get('choices') if isinstance(raw, dict) else None
    if not isinstance(choices, list) or not choices or not isinstance(choices[0], dict):
        raise OSError('模型接口响应缺少choices')
    message = choices[0].get('message')
    if not isinstance(message, dict) or not isinstance(message.get('content'), str):
        raise OSError('模型接口响应缺少文本content')
    return {'content': message['content'], 'finish_reason': choices[0].get('finish_reason'),
            'usage': raw.get('usage')}


def _json_object(pairs):
    """检查模型JSON的重复键，避免后面的值静默覆盖前面的值。"""
    result = {}
    for key, value in pairs:
        if key in result:
            raise ReplyFormatError(f'模型JSON包含重复键：{key!r}')
        result[key] = value
    return result


class ReplyFormatError(ValueError):
    """模型已完成输出，但回复格式未满足约定。"""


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
        try:
            content = json.loads(fenced[1] if fenced else content, object_pairs_hook=_json_object)
        except json.JSONDecodeError as exc:
            raise ReplyFormatError(f'模型JSON格式无效：{exc}') from exc
    if not isinstance(content, expected):
        raise ReplyFormatError('模型须返回JSON对象' if expected is dict else '模型须返回JSON数组')
    return content


def request_with_format_repair(
    messages: list[dict[str, str]], validate: Callable[[dict], T], stage: str,
    *, send: Callable[[list[dict[str, str]]], dict] | None = None,
) -> tuple[T, dict]:
    """对已完成但格式无效的回复反馈一次，内容校验失败交给调用方。"""
    send = send or _call_model
    response = send(messages)
    try:
        return validate(response), response
    except ReplyFormatError as exc:
        logger.warning('%s回复格式无效，交给模型修正一次：%s。原回复：%r', stage, exc, response)
        correction = {
            'role': 'user',
            'content': f'The previous reply failed output-format validation: {exc}\n'
                       'Return the complete answer again in the exact JSON format required above. '
                       'Omit Markdown fences and explanations.',
        }
    response = send([*messages, correction])
    try:
        result = validate(response)
    except ValueError as exc:
        logger.error('%s格式修正后未通过：%s。修正回复：%r', stage, exc, response)
        raise
    logger.info('%s格式修正回复：%r', stage, response)
    return result, response
