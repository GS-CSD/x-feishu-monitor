"""Shared, durable retry policy for translation and analysis, never Feishu sends."""
from __future__ import annotations

import hashlib
import json
import time
from datetime import datetime, timezone

from .model_errors import provider_error

MAX_ATTEMPTS = 3
INTERRUPTED_DELAY = 180
LEGACY_TRANSIENT = {
    'Codex 响应失败或未完成。': 'server_error',
    'Codex 原生通道网络失败，未自动切换或重试。': 'network_error',
    'Codex 未返回已完成的文本，不接受部分输出。': 'server_error',
    'Model network request failed': 'network_error',
}


def _iso(moment):
    return datetime.fromtimestamp(moment, timezone.utc).isoformat().replace('+00:00', 'Z')


def _timestamp(value):
    try:
        parsed = datetime.fromisoformat(value.replace('Z', '+00:00'))
        return parsed.timestamp() if parsed.utcoffset() is not None else None
    except (AttributeError, ValueError, TypeError, OverflowError):
        return None


def fingerprint(config):
    fields = ('backend', 'source', 'provider', 'model', 'base_url', 'selection_id', 'revision')
    return hashlib.sha256(json.dumps({k: config.get(k) for k in fields}, sort_keys=True).encode()).hexdigest()


def _changed(stage, config):
    if not config.get('model'):
        return False
    previous = stage.get('model_fingerprint')
    if previous:
        return previous != fingerprint(config)
    # Legacy stages have no fingerprint. Only an explicit new save resets a
    # permanent failure; known transient legacy failures can recover separately.
    return bool(config.get('revision'))


def _attempts(stage):
    value = stage.get('attempts', 0 if stage.get('status', 'pending') == 'pending' else 1)
    return value if type(value) is int and 0 <= value <= MAX_ATTEMPTS else MAX_ATTEMPTS


def error_code(stage):
    legacy = stage.get('error')
    return stage.get('error_code') or (LEGACY_TRANSIENT.get(legacy, 'model_error') if isinstance(legacy, str) else 'model_error')


def retry_deadline(stage):
    if _attempts(stage) >= MAX_ATTEMPTS:
        return None
    if stage.get('status') == 'processing':
        return _timestamp(stage.get('next_retry_at'))
    legacy = stage.get('error')
    retryable = stage.get('retryable') is True or (isinstance(legacy, str) and legacy in LEGACY_TRANSIENT)
    if stage.get('status') != 'failed' or not retryable:
        return None
    if 'next_retry_at' in stage:
        return _timestamp(stage['next_retry_at'])
    previous = _timestamp(stage.get('updated_at'))
    return previous + 60 * 2 ** max(0, _attempts(stage) - 1) if previous is not None else None


def attempt_allowed(stage, config):
    if stage.get('status', 'pending') == 'pending':
        return True
    if stage.get('status') not in ('failed', 'processing'):
        return False
    if _changed(stage, config):
        return True
    deadline = retry_deadline(stage)
    return deadline is not None and time.time() >= deadline


def start_attempt(previous, config):
    attempts = 1 if _changed(previous, config) else min(MAX_ATTEMPTS, _attempts(previous) + 1)
    now = time.time()
    return {'status': 'processing', 'attempts': attempts, 'model_fingerprint': fingerprint(config),
            'updated_at': _iso(now), 'next_retry_at': _iso(now + INTERRUPTED_DELAY)}


def finish_failure(stage, error):
    result = {k: v for k, v in stage.items() if k != 'next_retry_at'}
    now = time.time()
    result.update(status='failed', error=str(error), error_code=error.code,
                  retryable=error.retryable is True, updated_at=_iso(now))
    if error.retryable and _attempts(stage) < MAX_ATTEMPTS:
        result['next_retry_at'] = _iso(now + 60 * 2 ** max(0, _attempts(stage) - 1))
    return result


def public_stage(stage):
    """Allowlisted UI snapshot; never expose stored provider messages or text."""
    status = stage.get('status', 'pending')
    if status == 'processing' and _attempts(stage) >= MAX_ATTEMPTS:
        deadline = _timestamp(stage.get('next_retry_at'))
        if deadline is None or time.time() >= deadline:
            return {'status': 'failed', 'attempts': MAX_ATTEMPTS, 'label': '需要处理',
                    'error_code': 'interrupted',
                    'message': '上次模型调用未确认完成，且已达到 3 次尝试上限；不会继续消耗额度。请测试并重新保存模型。'}
    status = status if status in ('pending', 'processing', 'done', 'failed', 'skipped') else 'unknown'
    result = {'status': status, 'attempts': _attempts(stage),
              'label': {'pending': '等待处理', 'processing': '处理中', 'done': '已完成',
                        'failed': '需要处理', 'skipped': '无文字，已跳过'}.get(status, '状态未知')}
    if status == 'failed':
        failure = provider_error(code=error_code(stage))
        result['error_code'] = failure.code
        result['message'] = str(failure)
        deadline = retry_deadline(stage)
        if deadline is not None:
            result.update(label='等待重试', retry_at=_iso(deadline))
        elif _attempts(stage) >= MAX_ATTEMPTS:
            result['message'] += ' 已尝试 3 次；测试并重新保存模型后可再次尝试，不会无限消耗额度。'
        else:
            result['message'] += ' 请修正后测试并重新保存模型。'
    return result
