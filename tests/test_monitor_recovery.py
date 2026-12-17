"""Exercise the real polling loop without X requests, model calls or delivery."""
import asyncio
import io
import tempfile
import unittest
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

from playwright.async_api import Error as PlaywrightError

from monitor import parse_args, run
from supervisor import WINDOW, restart_decision
from x_monitor.collector import PageUnavailable


@contextmanager
def polling_harness(folder, collector, *, poll=True):
    args = parse_args(['--poll' if poll else '--once', '--background', '--interval', '60',
                       '--profile', str(Path(folder) / 'profile'),
                       '--state', str(Path(folder) / 'tweets.json')])
    page = MagicMock()
    page.is_closed.return_value = False
    context = MagicMock()
    context.pages = [page]
    context.close = AsyncMock()
    playwright = MagicMock()
    playwright.__aenter__ = AsyncMock()
    playwright.__aexit__ = AsyncMock(return_value=False)
    with patch('monitor.async_playwright', return_value=playwright), \
         patch('monitor.launch_hidden_context', new=AsyncMock(return_value=context)), \
         patch('monitor.collect_page', new=AsyncMock(side_effect=collector)) as collect, \
         patch('monitor.process_cached', new=AsyncMock(return_value={})) as cached, \
         patch('monitor.wait_between_rounds', new=AsyncMock(return_value=False)) as wait, \
         patch('monitor.random.uniform', return_value=0), \
         patch('sys.stdout', new=io.StringIO()), patch('sys.stderr', new=io.StringIO()):
        yield args, collect, cached, wait, context


class MonitorRecoveryTests(unittest.IsolatedAsyncioTestCase):
    async def test_transient_failure_retries_without_saving_partial_round(self):
        for message in (
            'dom_changed: 没有识别到外层推文时间链接；拒绝报告成功',
            'dom_changed: 读取正文期间推文节点已变更；本轮不保存',
            'unreadable_page: 未出现可识别时间线；不能视为无新推文',
        ):
            with self.subTest(message=message), tempfile.TemporaryDirectory() as folder:
                attempts = 0

                async def collect(_page, state, **_kwargs):
                    nonlocal attempts
                    attempts += 1
                    if attempts == 1:
                        state['failed_round_marker'] = True
                        raise PageUnavailable(message)
                    self.assertNotIn('failed_round_marker', state)
                    return {'status': 'ok'}

                with polling_harness(folder, collect) as (args, collect_mock, cached, wait, context):
                    wait.side_effect = [False, True]  # Close only AFTER recovery is observed.
                    result = await run(args)
                    self.assertEqual(collect_mock.await_count, 2)
                    self.assertEqual(result, 75)
                    self.assertEqual(wait.call_args_list[0].kwargs['backoff'], 120)
                    self.assertIsNone(wait.call_args_list[1].kwargs['backoff'])
                    self.assertNotIn('failed_round_marker', args.state.read_text())
                    context.close.assert_awaited_once()

    async def test_exhausted_transient_retries_request_browser_restart_not_stop_latch(self):
        for error in (
            PageUnavailable('dom_changed: 没有识别到外层推文时间链接；拒绝报告成功'),
            PageUnavailable('unreadable_page: 未出现可识别时间线'),
            PageUnavailable('http_error: HTTP 503'),
            PageUnavailable('page_error: X 返回错误'),
            PlaywrightError('隐藏页面协议等待超时。'),
            PlaywrightError('隐藏页面加载失败：net::ERR_NAME_NOT_RESOLVED'),
            asyncio.TimeoutError(),
        ):
            with self.subTest(error=str(error)), tempfile.TemporaryDirectory() as folder:
                with polling_harness(folder, error) as (args, collect, cached, wait, context):
                    result = await run(args)
                    self.assertEqual(result, 75)
                    self.assertEqual(restart_decision(result), 'restart')
                    self.assertEqual(collect.await_count, 5)
                    self.assertEqual(cached.await_count, 5)
                    delays = [call.kwargs['backoff'] for call in wait.call_args_list]
                    self.assertEqual(delays, [120, 240, 480, 960])
                    # Even the minimum interval spaces these restarts outside the
                    # supervisor's crash-loop window; transient outages can recover later.
                    self.assertGreaterEqual(sum(delays), WINDOW)
                    self.assertFalse(args.state.exists())
                    context.close.assert_awaited_once()

    async def test_success_resets_consecutive_failure_budget(self):
        outcomes = ([PageUnavailable('dom_changed: missing header')] * 4 + [{'status': 'ok'}]) * 2
        with tempfile.TemporaryDirectory() as folder:
            with polling_harness(folder, outcomes) as (args, collect, cached, wait, context):
                wait.side_effect = [False] * 9 + [True]
                await run(args)
                self.assertEqual(collect.await_count, 10)
                self.assertEqual([call.kwargs['backoff'] for call in wait.call_args_list],
                                 [120, 240, 480, 960, None] * 2)

    async def test_access_and_unknown_errors_still_stop_without_retry(self):
        for message in (
            'login_required: 请登录', 'verification_required: 请完成验证',
            'http_error: HTTP 403', 'http_error: HTTP 429', 'http_error: HTTP 404',
            'unexpected_redirect: 页面离开 X', 'unknown_failure: fail closed',
        ):
            with self.subTest(message=message), tempfile.TemporaryDirectory() as folder:
                with polling_harness(folder, PageUnavailable(message)) as (args, collect, cached, wait, context):
                    self.assertEqual(await run(args), 2)
                    collect.assert_awaited_once()
                    wait.assert_not_awaited()
                    self.assertFalse(args.state.exists())
                    context.close.assert_awaited_once()

    async def test_once_failure_does_not_start_polling(self):
        with tempfile.TemporaryDirectory() as folder:
            with polling_harness(folder, PageUnavailable('dom_changed: missing header'), poll=False) as harness:
                args, collect, cached, wait, context = harness
                self.assertEqual(await run(args), 2)
                collect.assert_awaited_once()
                wait.assert_not_awaited()


if __name__ == '__main__':
    unittest.main()
