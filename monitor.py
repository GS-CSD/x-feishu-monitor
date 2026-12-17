#!/usr/bin/env python3
"""Foreground-only X DOM collection; defaults to one bounded round."""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import random
import re
import signal
import sys
from time import monotonic
from pathlib import Path

from playwright.async_api import Error as PlaywrightError, async_playwright

from x_monitor.account import configured_account
from x_monitor.collector import PageUnavailable, collect_page
from x_monitor.state import StateError, load_state, save_state, state_lock
from x_monitor.translation import TranslationError, load_config, translate_pending, CONFIG_PATH as MODEL_CONFIG_PATH
from x_monitor.model_retry import attempt_allowed
from x_monitor.delivery import latest_tweet
from x_monitor.analysis import analyze_pending
from x_monitor.delivery import load_delivery_configs, pending_latest, deliver_pending, CONFIG_PATH as DELIVERY_CONFIG_PATH
from x_monitor.scan_settings import load_scan_settings
from x_monitor.hidden_browser import launch_hidden_context

ROOT = Path(__file__).resolve().parent
os.environ.setdefault('PLAYWRIGHT_BROWSERS_PATH', str(ROOT / '.playwright-browsers'))


def parse_args(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--account', default=configured_account())
    parser.add_argument('--state', type=Path, default=ROOT / 'state' / 'tweets.json')
    parser.add_argument('--profile', type=Path, default=ROOT / '.browser-profile')
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument('--once', action='store_true', help='one round (default)')
    mode.add_argument('--poll', action='store_true', help='foreground polling, Ctrl-C to stop')
    mode.add_argument('--login', action='store_true', help='manually sign in using the dedicated profile; no collection')
    parser.add_argument('--background', action='store_true', help='normal Chromium with a hidden DOM target; no visible window')
    parser.add_argument('--headless', action='store_true')
    parser.add_argument('--minimized', action='store_true', help='normal browser, minimize its window while collecting')
    parser.add_argument('--channel', choices=['chrome', 'chromium'], default='chromium')
    parser.add_argument('--interval', type=int, default=None, help='fixed interval override in seconds; otherwise follow settings page (default 120)')
    parser.add_argument('--max-scrolls', type=int, default=5, help='0..20, not exhaustive history')
    parser.add_argument('--scroll-wait', type=float, default=1.5, help='seconds, minimum 1')
    parser.add_argument('--round-timeout', type=float, default=90, help='seconds, 30..300')
    parser.add_argument('--include-explicit-replies', action='store_true')
    args = parser.parse_args(argv)
    if not re.fullmatch(r'[A-Za-z0-9_]{1,15}', args.account):
        parser.error('invalid X account handle')
    args.account = args.account.lower()
    if not 0 <= args.max_scrolls <= 20 or not 1 <= args.scroll_wait <= 10 or not 30 <= args.round_timeout <= 300:
        parser.error('invalid scrolling/time limits')
    args.interval_override = args.interval
    if args.interval is None:
        args.interval = 120
    if not 60 <= args.interval <= 86400:
        parser.error('--interval must be 60..86400 seconds')
    if args.login and (args.headless or args.minimized or args.background):
        parser.error('--login requires a visible, non-minimized browser')
    if sum((args.headless, args.minimized, args.background)) > 1:
        parser.error('--background, --headless and --minimized are mutually exclusive')
    if args.background and args.channel != 'chromium':
        parser.error('--background uses the project Chromium, not a personal Chrome installation')
    args.profile = args.profile.expanduser().resolve()
    args.state = args.state.expanduser().resolve()
    # A marked, dedicated directory is mandatory, never an existing browser profile.
    marker = args.profile / '.x-dom-monitor-profile'
    if args.profile.exists() and any(args.profile.iterdir()) and not marker.is_file():
        parser.error('--profile must be empty or previously created by this project; never use a personal browser profile')
    if args.state == args.profile or args.profile in args.state.parents:
        parser.error('--state must be outside the browser profile')
    return args


def prepare_profile(path: Path):
    path.mkdir(parents=True, exist_ok=True, mode=0o700)
    os.chmod(path, 0o700)
    (path / '.x-dom-monitor-profile').touch(mode=0o600, exist_ok=True)


async def minimize_window(context, page):
    """Change window presentation only; no identity or access-control modifications."""
    session = await context.new_cdp_session(page)
    try:
        window = await session.send('Browser.getWindowForTarget')
        await session.send('Browser.setWindowBounds', {
            'windowId': window['windowId'], 'bounds': {'windowState': 'minimized'},
        })
        for _ in range(20):
            actual = await session.send('Browser.getWindowBounds', {'windowId': window['windowId']})
            if actual['bounds'].get('windowState') == 'minimized':
                break
            await asyncio.sleep(0.1)
        else:
            raise RuntimeError('Browser window could not be minimized')
    finally:
        await session.detach()


def delivery_revision():
    try:
        return DELIVERY_CONFIG_PATH.stat().st_mtime_ns
    except FileNotFoundError:
        return None


def pipeline_revision():
    try:
        model_revision = MODEL_CONFIG_PATH.stat().st_mtime_ns
    except FileNotFoundError:
        model_revision = None
    return delivery_revision(), model_revision


def model_work_due(args):
    """Wake the same cached pipeline without shortening the X scan backoff."""
    if not getattr(args, 'state', None):
        return False
    try:
        config = load_config()
        state = load_state(args.state, args.account)
        tweet = latest_tweet(state)
        if not config or not tweet:
            return False
        bots = load_delivery_configs()
        needs_delivery = any(pending_latest(state, bot) for bot in bots)
        if (bots and not needs_delivery) or (not bots and tweet['baseline']):
            return False
        stages = [tweet['translation']]
        if needs_delivery and tweet['translation'].get('status') == 'done':
            stages.append(tweet.get('analysis', {}))
        return any(stage.get('status') in ('failed', 'processing') and attempt_allowed(stage, config) for stage in stages)
    except (TranslationError, ValueError, OSError, StateError):
        return False


async def process_cached(args):
    """Work from durable records regardless of X availability; caller owns state lock."""
    state = load_state(args.state, args.account)
    persist = lambda: save_state(args.state, state, args.account)
    result = {'event': 'cached_pipeline'}
    try:
        translation_config = load_config()
    except (TranslationError, ValueError, OSError):
        translation_config = None
        result['model_error'] = '模型配置读取失败；仍尝试投递完整缓存。'
    try:
        delivery_configs = load_delivery_configs()
    except (ValueError, OSError):
        result['delivery_error'] = '飞书配置读取失败。'
        return result
    # All bots share model caches; choose one unsent target to prepare latest exactly once.
    prepare_config = next((c for c in delivery_configs if pending_latest(state, c)), None)
    if translation_config and (prepare_config is not None or not delivery_configs):
        try:
            result.update(await asyncio.to_thread(translate_pending, state, translation_config,
                                                 persist=persist, delivery_config=prepare_config))
            if prepare_config:
                result.update(await asyncio.to_thread(analyze_pending, state, translation_config,
                                                      prepare_config, persist=persist))
        except (TranslationError, ValueError):
            result['model_error'] = '模型处理失败；仍尝试投递完整缓存。'
    result['robots'] = []
    for delivery_config in delivery_configs:
        try:
            receipt = await asyncio.to_thread(deliver_pending, state, delivery_config,
                                             persist=persist, config_path=DELIVERY_CONFIG_PATH)
            result['robots'].append({'name': delivery_config.get('name', '默认机器人'),
                                     'target_id': delivery_config['target_id'], **receipt})
            for key in ('sent', 'delivery_failed', 'delivery_uncertain'):
                result[key] = result.get(key, 0) + receipt.get(key, 0)
        except (ValueError, StateError):
            result['robots'].append({'name': delivery_config.get('name', '默认机器人'),
                                     'error': '配置变更或凭据异常，其他机器人继续处理。'})
    return result


async def wait_between_rounds(args, browser_closed, round_started, interval_reader, *, backoff=None, revision=None):
    """Configuration changes wake cached delivery, NEVER shorten X error backoff."""
    deadline = monotonic() + backoff if backoff is not None else None
    next_model_check = 0
    while not browser_closed.is_set():
        current = pipeline_revision()
        retry_due = monotonic() >= next_model_check and model_work_due(args)
        if current != revision or retry_due:
            revision = current
            print(json.dumps(await process_cached(args), ensure_ascii=False))
            next_model_check = monotonic() + 60  # Missing credentials must not create a one-second log loop.
        remaining = deadline - monotonic() if deadline is not None else interval_reader() - (monotonic() - round_started)
        if remaining <= 0:
            return False
        try:
            await asyncio.wait_for(browser_closed.wait(), timeout=min(1, remaining))
        except asyncio.TimeoutError:
            pass
    return True


async def run(args) -> int:
    # Hold both locks across polling and login, never wait behind another process.
    with state_lock(args.state), state_lock(args.profile.with_name(args.profile.name + '.usage')):
        load_state(args.state, args.account)  # fail before opening browser if state is invalid
        prepare_profile(args.profile)
        async with async_playwright() as playwright:
            if args.background:
                context = await launch_hidden_context(playwright, args.profile)
            else:
                context = await playwright.chromium.launch_persistent_context(
                    user_data_dir=str(args.profile), headless=args.headless,
                    channel='chrome' if args.channel == 'chrome' else None,
                    viewport={'width': 1280, 'height': 900},
                )
            try:
                page = context.pages[0] if context.pages else await context.new_page()
                page.set_default_timeout(10000)
                if args.minimized:
                    await minimize_window(context, page)
                if args.login:
                    await page.goto(f'https://x.com/{args.account}', wait_until='domcontentloaded', timeout=30000)
                    print('请在专用浏览器中自行登录/完成验证。不要把密码或验证码发给脚本或助手。')
                    await asyncio.to_thread(input, '完成后在此终端按 Enter 关闭浏览器（脚本不读取输入值）：')
                    return 0
                browser_closed = asyncio.Event()
                context.on('close', lambda *_: browser_closed.set())
                failures = 0
                while True:
                    # Cached delivery is independent of the next X page request.
                    revision = pipeline_revision()
                    print(json.dumps(await process_cached(args), ensure_ascii=False))
                    # Discard any previous failed round's in-memory additions.
                    state = load_state(args.state, args.account)
                    round_started = monotonic()
                    interval_reader = (lambda: args.interval_override) if args.interval_override is not None else (lambda: load_scan_settings()['interval_seconds'])
                    current_interval = interval_reader()
                    try:
                        result = await asyncio.wait_for(collect_page(
                            page, state, max_scrolls=args.max_scrolls, scroll_wait=args.scroll_wait,
                            include_explicit_replies=args.include_explicit_replies,
                        ), timeout=args.round_timeout)
                    except (PageUnavailable, PlaywrightError, asyncio.TimeoutError) as exc:
                        if browser_closed.is_set() or page.is_closed():
                            print('专用浏览器已退出，交由守护器有限重启。', file=sys.stderr)
                            return 75
                        message = str(exc) or 'round_timeout: 本轮超过时限'
                        print(json.dumps({'status': 'error', 'message': message}, ensure_ascii=False), file=sys.stderr)
                        # Retry incomplete/changed DOM just like transient network failures.
                        # Explicit access barriers, redirects and unknown errors still fail closed.
                        retryable = ('http_error: HTTP 5', 'page_error:', 'dom_changed:', 'unreadable_page:')
                        stop = isinstance(exc, PageUnavailable) and not message.startswith(retryable)
                        if not args.poll or stop:
                            return 2
                        failures += 1
                        if failures >= 5:
                            print('连续临时失败 5 次，交由守护器重建专用浏览器后恢复采集；状态文件保持上一成功版本。', file=sys.stderr)
                            return 75
                        delay = min(3600, current_interval * 2 ** failures) + random.uniform(0, 15)
                        print(f'本轮未保存；{delay:.1f} 秒后重试。', file=sys.stderr)
                    else:
                        save_state(args.state, state, args.account)
                        # New durable records enter the same cached pipeline.
                        revision = pipeline_revision()
                        result.update(await process_cached(args))
                        print(json.dumps(result, ensure_ascii=False))
                        failures = 0
                        if not args.poll:
                            return 0
                    closed = await wait_between_rounds(args, browser_closed, round_started, interval_reader,
                                                       backoff=delay if failures else None, revision=revision)
                    if closed:
                        print('专用浏览器已退出，交由守护器有限重启。', file=sys.stderr)
                        return 75
            finally:
                await context.close()


async def run_with_signals(args):
    loop = asyncio.get_running_loop()
    task = asyncio.current_task()
    previous = signal.getsignal(signal.SIGTERM)
    loop.add_signal_handler(signal.SIGTERM, task.cancel)
    try:
        return await run(args)
    except asyncio.CancelledError:
        return 0
    finally:
        loop.remove_signal_handler(signal.SIGTERM)
        signal.signal(signal.SIGTERM, previous)


def main(argv=None):
    args = parse_args(argv)
    try:
        return asyncio.run(run_with_signals(args))
    except KeyboardInterrupt:
        print('已停止；仅完整成功的轮次会保存。', file=sys.stderr)
        return 130
    except PlaywrightError as exc:
        print(f'浏览器异常：{exc}', file=sys.stderr)
        return 75
    except (StateError, OSError, RuntimeError, ValueError) as exc:
        print(f'停止：{exc}', file=sys.stderr)
        return 2


if __name__ == '__main__':
    raise SystemExit(main())
