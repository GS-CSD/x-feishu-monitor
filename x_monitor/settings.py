"""Local model settings, OpenAI-compatible model discovery, and safe persistence."""
from __future__ import annotations

import json
import time
import unicodedata
import urllib.error
import urllib.request
from urllib.parse import urlparse

from .secrets import has_secret, read_secret, save_secret
from .state import _atomic_bytes, state_lock, utc_now
from .analysis import assess_post
from .model_errors import provider_error
from .translation import CONFIG_PATH, NoRedirect, TranslationError, translate_text


def normalize_url(value):
    if not isinstance(value, str):
        raise ValueError('请输入 API 地址。')
    value = value.strip().rstrip('/')
    parsed = urlparse(value)
    if (parsed.scheme != 'https' or not parsed.hostname or parsed.username or parsed.password
            or parsed.query or parsed.fragment):
        raise ValueError('API 地址必须为 HTTPS，不能包含密码、查询参数或片段。')
    return value


def public_config(path=CONFIG_PATH):
    config = json.loads(path.read_text()) if path.exists() else {}
    # Whitelist fields: credentials can never be returned even if file was edited externally.
    return {**{field: config.get(field, default) for field, default in
               [('provider', ''), ('base_url', ''), ('model', ''), ('enabled', False),
                ('backend', 'api'), ('source', ''), ('selection_id', '')]},
            'wire_protocol': config.get('wire_protocol', 'openai-chat'),
            'key_saved': has_secret(config['base_url']) if config.get('backend', 'api') == 'api' and config.get('base_url') else False}


def parse_models_list_response(payload):
    """Normalize Cindy-compatible directory shapes; a directory is not usage permission."""
    if isinstance(payload, dict):
        if (payload.get('error') is not None
                or payload.get('error_code', 0) not in (None, 0)
                or payload.get('success') is False):
            raise ValueError('模型服务返回业务错误，请检查账号权限和接口地址。')
        rows = payload.get('data')
        if not isinstance(rows, list):
            rows = payload.get('models')
    else:
        rows = payload
    if not isinstance(rows, list):
        raise ValueError('服务未返回标准模型列表；可手动输入模型 ID。')
    models = set()
    for row in rows:
        model = row.get('id', row.get('slug')) if isinstance(row, dict) else row
        if (isinstance(model, str) and 0 < len(model) <= 256 and model.strip()
                and not any(unicodedata.category(char).startswith('C') for char in model)):
            models.add(model)
    return sorted(models)[:2000]


def check_model(config, key):
    """Exercise the real translation/assessment path using only ephemeral synthetic input."""
    text = 'This is a synthetic connection test. No Codex quota change is announced.'
    try:
        translated = translate_text(text, config, key)
    except TranslationError as exc:
        raise ValueError('翻译测试失败：' + str(provider_error(code=exc.code))) from None
    tweet = {'text': text, 'translation': {'text': translated}, 'published_at': utc_now()}
    for attempt in (1, 2):
        try:
            assess_post(tweet, config, key)
            break
        except TranslationError as exc:
            # One bounded retry of only the failed analysis. Never burst-retry
            # throttling, auth failures, prompt rejection or content restrictions.
            if attempt == 1 and exc.retryable and exc.code != 'rate_limit':
                time.sleep(1)
                continue
            raise ValueError('结构化分析测试失败：' + str(provider_error(code=exc.code))) from None
    retry_note = '；分析临时失败后已重试一次' if attempt == 2 else ''
    return {'checks': {'translation': 'done', 'analysis': 'done'}, 'analysis_attempts': attempt,
            'message': f'翻译和结构化分析测试均通过{retry_note}；未保存测试结果，未发送飞书。'}


def discover_models(base_url, key):
    request = urllib.request.Request(base_url + '/models', headers={'Authorization': 'Bearer ' + key})
    try:
        with urllib.request.build_opener(NoRedirect()).open(request, timeout=20) as response:
            body = response.read(1024 * 1024 + 1)
        if len(body) > 1024 * 1024:
            raise ValueError('模型列表响应过大。')
        models = parse_models_list_response(json.loads(body))
        if not models:
            raise ValueError('接口没有返回可用模型；可手动输入模型 ID。')
        return models
    except urllib.error.HTTPError as exc:
        raise ValueError(f'读取模型失败：HTTP {exc.code}；请检查地址和密钥。') from None
    except (urllib.error.URLError, TimeoutError):
        raise ValueError('无法连接模型服务，请检查网络和接口地址。') from None
    except (KeyError, TypeError, json.JSONDecodeError, UnicodeDecodeError):
        raise ValueError('服务未返回标准模型列表；可手动输入模型 ID。') from None


def handle_action(action, data, path=CONFIG_PATH):
    backend = data.get('backend', 'api')
    if backend in ('pi', 'codex'):
        from .native_models import native_config
        config = native_config(data.get('selection_id'))
        if config['backend'] != backend:
            raise ValueError('执行方式与所选模型来源不一致。')
        config['enabled'] = data.get('enabled') is True
        if action == 'test':
            return check_model(config, '')
        if action != 'save':
            raise ValueError('本地模型请使用「读取本机模型」选择，不支持远程 /models 查询。')
        config['revision'] = utc_now()
        with state_lock(path):
            _atomic_bytes(path, (json.dumps(config, ensure_ascii=False, indent=2) + '\n').encode())
        return {'message': f'已保存 {backend} 本机调用；下一轮生效，已有模型缓存不重做。'}
    if backend != 'api':
        raise ValueError('未知模型执行方式。')
    base_url = normalize_url(data.get('base_url'))
    key = data.get('api_key', '')
    if not isinstance(key, str) or len(key) > 16384 or '\n' in key or '\r' in key:
        raise ValueError('API Key 格式无效。')
    if not key:
        key = read_secret(base_url)
    if action == 'models':
        return {'models': discover_models(base_url, key)}
    model = data.get('model', '')
    if not isinstance(model, str) or not model.strip() or len(model) > 256:
        raise ValueError('请先读取并选择模型，或输入模型 ID。')
    config = {'backend': 'api', 'provider': str(data.get('provider', '自定义'))[:60], 'base_url': base_url,
              'wire_protocol': 'openai-chat', 'model': model.strip(), 'enabled': data.get('enabled') is True}
    if action == 'test':
        return check_model(config, key)
    if action != 'save':
        raise ValueError('未知操作。')
    config['revision'] = utc_now()
    with state_lock(path):
        if data.get('api_key'):
            save_secret(base_url, key)
        _atomic_bytes(path, (json.dumps(config, ensure_ascii=False, indent=2) + '\n').encode())
    return {'message': '已保存；采集器下一轮自动读取。' if config['enabled'] else '已保存，翻译保持关闭。'}
