"""Read model metadata only. Never read auth.json, evaluate commands, or export keys."""
from __future__ import annotations

import hashlib
import json
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlparse

API_PROTOCOLS = {'openai-completions': 'openai-chat', 'openai-responses': 'openai-responses',
                 'openai-codex-responses': 'codex-subscription', 'anthropic-messages': 'anthropic-messages',
                 'google-generative-ai': 'google-generative-ai'}
MAX_BYTES = 16 * 1024 * 1024


def safe_endpoint(value):
    if not isinstance(value, str) or len(value) > 2048:
        return ''
    try:
        parsed = urlparse(value)
    except ValueError:
        return ''
    if (parsed.scheme not in ('https', 'http') or not parsed.hostname or parsed.username or parsed.password
            or parsed.query or parsed.fragment or '$' in value or '!' in value):
        return ''
    return value.rstrip('/')


def read_metadata(path, warnings):
    if not path.is_file():
        return None
    try:
        if path.stat().st_size > MAX_BYTES:
            raise ValueError('oversized')
        value = json.loads(path.read_text(encoding='utf-8'))
        if not isinstance(value, dict):
            raise ValueError('not an object')
        return value
    except (OSError, UnicodeError, ValueError):
        warnings.append(f'{path.name} 无法解析，已跳过；不会覆盖本机文件。')
        return None


def discover_local_models(home=None):
    home = Path(home) if home is not None else Path.home()
    # Codex discovery is explicitly limited to the user's own home.
    locations = [
        ('pi-user', 'Pi · 用户目录', home / '.pi' / 'agent'),
        ('pi-cindy', 'Pi · Cindy 托管目录', home / 'Library/Application Support/CindyGlobal/pi-agent-home'),
        ('codex-user', 'Codex · 用户目录', home / '.codex'),
    ]
    rows, warnings = [], []
    seen = set()

    def append(source, label, provider, model, *, base='', api='', origin='', cached=False, refreshed=None):
        if not isinstance(model, dict) or not isinstance(provider, str):
            return
        model_id = model.get('id', model.get('slug'))
        if not isinstance(model_id, str) or not model_id or len(model_id) > 256:
            return
        if model.get('type', 'chat') not in ('chat', 'text', None):
            return
        endpoint = safe_endpoint(model.get('baseUrl', base))
        api_value = model.get('api', api)
        protocol = API_PROTOCOLS.get(api_value, 'unknown') if isinstance(api_value, str) else 'unknown'
        identity = (source, provider, model_id, endpoint, protocol)
        if identity in seen:
            return
        seen.add(identity)
        name = model.get('name', model.get('display_name', model_id))
        importable = protocol == 'openai-chat' and endpoint.startswith('https://')
        rows.append({'selection_id': hashlib.sha256(json.dumps(identity).encode()).hexdigest(),
                     'source': source, 'source_label': label, 'provider': provider,
                     'id': model_id, 'name': name if isinstance(name, str) else model_id,
                     'base_url': endpoint, 'wire_protocol': protocol, 'origin': origin,
                     'cached': cached, 'refreshed_at': refreshed if isinstance(refreshed, str) else None,
                     'importable': importable,
                     'native_usable': source in ('pi-user', 'codex-user'),
                     'availability': 'metadata_only',
                     'note': ('可选择本机执行，使用用户目录登录；需测试实际权限。' if source in ('pi-user', 'codex-user') else
                              '可导入地址和型号；需本项目凭据及连接测试。' if importable else
                              '只读清单；不能直接冒用 Cindy 托管账号作为项目登录。')})

    for source, label, directory in locations:
        if source.startswith('pi-'):
            configured = read_metadata(directory / 'models.json', warnings)
            providers = configured.get('providers', {}) if configured else {}
            if isinstance(providers, dict):
                for provider, config in providers.items():
                    if not isinstance(config, dict) or not isinstance(config.get('models', []), list):
                        continue
                    for model in config.get('models', []):
                        append(source, label, provider, model, base=config.get('baseUrl', ''),
                               api=config.get('api', ''), origin='models.json')
            stored = read_metadata(directory / 'models-store.json', warnings)
            if stored:
                for provider, config in stored.items():
                    if not isinstance(config, dict) or not isinstance(config.get('models'), list):
                        continue
                    for model in config['models']:
                        append(source, label, provider, model, origin='models-store.json', cached=True,
                               refreshed=config.get('checkedAt'))
        else:
            cache = read_metadata(directory / 'models_cache.json', warnings)
            if not cache or not isinstance(cache.get('models'), list):
                continue
            for model in cache['models']:
                append(source, label, 'openai-codex', model, api='openai-codex-responses',
                       origin='models_cache.json', cached=True, refreshed=cache.get('fetched_at'))
    return {'models': rows[:2000], 'warnings': warnings, 'read_at': datetime.now(timezone.utc).isoformat(),
            'note': '仅发现型号元数据，不代表当前账号有调用权限；不读取 auth.json、密钥或运行配置中的命令。'}
