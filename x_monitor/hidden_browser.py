"""Normal Chromium with a CDP hidden target: no visible tabs or windows, no spoofing.

Adapts only the small Page/Locator surface used by collector.py. Business DOM
scripts, deduplication, state and delivery are shared with ordinary Playwright.
"""
from __future__ import annotations

import asyncio
import json
import os
import signal
import socket
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

from playwright.async_api import Error as BrowserError


def browser_host(executable, profile, port):
    """Keep Chrome tied to the worker's pipe, including when the worker is killed.

    The host and browser share a private process group. EOF means the worker is
    gone, so this host closes only its own Chrome, never a personal browser.
    """
    import select
    stopping = False
    def stop(*_):
        nonlocal stopping
        stopping = True
    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    bootstrap = Path(__file__).resolve().parent / 'browser_bootstrap'
    arguments = [executable, '--user-data-dir=' + profile, '--load-extension=' + str(bootstrap),
                 '--no-startup-window', '--no-first-run', '--no-default-browser-check',
                 '--hide-crash-restore-bubble', '--enable-automation',
                 '--remote-debugging-address=127.0.0.1', '--remote-debugging-port=' + str(port)]
    child = subprocess.Popen(arguments, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        while not stopping and child.poll() is None:
            readable, _, _ = select.select([sys.stdin.buffer], [], [], 0.25)
            if readable and not os.read(sys.stdin.fileno(), 1):
                break
    finally:
        if child.poll() is None:
            child.terminate()
        try:
            child.wait(timeout=5)
        except subprocess.TimeoutExpired:
            child.kill()
            child.wait()


async def stop_process(process):
    if process is None:
        return
    if process.stdin and not process.stdin.closed:
        process.stdin.close()
    try:
        os.killpg(process.pid, signal.SIGTERM)
    except ProcessLookupError:
        return
    try:
        await asyncio.to_thread(process.wait, timeout=5)
    except subprocess.TimeoutExpired:
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        await asyncio.to_thread(process.wait)


class HiddenContext:
    def __init__(self, browser, session, process):
        self.browser, self.session, self.process = browser, session, process
        self.callbacks = []
        self.pages = []
        self.closed = False
        browser.on('disconnected', lambda *_: self.mark_closed())

    def on(self, event, callback):
        if event == 'close':
            self.callbacks.append(callback)

    def mark_closed(self):
        if self.closed:
            return
        self.closed = True
        for page in self.pages:
            page.closed = True
            for future in page.pending.values():
                if not future.done():
                    future.set_exception(BrowserError('隐藏后台页面已关闭。'))
        for callback in self.callbacks:
            callback()

    async def close(self):
        try:
            if self.pages and not self.closed:
                await self.session.send('Target.closeTarget', {'targetId': self.pages[0].target_id})
        except BrowserError:
            pass
        finally:
            self.mark_closed()
            # Browser is verified as our own at launch, never an arbitrary user browser.
            try:
                await self.browser.close()
            except BrowserError:
                pass
            await stop_process(self.process)


class HiddenPage:
    def __init__(self, context, target_id, session_id):
        self.context, self.target_id, self.session_id = context, target_id, session_id
        self.closed = False
        self.url = 'about:blank'
        self.timeout = 10
        self.sequence = 0
        self.pending = {}
        self.loaded = asyncio.Event()
        self.document_status = None
        self.main_frame_id = None
        context.session.on('Target.receivedMessageFromTarget', self.receive)
        context.session.on('Target.detachedFromTarget', self.detached)

    def detached(self, event):
        if event.get('sessionId') == self.session_id:
            self.closed = True
            self.context.mark_closed()
            for future in self.pending.values():
                if not future.done():
                    future.set_exception(BrowserError('隐藏后台页面已关闭。'))

    def receive(self, event):
        if event.get('sessionId') != self.session_id:
            return
        try:
            message = json.loads(event['message'])
        except (KeyError, ValueError):
            return
        if 'id' in message:
            future = self.pending.get(message['id'])
            if future and not future.done():
                if 'error' in message:
                    future.set_exception(BrowserError('隐藏页面协议调用失败。'))
                else:
                    future.set_result(message.get('result', {}))
            return
        method, params = message.get('method'), message.get('params', {})
        if method == 'Page.domContentEventFired':
            self.loaded.set()
        if method == 'Page.frameNavigated' and not params.get('frame', {}).get('parentId'):
            self.url = params['frame']['url']
            self.main_frame_id = params['frame']['id']
        if method == 'Network.responseReceived' and params.get('type') == 'Document' and params.get('frameId') == self.main_frame_id:
            self.document_status = int(params['response']['status'])

    async def command(self, method, params=None):
        if self.is_closed():
            raise BrowserError('隐藏后台页面已关闭。')
        self.sequence += 1
        request_id = self.sequence
        future = asyncio.get_running_loop().create_future()
        self.pending[request_id] = future
        try:
            await self.context.session.send('Target.sendMessageToTarget', {
                'sessionId': self.session_id,
                'message': json.dumps({'id': request_id, 'method': method, 'params': params or {}}),
            })
            return await asyncio.wait_for(future, timeout=self.timeout)
        except asyncio.TimeoutError:
            raise BrowserError('隐藏页面协议等待超时。') from None
        finally:
            self.pending.pop(request_id, None)

    def set_default_timeout(self, milliseconds):
        self.timeout = milliseconds / 1000

    def is_closed(self):
        return self.closed or self.context.closed or self.context.process.poll() is not None

    async def goto(self, url, *, wait_until='domcontentloaded', timeout=30000):
        if wait_until != 'domcontentloaded':
            raise BrowserError('隐藏页面仅支持 DOMContentLoaded 等待。')
        self.loaded.clear()
        self.document_status = None
        result = await self.command('Page.navigate', {'url': url})
        if result.get('errorText'):
            raise BrowserError('隐藏页面加载失败：' + result['errorText'])
        try:
            await asyncio.wait_for(self.loaded.wait(), timeout=timeout / 1000)
        except asyncio.TimeoutError:
            raise BrowserError('隐藏页面加载超过时限。') from None
        self.url = await self.evaluate('location.href')
        if self.document_status is None and url.startswith(('http://', 'https://')):
            raise BrowserError('隐藏页面未取得主文档 HTTP 状态，不能视为成功。')
        return SimpleNamespace(status=self.document_status or 0)

    @staticmethod
    def value(result):
        if result.get('exceptionDetails'):
            raise BrowserError('隐藏页面 DOM 执行失败。')
        return result.get('result', {}).get('value')

    async def evaluate(self, expression, arg=None):
        # Source is always trusted project code; arguments are encoded, not interpolated as code.
        script = f'(() => {{const fn=({expression});return typeof fn==="function"?fn({json.dumps(arg)}):fn;}})()'
        return self.value(await self.command('Runtime.evaluate', {'expression': script, 'returnByValue': True, 'awaitPromise': True}))

    def locator(self, selector):
        return HiddenLocator(self, selector)

    async def set_content(self, html):
        """Used only for the offline contract test; never writes into X pages."""
        await self.evaluate('(html) => { document.documentElement.innerHTML = html; }', html)


class HiddenLocator:
    def __init__(self, page, selector, object_id=None):
        self.page, self.selector, self.object_id = page, selector, object_id

    async def count(self):
        return await self.page.evaluate('(selector) => document.querySelectorAll(selector).length', self.selector)

    async def all(self):
        # One scanner owns this page; each visible batch releases the previous DOM handles.
        await self.page.command('Runtime.releaseObjectGroup', {'objectGroup': 'x-monitor-dom'})
        result = await self.page.command('Runtime.evaluate', {
            'expression': 'Array.from(document.querySelectorAll(' + json.dumps(self.selector) + '))',
            'returnByValue': False, 'objectGroup': 'x-monitor-dom',
        })
        if result.get('exceptionDetails'):
            raise BrowserError('隐藏页面 DOM 查询失败。')
        array_id = result.get('result', {}).get('objectId')
        if not array_id:
            raise BrowserError('隐藏页面未返回 DOM 句柄。')
        properties = await self.page.command('Runtime.getProperties', {'objectId': array_id, 'ownProperties': True})
        return [HiddenLocator(self.page, self.selector, prop['value']['objectId'])
                for prop in properties.get('result', [])
                if prop.get('name', '').isdigit() and prop.get('value', {}).get('objectId')]

    async def evaluate(self, expression, arg=None):
        if not self.object_id:
            raise BrowserError('隐藏页面需要先枚举 DOM 节点。')
        result = await self.page.command('Runtime.callFunctionOn', {
            'objectId': self.object_id, 'functionDeclaration': f'function(arg) {{return ({expression})(this,arg);}}',
            'arguments': [{'value': arg}], 'returnByValue': True, 'awaitPromise': True,
        })
        return self.page.value(result)


async def launch_hidden_context(playwright, profile):
    process = None
    browser = None
    verified = False
    try:
        # Chromium hidden targets require an explicit nonzero debugging port (not pipe/port=0).
        with socket.socket() as sock:
            sock.bind(('127.0.0.1', 0))
            port = sock.getsockname()[1]
        arguments = [sys.executable, '-m', 'x_monitor.hidden_browser', '--host',
                     playwright.chromium.executable_path, str(profile), str(port)]
        process = subprocess.Popen(arguments, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL,
                                   stderr=subprocess.DEVNULL, start_new_session=True,
                                   cwd=Path(__file__).resolve().parents[1])
        deadline = asyncio.get_running_loop().time() + 15
        while asyncio.get_running_loop().time() < deadline:
            if process.poll() is not None:
                raise BrowserError('隐藏浏览器启动失败。')
            try:
                browser = await playwright.chromium.connect_over_cdp(f'http://127.0.0.1:{port}', timeout=1000)
                break
            except BrowserError:
                await asyncio.sleep(0.1)
        if browser is None:
            raise BrowserError('隐藏浏览器本机连接超时。')
        session = await browser.new_browser_cdp_session()
        command_line = (await session.send('Browser.getBrowserCommandLine')).get('arguments', [])
        if ('--user-data-dir=' + str(profile) not in command_line
                or '--remote-debugging-port=' + str(port) not in command_line
                or '--no-startup-window' not in command_line
                or '--load-extension=' + str(Path(__file__).resolve().parent / 'browser_bootstrap') not in command_line):
            raise BrowserError('无法确认浏览器属于本项目，拒绝连接。')
        verified = True
        if any(context.pages for context in browser.contexts):
            raise BrowserError('出现非隐藏页面，已停止后台模式。')
        context = HiddenContext(browser, session, process)
        # Chromium rejects the first hidden target when no render target exists.
        # Wait for our inert, permission-limited offscreen bootstrap, never open
        # a visible tab as a workaround. No site is visited during this wait.
        deadline = asyncio.get_running_loop().time() + 10
        while True:
            targets = (await session.send('Target.getTargets'))['targetInfos']
            if any(t.get('url', '').startswith('chrome-extension://') and t['url'].endswith('/blank.html') for t in targets):
                break
            if asyncio.get_running_loop().time() >= deadline:
                raise BrowserError('本地无窗口初始化未就绪，已停止；不会打开浏览器窗口。')
            await asyncio.sleep(0.1)
        target = await session.send('Target.createTarget', {'url': 'about:blank', 'hidden': True, 'background': True})
        info = (await session.send('Target.getTargetInfo', target))['targetInfo']
        if info.get('type') != 'other':
            raise BrowserError('浏览器未创建隐藏页面，已停止。')
        attached = await session.send('Target.attachToTarget', {**target, 'flatten': False})
        page = HiddenPage(context, target['targetId'], attached['sessionId'])
        context.pages = [page]
        await page.command('Page.enable')
        page.main_frame_id = (await page.command('Page.getFrameTree'))['frameTree']['frame']['id']
        await page.command('Runtime.enable')
        await page.command('Network.enable')
        await page.command('Emulation.setDeviceMetricsOverride', {'width': 1280, 'height': 900, 'deviceScaleFactor': 1, 'mobile': False})
        return context
    except BaseException:
        if browser is not None and verified:
            try:
                await browser.close()
            except BrowserError:
                pass
        await stop_process(process)
        raise


if __name__ == '__main__':
    if len(sys.argv) != 5 or sys.argv[1] != '--host' or not 1 <= int(sys.argv[4]) <= 65535:
        raise SystemExit('Internal browser host only')
    browser_host(sys.argv[2], sys.argv[3], int(sys.argv[4]))
