import asyncio
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

from monitor import parse_args, run, wait_between_rounds
from x_monitor.collector import PageUnavailable


class MonitorPipelineTests(unittest.IsolatedAsyncioTestCase):
    async def test_cached_delivery_runs_even_when_x_returns_503(self):
        with tempfile.TemporaryDirectory() as folder:
            args = parse_args(['--once', '--profile', str(Path(folder) / 'profile'),
                               '--state', str(Path(folder) / 'tweets.json')])
            page = MagicMock()
            page.is_closed.return_value = False
            context = MagicMock()
            context.pages = [page]
            context.close = AsyncMock()
            engine = MagicMock()
            engine.chromium.launch_persistent_context = AsyncMock(return_value=context)
            playwright = MagicMock()
            playwright.__aenter__ = AsyncMock(return_value=engine)
            playwright.__aexit__ = AsyncMock(return_value=False)
            with patch('monitor.async_playwright', return_value=playwright), \
                 patch('monitor.collect_page', new=AsyncMock(side_effect=PageUnavailable('http_error: HTTP 503'))), \
                 patch('monitor.load_config', return_value=None), \
                 patch('monitor.load_delivery_configs', return_value=[{'target_id': 'new-target'}]), \
                 patch('monitor.deliver_pending', return_value={'sent': 1}) as deliver:
                result = await run(args)
                self.assertEqual(result, 2)  # X failure is still reported honestly.
                deliver.assert_called_once()  # Cached work is NOT gated on X success.

    async def test_due_model_retry_uses_cached_pipeline_during_x_backoff(self):
        closed = asyncio.Event()
        async def process(args):
            closed.set()
            return {'analyzed': 1}
        with patch('monitor.pipeline_revision', return_value='unchanged'), \
             patch('monitor.model_work_due', return_value=True), \
             patch('monitor.process_cached', side_effect=process) as cached:
            result = await wait_between_rounds('args', closed, 0, lambda: 60,
                                               backoff=300, revision='unchanged')
        self.assertTrue(result)  # Only browser closure interrupts the X backoff.
        cached.assert_awaited_once_with('args')

    async def test_webhook_change_wakes_cached_work_without_shortening_x_backoff(self):
        closed = asyncio.Event()
        calls = []
        async def process(args):
            calls.append(args)
            closed.set()
            return {'sent': 1}
        with patch('monitor.delivery_revision', return_value=2), \
             patch('monitor.process_cached', side_effect=process):
            result = await wait_between_rounds('args', closed, 0, lambda: 60,
                                               backoff=300, revision=1)
        self.assertTrue(result)  # Closure, not a premature X retry.
        self.assertEqual(calls, ['args'])


if __name__ == '__main__':
    unittest.main()
