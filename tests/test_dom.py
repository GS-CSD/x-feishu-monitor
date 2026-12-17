import os
import unittest
from collections import Counter
from pathlib import Path

from playwright.async_api import async_playwright

from x_monitor.collector import PageUnavailable, check_page, collect_page, scan_visible
from x_monitor.dom import DISCOVER
from x_monitor.state import new_state

ROOT = Path(__file__).resolve().parents[1]
os.environ.setdefault('PLAYWRIGHT_BROWSERS_PATH', str(ROOT / '.playwright-browsers'))
FIXTURE = (ROOT / 'tests' / 'fixtures' / 'timeline.html').read_text()


class DOMTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.playwright = await async_playwright().start()
        self.browser = await self.playwright.chromium.launch(headless=True)
        self.page = await self.browser.new_page()
        # Fixtures cannot accidentally access the network.
        await self.page.route('**/*', lambda route: route.fulfill(body=FIXTURE, content_type='text/html'))
        await self.page.set_content(FIXTURE)

    async def asyncTearDown(self):
        await self.browser.close()
        await self.playwright.stop()

    async def test_id_dedup_nested_quote_pin_unordered_and_reposts(self):
        state, stats = new_state('example_account'), Counter()
        await scan_visible(self.page, state, stats, set(), True)
        self.assertEqual(set(state['tweets']), {'100', '200', '300'})
        self.assertEqual(state['tweets']['300']['text'], 'My quote commentary')
        self.assertEqual(state['tweets']['300']['post_kind'], 'quote')
        self.assertTrue(all(tweet['baseline'] for tweet in state['tweets'].values()))
        self.assertEqual(stats['added'], 3)
        self.assertEqual(stats['other_author'], 1)
        self.assertEqual(stats['repost'], 1)
        self.assertEqual(stats['explicit_replies_skipped'], 1)
        self.assertEqual(stats['unrecognized'], 1)

    async def test_existing_id_skips_text_extraction_even_if_text_throws(self):
        state = new_state('example_account')
        await scan_visible(self.page, state, Counter(), set(), True)
        original = state['tweets']['300']['text']
        await self.page.evaluate('''() => {
            document.querySelectorAll('[data-testid="tweetText"]').forEach(n => {
                Object.defineProperty(n, 'innerText', {get() {throw Error('text was read');}});
            });
        }''')
        # Isolate cached articles: any EXTRACT call would throw.
        await self.page.evaluate('''() => {
            document.querySelectorAll('article').forEach(n => {
                if (!['pinned','quote','out-of-order','duplicate'].includes(n.dataset.case)) n.remove();
            });
        }''')
        stats = Counter()
        await scan_visible(self.page, state, stats, set(), False)
        self.assertEqual(stats['existing'], 3)
        self.assertEqual(state['tweets']['300']['text'], original)

    async def test_public_page_without_testids_or_time_needs_no_login(self):
        await self.page.set_content((ROOT / 'tests/fixtures/public_timeline.html').read_text())
        await check_page(self.page)
        state = new_state('example_account')
        await scan_visible(self.page, state, Counter(), set(), True)
        self.assertEqual(set(state['tweets']), {'1900000012582912000', '1900000008388608000'})
        original = state['tweets']['1900000012582912000']
        self.assertEqual(original['text'], 'Public original text')
        self.assertEqual(original['post_kind'], 'original')
        self.assertEqual(original['published_at_source'], 'snowflake_id')
        self.assertEqual(original['published_at_display'], '56分钟')
        quote = state['tweets']['1900000008388608000']
        self.assertEqual(quote['post_kind'], 'quote')
        self.assertEqual(quote['text'], 'Outer quote commentary')

    async def test_public_article_role_matches_live_guest_layout(self):
        # 2026-12-14: X changed the outer guest navigation frame's role from
        # link to article. Keep all identity/author/timestamp checks intact.
        html = (ROOT / 'tests/fixtures/public_timeline.html').read_text()
        html = html.replace('role="link" data-href=', 'role="article" data-href=')
        await self.page.set_content(html)
        state, stats = new_state('example_account'), Counter()
        await scan_visible(self.page, state, stats, set(), True)
        self.assertEqual(set(state['tweets']), {'1900000012582912000', '1900000008388608000'})
        self.assertEqual(state['tweets']['1900000012582912000']['text'], 'Public original text')
        self.assertEqual(state['tweets']['1900000008388608000']['text'], 'Outer quote commentary')
        self.assertEqual(state['tweets']['1900000008388608000']['post_kind'], 'quote')

    async def test_guest_article_role_still_rejects_unverified_identities(self):
        html = (ROOT / 'tests/fixtures/public_timeline.html').read_text()
        html = html.replace('role="link" data-href=', 'role="article" data-href=')
        for mutation in (
            "n.parentElement.removeAttribute('data-navigation-stop')",
            "n.parentElement.setAttribute('role','button')",
            "n.parentElement.setAttribute('data-slot','embedded-tweet-frame')",
            "n.querySelector('a[data-base-ui-tooltip-trigger]').href='/example_account/status/999'",
            "n.querySelectorAll('[data-anchor-to-hovered-child] a').forEach(a=>a.href='/other')",
            "n.querySelector('a[data-base-ui-tooltip-trigger]').after(n.querySelector('a[data-base-ui-tooltip-trigger]').cloneNode(true))",
        ):
            with self.subTest(mutation=mutation):
                await self.page.set_content(html)
                article = self.page.locator('article').first
                await article.evaluate('(n) => {' + mutation + '}')
                self.assertEqual((await article.evaluate(DISCOVER, 'example_account'))['kind'], 'unrecognized')

    async def test_nested_article_is_never_an_independent_tweet(self):
        await self.page.locator('[data-case="quote"] [data-testid="quoteTweet"]').evaluate('''node => {
            const nested = document.createElement('article');
            nested.dataset.testid = 'tweet';
            nested.innerHTML = node.innerHTML;
            node.replaceChildren(nested);
        }''')
        state = new_state('example_account')
        await scan_visible(self.page, state, Counter(), set(), True)
        self.assertEqual(set(state['tweets']), {'100', '200', '300'})
        self.assertEqual(state['tweets']['300']['text'], 'My quote commentary')

    async def test_unknown_and_ambiguous_header_do_not_fallback_to_other_links(self):
        article = self.page.locator('[data-case="unknown"]')
        self.assertEqual((await article.evaluate(DISCOVER, 'example_account'))['kind'], 'unrecognized')
        await self.page.locator('[data-case="pinned"]').evaluate('''n => {
            n.insertAdjacentHTML('beforeend', '<div data-testid="User-Name"><a href="/example_account/status/888"><time>now</time></a></div>');
        }''')
        result = await self.page.locator('[data-case="pinned"]').evaluate(DISCOVER, 'example_account')
        self.assertEqual(result['kind'], 'unrecognized')

    async def test_reply_option_is_explicit_not_guessed_from_text(self):
        state = new_state('example_account')
        await scan_visible(self.page, state, Counter(), set(), True, True)
        self.assertEqual(state['tweets']['600']['reply_classification'], 'explicit_reply')
        self.assertEqual(state['tweets']['100']['reply_classification'], 'unknown')

    async def test_login_verification_error_and_normal_text(self):
        await check_page(self.page)  # Fixture includes an error phrase inside a tweet.
        await self.page.evaluate('''() => {
            const script = document.createElement('script');
            script.type = 'application/json';
            script.textContent = '{"message":"Something went wrong; verify you are human"}';
            document.body.append(script);
        }''')
        await check_page(self.page)  # Hidden app/localization bundles are not page errors.
        for html, message in [
            ('<input autocomplete="username">', 'login_required'),
            ('<div>Verify you are human</div>', 'verification_required'),
            ('<div data-testid="error-detail">Something went wrong. Try again.</div>', 'page_error'),
            ('<div>These posts are protected</div>', 'page_error'),
        ]:
            await self.page.set_content(html)
            with self.subTest(message=message):
                with self.assertRaisesRegex(PageUnavailable, message):
                    await check_page(self.page)

    async def test_bounded_round_baseline_then_no_new(self):
        state = new_state('example_account')
        result = await collect_page(self.page, state, max_scrolls=1, scroll_wait=0.01)
        self.assertTrue(result['baseline_round'])
        self.assertEqual(result['added'], 3)
        baseline_time = state['baseline_completed_at']
        result = await collect_page(self.page, state, max_scrolls=0)
        self.assertFalse(result['baseline_round'])
        self.assertEqual(result.get('added', 0), 0)
        self.assertEqual(state['baseline_completed_at'], baseline_time)
        await self.page.locator('[data-case="pinned"]').evaluate('''node => {
            const anchor = node.querySelector('[data-testid="User-Name"] a');
            anchor.href = '/example_account/status/700';
        }''')
        await scan_visible(self.page, state, Counter(), set(), False)
        self.assertFalse(state['tweets']['700']['baseline'])
        self.assertTrue(state['tweets']['100']['baseline'])

    async def test_waits_for_late_hydrated_newest_tweet(self):
        html = FIXTURE + '''<script>setTimeout(() => {
          const node=document.querySelector('[data-case="pinned"]').cloneNode(true);
          node.querySelector('[data-testid="User-Name"] a').href='/example_account/status/700';
          node.querySelector('time').setAttribute('datetime','2026-12-07T00:00:00Z');
          document.body.prepend(node);
        }, 200);</script>'''
        await self.page.unroute('**/*')
        await self.page.route('**/*', lambda route: route.fulfill(body=html, content_type='text/html'))
        state = new_state('example_account')
        await collect_page(self.page, state, max_scrolls=0)
        self.assertIn('700', state['tweets'])

    async def test_public_preview_is_reported_without_forcing_login_or_discarding_tweets(self):
        html = (ROOT / 'tests/fixtures/public_timeline.html').read_text() + '<aside>登录或注册 X 查看最新动态并加入对话</aside>'
        await self.page.unroute('**/*')
        await self.page.route('**/*', lambda route: route.fulfill(body=html, content_type='text/html'))
        state = new_state('example_account')
        result = await collect_page(self.page, state, max_scrolls=0)
        self.assertEqual(result['status'], 'ok')
        self.assertEqual(state['scan_observation']['coverage'], 'public_preview')
        self.assertEqual(state['scan_observation']['unique_posts'], 2)
        self.assertEqual(state['scan_observation']['latest_visible_id'], '1900000012582912000')
        self.assertIn('无法确认', state['scan_observation']['warning'])

    async def test_scroll_stops_after_repeated_identical_batches(self):
        state = new_state('example_account')
        result = await collect_page(self.page, state, max_scrolls=5, scroll_wait=0.01)
        self.assertEqual(result['scrolls_performed'], 2)
        self.assertEqual(state['scan_observation']['scroll_stop_reason'], 'no_new_ids')

    async def test_unreadable_empty_and_drift_are_distinguished(self):
        for html, outcome in [
            ('<main>Loading...</main>', 'unreadable_page'),
            ('<article data-testid="tweet"><a href="/example_account/status/999">no time</a></article>', 'dom_changed'),
            ('<div data-testid="emptyState">Hasn\'t posted</div>', 'ok'),
        ]:
            await self.page.unroute('**/*')
            await self.page.route('**/*', lambda route: route.fulfill(body=html, content_type='text/html'))
            state = new_state('example_account')
            with self.subTest(outcome=outcome):
                if outcome == 'ok':
                    self.assertEqual((await collect_page(self.page, state, max_scrolls=0))['status'], 'ok')
                else:
                    with self.assertRaisesRegex(PageUnavailable, outcome):
                        await collect_page(self.page, state, max_scrolls=0, readiness_timeout=0.01)
                    self.assertIsNone(state['baseline_completed_at'])


if __name__ == '__main__':
    unittest.main()
