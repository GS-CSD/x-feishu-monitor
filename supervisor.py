#!/usr/bin/env python3
"""Single-instance collector supervisor with durable cooldowns, never an error stop latch."""
from __future__ import annotations

import json
import math
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

from x_monitor.state import StateError, _atomic_bytes, state_lock, utc_now

ROOT = Path(__file__).resolve().parent
STATUS = ROOT / 'state' / 'supervisor.json'
MAX_STARTS = 5
WINDOW = 1800
ATTENTION_DELAY = 3600


def read_status(path):
    if not path.exists():
        return {'starts': [], 'status': 'new'}
    status = json.loads(path.read_text())
    def timestamp(value):
        return type(value) in (int, float) and math.isfinite(value) and value >= 0
    if (not isinstance(status, dict) or not isinstance(status.get('starts'), list)
            or any(not timestamp(t) for t in status['starts'])
            or status.get('status') not in ('new', 'starting', 'running', 'restart', 'waiting', 'blocked', 'stopped', 'idle')
            or ('retry_at' in status and not timestamp(status['retry_at']))):
        raise ValueError('Invalid supervisor state; refusing to start a second collector')
    return status


def write_status(path, status):
    _atomic_bytes(path, (json.dumps({**status, 'updated_at': utc_now()}, indent=2) + '\n').encode())


def restart_decision(exit_code):
    return 'waiting' if exit_code == 2 else 'restart'


def supervise(command, path=STATUS, *, base_delay=60):
    """Keep recovering with bounded frequency; only service signals stop the loop."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with state_lock(path):
        status = read_status(path)
        stopping = False
        child = None

        def stop(_signum, _frame):
            nonlocal stopping
            stopping = True
            if child and child.poll() is None:
                child.terminate()

        def wait_until(deadline):
            while not stopping and time.time() < deadline:
                time.sleep(min(1, max(0, deadline - time.time())))

        def schedule(delay, reason, state='restart'):
            status.update(status=state, reason=reason, worker_pid=None,
                          retry_after_seconds=delay, retry_at=time.time() + delay)
            write_status(path, status)

        previous = {sig: signal.signal(sig, stop) for sig in (signal.SIGTERM, signal.SIGINT)}
        try:
            status['supervisor_pid'] = os.getpid()
            if status['status'] in ('blocked', 'stopped'):
                # Old stop latches become conservative, durable cooldowns, not immediate retries.
                status.update(status='waiting', worker_pid=None,
                              retry_at=max(status.get('retry_at', 0), time.time() + ATTENTION_DELAY),
                              reason='legacy_stop_cooldown')
            write_status(path, status)
            while not stopping:
                wait_until(status.get('retry_at', 0))
                if stopping:
                    break
                now = time.time()
                starts = sorted(t for t in status['starts'] if now - t < WINDOW)
                status['starts'] = starts
                if len(starts) >= MAX_STARTS:
                    schedule(max(1, starts[-MAX_STARTS] + WINDOW - now), 'restart_rate_limit', 'waiting')
                    continue
                starts.append(now)
                status.update(status='starting', starts=starts, worker_pid=None, retry_at=0)
                write_status(path, status)  # Count attempted launches before spawning.
                try:
                    child = subprocess.Popen(command)
                except OSError:
                    schedule(min(900, max(1, base_delay) * 2 ** min(4, len(starts) - 1)), 'worker_launch_failed')
                    continue
                status.update(status='running', worker_pid=child.pid, reason=None)
                write_status(path, status)
                while child.poll() is None and not stopping:
                    try:
                        child.wait(timeout=1)
                    except subprocess.TimeoutExpired:
                        pass
                if stopping:
                    break
                code = child.returncode
                status['last_exit_code'] = code
                delay = (ATTENTION_DELAY if code == 2 else
                         min(900, max(1, base_delay) * 2 ** min(4, len(starts) - 1)))
                reason = ('access_state_or_configuration_requires_attention' if code == 2 else 'worker_exited')
                schedule(delay, reason, restart_decision(code))
                print(f'采集器退出（{code}），{delay} 秒后正常复查；不绕过登录、验证码或访问限制。', flush=True)
        finally:
            if child and child.poll() is None:
                child.terminate()
                try:
                    child.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    child.kill()
                    child.wait()
            if stopping:
                status.update(status='idle', reason='service_unloaded_or_session_ended', worker_pid=None)
                write_status(path, status)
            for sig, handler in previous.items():
                signal.signal(sig, handler)
    return 0


def main():
    if sys.argv[1:] == ['--resume']:
        # Compatibility command: never erase a persisted cooldown or launch history.
        with state_lock(STATUS):
            read_status(STATUS)
        print('守护器将自动恢复并保留冷却时间；如服务未加载，请用 launchctl 启动服务。')
        return 0
    if sys.argv[1:]:
        raise SystemExit('Usage: supervisor.py [--resume]')
    try:
        return supervise([sys.executable, '-u', str(ROOT / 'monitor.py'), '--poll', '--background'])
    except (StateError, ValueError, OSError):
        print('守护锁或状态异常，拒绝启动本轮；由 launchd 延迟复查，不自动覆盖损坏状态或启动重复实例。', file=sys.stderr)
        return 75


if __name__ == '__main__':
    raise SystemExit(main())
