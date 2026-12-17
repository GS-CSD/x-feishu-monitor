#!/usr/bin/env python3
"""Loopback-only settings UI. No request bodies or credentials are logged."""
from __future__ import annotations

import argparse
import hmac
import json
import secrets
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from x_monitor.account import configured_account
from x_monitor.settings import handle_action, public_config
from x_monitor.delivery_settings import public_delivery_config, save_delivery_settings
from x_monitor.scan_settings import load_scan_settings, save_scan_settings
from x_monitor.manual_test import ManualTestService
from x_monitor.local_models import discover_local_models
from x_monitor.runtime_status import runtime_status

HTML = Path(__file__).resolve().parent / 'web' / 'settings.html'


class SettingsServer(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, address, manual_tests=None):
        self.manual_tests = manual_tests
        super().__init__(address, Handler)
        self.token = secrets.token_urlsafe(32)
        self.origin = f'http://127.0.0.1:{self.server_port}'


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *_args):
        pass

    def reply(self, status, payload, content_type='application/json; charset=utf-8'):
        if isinstance(payload, dict):
            payload = json.dumps(payload, ensure_ascii=False).encode()
        self.send_response(status)
        self.send_header('Content-Type', content_type)
        self.send_header('Content-Length', str(len(payload)))
        self.send_header('Cache-Control', 'no-store')
        self.send_header('X-Content-Type-Options', 'nosniff')
        self.send_header('Referrer-Policy', 'no-referrer')
        self.send_header('Content-Security-Policy', f"default-src 'none'; script-src 'nonce-{self.server.token}'; style-src 'nonce-{self.server.token}'; connect-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'none'")
        self.end_headers()
        self.wfile.write(payload)

    def allowed(self, token=False):
        if self.headers.get('Host') != self.server.origin.removeprefix('http://'):
            self.reply(403, {'error': 'Host rejected'})
            return False
        if token and (self.headers.get('Origin') != self.server.origin or
                      not hmac.compare_digest(self.headers.get('X-Settings-Token', ''), self.server.token)):
            self.reply(403, {'error': 'Origin or token rejected'})
            return False
        return True

    def do_GET(self):
        if not self.allowed():
            return
        if self.path != '/':
            self.reply(404, {'error': 'Not found'})
            return
        page = (HTML.read_text()
                .replace('__STYLE__', (HTML.parent / 'settings.css').read_text())
                .replace('__SCRIPT__', (HTML.parent / 'settings.js').read_text())
                .replace('__TOKEN__', self.server.token)
                .replace('__ACCOUNT__', configured_account()))
        self.reply(200, page.encode(), 'text/html; charset=utf-8')

    def do_POST(self):
        if not self.allowed(token=True):
            return
        if self.headers.get('Content-Type') != 'application/json':
            self.reply(415, {'error': 'JSON required'})
            return
        try:
            length = int(self.headers.get('Content-Length', '0'))
            if length < 1 or length > 32768:
                raise ValueError('请求大小无效。')
            data = json.loads(self.rfile.read(length))
            if not isinstance(data, dict):
                raise ValueError('JSON object required')
            action = self.path.removeprefix('/api/')
            if action == 'config':
                result = public_config()
            elif action == 'runtime-status':
                result = runtime_status()
            elif action == 'local-models':
                result = discover_local_models()
            elif action == 'scan-config':
                result = load_scan_settings()
            elif action == 'scan-save':
                result = save_scan_settings(data)
            elif action == 'delivery-config':
                result = public_delivery_config()
            elif action == 'delivery-test-latest':
                if self.server.manual_tests is None:
                    raise ValueError('手动测试服务未启动。')
                result = self.server.manual_tests.start(data.get('request_id'), target_id=data.get('target_id'))
            elif action == 'delivery-test-status':
                if self.server.manual_tests is None:
                    raise ValueError('手动测试服务未启动。')
                result = self.server.manual_tests.status(data.get('request_id'))
            elif action == 'delivery-save':
                result = save_delivery_settings(data)
            elif action in ('models', 'test', 'save'):
                result = handle_action(action, data)
            else:
                self.reply(404, {'error': 'Not found'})
                return
            self.reply(200, result)
        except (ValueError, OSError):
            # Detailed known errors are safe messages only; JSON decoder errors are generic.
            import sys
            exc = sys.exception()
            message = str(exc) if isinstance(exc, ValueError) and not isinstance(exc, json.JSONDecodeError) else '配置操作失败，请检查设置。'
            self.reply(400, {'error': message})


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--port', type=int, default=18765)
    parser.add_argument('--open', action='store_true')
    args = parser.parse_args()
    server = SettingsServer(('127.0.0.1', args.port), manual_tests=ManualTestService())
    print(f'模型设置页：{server.origin}/', flush=True)
    if args.open:
        webbrowser.open(server.origin + '/')
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == '__main__':
    main()
