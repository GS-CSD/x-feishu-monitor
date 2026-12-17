import asyncio
from collections import Counter
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

from playwright.async_api import async_playwright

import monitor
from x_monitor.collector import scan_visible
from x_monitor.hidden_browser import HiddenPage, launch_hidden_context
from x_monitor.state import new_state


class HiddenBrowserTests(unittest.TestCase):
    def test_background_cli_is_explicit_and_supervisor_uses_it(self):
        with tempfile.TemporaryDirectory() as directory:
            args = monitor.parse_args(['--background', '--profile', directory])
            self.assertTrue(args.background)
            self.assertFalse(args.headless or args.minimized)
        import supervisor
        with patch.object(supervisor.sys, 'argv', ['supervisor.py']), patch.object(supervisor, 'supervise', return_value=0) as run:
            supervisor.main()
        self.assertIn('--background', run.call_args.args[0])
        self.assertNotIn('--minimized', run.call_args.args[0])

    def test_iframe_cannot_replace_main_document_http_status(self):
        class Session:
            def on(self, *args):
                pass
        class Context:
            session = Session()
        page = HiddenPage(Context(), 'target', 'session')
        page.main_frame_id = 'main'
        def receive(frame, status):
            import json
            page.receive({'sessionId': 'session', 'message': json.dumps({
                'method': 'Network.responseReceived', 'params': {'type': 'Document', 'frameId': frame, 'response': {'status': status}}})})
        receive('main', 403)
        receive('iframe', 200)
        self.assertEqual(page.document_status, 403)

    def test_real_hidden_page_reuses_dom_parser_and_cleans_up_without_visible_targets(self):
        asyncio.run(self.check_hidden())

    def test_bootstrap_has_no_site_or_account_permissions(self):
        import json
        manifest = json.loads((Path(__file__).resolve().parents[1] / 'x_monitor/browser_bootstrap/manifest.json').read_text())
        self.assertEqual(manifest['permissions'], ['offscreen'])
        self.assertNotIn('host_permissions', manifest)
        self.assertNotIn('content_scripts', manifest)

    def test_existing_profile_can_restart_without_an_initial_visible_target(self):
        async def check():
            with tempfile.TemporaryDirectory() as directory:
                async with async_playwright() as playwright:
                    for _ in range(2):
                        context = await launch_hidden_context(playwright, Path(directory))
                        try:
                            self.assertEqual(sum(len(c.pages) for c in context.browser.contexts), 0)
                            targets = (await context.session.send('Target.getTargets'))['targetInfos']
                            self.assertTrue(any(t['url'].startswith('chrome-extension://') and t['url'].endswith('/blank.html') for t in targets))
                        finally:
                            await context.close()
        asyncio.run(check())

    def test_worker_pipe_closure_stops_its_browser(self):
        async def check():
            with tempfile.TemporaryDirectory() as directory:
                async with async_playwright() as playwright:
                    context = await launch_hidden_context(playwright, Path(directory))
                    try:
                        context.process.stdin.close()
                        await asyncio.wait_for(asyncio.to_thread(context.process.wait), timeout=8)
                        for _ in range(20):
                            if context.closed:
                                break
                            await asyncio.sleep(0.1)
                        self.assertTrue(context.closed)
                        self.assertTrue(context.pages[0].is_closed())
                    finally:
                        await context.close()
        asyncio.run(check())

    async def check_hidden(self):
        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                self.send_response(503)
                self.end_headers()
                self.wfile.write(b'<html><body>Unavailable</body></html>')
            def log_message(self, *args):
                pass
        server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            with tempfile.TemporaryDirectory() as directory:
                async with async_playwright() as playwright:
                    context = await launch_hidden_context(playwright, Path(directory))
                    process = context.process
                    try:
                        self.assertEqual(sum(len(c.pages) for c in context.browser.contexts), 0)
                        target = (await context.session.send('Target.getTargetInfo', {'targetId': context.pages[0].target_id}))['targetInfo']
                        self.assertEqual(target['type'], 'other')
                        page = context.pages[0]
                        page.set_default_timeout(10000)
                        state = new_state('example_account')
                        fixture = (Path(__file__).parent / 'fixtures/public_timeline.html').read_text()
                        await page.set_content(fixture)
                        stats = Counter()
                        await scan_visible(page, state, stats, set(), True, include_explicit_replies=False)
                        self.assertGreater(stats['recognized'], 0)
                        self.assertGreater(len(state['tweets']), 0)
                        response = await page.goto(f'http://127.0.0.1:{server.server_port}/', timeout=5000)
                        self.assertEqual(response.status, 503)
                        closed = asyncio.Event()
                        context.on('close', closed.set)
                    finally:
                        await context.close()
                    self.assertIsNotNone(process.poll())
                    self.assertTrue(closed.is_set())
                    self.assertTrue(page.is_closed())
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=3)


if __name__ == '__main__':
    unittest.main()
