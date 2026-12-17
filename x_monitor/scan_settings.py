"""Validated scan interval settings, reloaded while the collector is waiting."""
from __future__ import annotations

import asyncio
import json
from pathlib import Path
from time import monotonic

from .state import _atomic_bytes, state_lock

CONFIG_PATH = Path(__file__).resolve().parents[1] / 'scan.json'
DEFAULT_INTERVAL = 120


def validate_interval(value):
    if type(value) is not int or not 60 <= value <= 86400:
        raise ValueError('扫描间隔必须为 60～86400 秒的整数。')
    return value


def load_scan_settings(path=CONFIG_PATH):
    if not path.exists():
        return {'interval_seconds': DEFAULT_INTERVAL}
    try:
        data = json.loads(path.read_text(encoding='utf-8'))
    except (ValueError, UnicodeError):
        raise ValueError('扫描配置文件损坏，请在设置页重新保存。') from None
    if not isinstance(data, dict):
        raise ValueError('扫描配置格式无效。')
    return {'interval_seconds': validate_interval(data.get('interval_seconds'))}


def save_scan_settings(data, path=CONFIG_PATH):
    interval = validate_interval(data.get('interval_seconds'))
    with state_lock(path):
        _atomic_bytes(path, (json.dumps({'interval_seconds': interval}, indent=2) + '\n').encode())
    return {'interval_seconds': interval, 'message': f'已保存：每 {interval} 秒扫描。等待中的采集器会自动采用新间隔，无需重启。'}


async def wait_next_scan(closed, started, interval_reader, *, clock=monotonic, poll_seconds=1):
    """True if browser closed; False when next scan is due. Never overlaps rounds."""
    while not closed.is_set():
        remaining = interval_reader() - (clock() - started)
        if remaining <= 0:
            return False
        try:
            await asyncio.wait_for(closed.wait(), timeout=min(poll_seconds, remaining))
        except asyncio.TimeoutError:
            continue
    return True
