"""Read a bounded public timeline through the actual browser DOM."""
from __future__ import annotations

import asyncio
from collections import Counter
from time import monotonic
from urllib.parse import urlparse

from .dom import DISCOVER, EXTRACT, PAGE_SIGNALS
from .state import add_tweet, utc_now


class PageUnavailable(RuntimeError):
    pass


async def check_page(page) -> dict:
    location = urlparse(page.url)
    if location.scheme in ('http', 'https') and location.hostname not in ('x.com', 'www.x.com', 'twitter.com', 'www.twitter.com'):
        raise PageUnavailable('unexpected_redirect: 页面离开 X，停止读取')
    signals = await page.evaluate(PAGE_SIGNALS)
    path = page.url.split('?', 1)[0].rstrip('/')
    if signals['verification'] or '/account/access' in path:
        raise PageUnavailable('verification_required: 请在专用浏览器中手动完成验证；不自动绕过')
    if signals['login'] or '/i/flow/login' in path or path.endswith('/login'):
        raise PageUnavailable('login_required: 本次页面明确要求登录；公开可读页不需要登录')
    if signals['error']:
        raise PageUnavailable('page_error: X 返回错误、限流、账号不可用或受保护页面')
    return signals


async def scan_visible(page, state: dict, stats: Counter, seen: set[str], baseline: bool,
                       include_explicit_replies: bool = False, observed: dict | None = None) -> None:
    articles = page.locator('article')
    for article in await articles.all():
        if await article.evaluate('node => !!node.parentElement?.closest(\'article\')'):
            continue  # Nested quoted articles are not independent timeline entries.
        identity = await article.evaluate(DISCOVER, state['account']['handle'])
        stats['articles'] += 1
        if identity['kind'] == 'unrecognized':
            stats['unrecognized'] += 1
            continue
        stats['recognized'] += 1
        tweet_id = identity['id']
        if observed is not None and identity['kind'] == 'candidate':
            observed[tweet_id] = identity
        if tweet_id in seen:
            continue
        seen.add(tweet_id)
        # No tweetText or classification analysis for cached IDs, including edits.
        if tweet_id in state['tweets']:
            stats['existing'] += 1
            continue
        if identity['kind'] != 'candidate':
            stats[identity['kind']] += 1
            continue
        content = await article.evaluate(EXTRACT)
        if content.get('repost'):
            stats['repost'] += 1
            continue
        if content['reply_evidence'] and not include_explicit_replies:
            stats['explicit_replies_skipped'] += 1
            continue
        verified_identity = await article.evaluate(DISCOVER, state['account']['handle'])
        if verified_identity != identity:
            raise PageUnavailable('dom_changed: 读取正文期间推文节点已变更；本轮不保存')
        if add_tweet(state, identity, content, baseline):
            stats['added'] += 1


async def wait_for_stable_ids(page, account, budget):
    """Allow client hydration to replace initially cached rows; never read bodies."""
    deadline = monotonic() + min(3, budget)
    signature = None
    stable_since = monotonic()
    script = '(account) => {const discover=' + DISCOVER + ';return [...document.querySelectorAll("article")].filter(a=>!a.parentElement.closest("article")).map(a=>discover(a,account)).filter(i=>i.id).map(i=>i.id).sort();}'
    while True:
        current = await page.evaluate(script, account)
        now = monotonic()
        if current != signature:
            signature, stable_since = current, now
        if now - stable_since >= 0.75 or now >= deadline:
            return
        await asyncio.sleep(min(0.15, max(0, deadline - now)))


async def collect_page(page, state: dict, *, max_scrolls: int = 5, scroll_wait: float = 1.5,
                       readiness_timeout: float = 20,
                       include_explicit_replies: bool = False) -> dict:
    """Mutates state in memory only. Caller persists only after a successful round."""
    account = state['account']['handle']
    response = await page.goto(f'https://x.com/{account}', wait_until='domcontentloaded', timeout=30000)
    if response and response.status >= 400:
        raise PageUnavailable(f'http_error: HTTP {response.status}')
    if urlparse(page.url).path.rstrip('/').lower() != f'/{account.lower()}':
        await check_page(page)
        raise PageUnavailable('unexpected_redirect: 未停留在目标账号页面')
    deadline = monotonic() + readiness_timeout
    while True:
        signals = await check_page(page)
        if await page.locator('article').count() or signals['empty']:
            break
        if monotonic() >= deadline:
            raise PageUnavailable('unreadable_page: 未出现可识别时间线；不能视为无新推文')
        await asyncio.sleep(0.5)
    if not signals['empty']:
        await wait_for_stable_ids(page, account, readiness_timeout)
    baseline = state['baseline_completed_at'] is None
    stats = Counter()
    seen: set[str] = set()
    observed = {}
    stagnant = 0
    scroll_stop_reason = 'scroll_limit'
    for step in range(max_scrolls + 1):
        await check_page(page)
        before = len(seen)
        await scan_visible(page, state, stats, seen, baseline, include_explicit_replies, observed)
        stagnant = stagnant + 1 if step and len(seen) == before else 0
        if stagnant >= 2:
            scroll_stop_reason = 'no_new_ids'
            break
        if signals['empty'] or step == max_scrolls:
            break
        await page.evaluate('window.scrollBy(0, Math.max(600, window.innerHeight * 0.8))')
        await asyncio.sleep(scroll_wait)
    final_signals = await check_page(page)
    if not stats['recognized'] and not final_signals['empty']:
        raise PageUnavailable('dom_changed: 没有识别到外层推文时间链接；拒绝报告成功')
    finished = utc_now()
    if baseline:
        state['baseline_completed_at'] = finished
    state['last_success_at'] = finished
    latest_id = max(observed, key=int) if observed else None
    latest = state['tweets'].get(latest_id, observed.get(latest_id, {}))
    guest_layout = any(identity.get('layout') == 'public_guest' for identity in observed.values())
    limited = bool(final_signals.get('preview_limited') or (guest_layout and final_signals.get('guest_prompt')))
    state['scan_observation'] = {
        'checked_at': finished, 'coverage': 'public_preview' if limited else 'visible_only',
        'unique_posts': len(observed), 'new_posts': stats['added'],
        'latest_visible_id': latest_id, 'latest_visible_at': latest.get('published_at'),
        'scrolls_performed': step, 'scroll_stop_reason': scroll_stop_reason,
        'warning': ('X 当前显示公开预览，无法确认已覆盖最新推文；只监控页面实际展示的内容。' if limited else ''),
    }
    return {'status': 'ok', 'baseline_round': baseline, 'scrolls_performed': step,
            'coverage': state['scan_observation']['coverage'], 'unique_posts': len(observed),
            'latest_visible_id': latest_id, **stats}
