import contextlib
import io
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from tools import check_publish as check


class PublishCheckTests(unittest.TestCase):
    def test_allowlist_rejects_sensitive_and_unknown_paths(self):
        for name in ['state/tweets.json', '.codex/auth.json', 'profile/cookies',
                     'translation.json', 'delivery.json', 'scan.json', '.env',
                     'debug.log', 'file.lock', 'tests/__pycache__/test.pyc',
                     'x_monitor/unknown.py', 'macos/service.plist', '../monitor.py']:
            with self.subTest(path=name):
                self.assertFalse(check.allowed_path(name))
        for name in ['monitor.py', 'x_monitor/account.py', 'tests/test_account.py',
                     'x_monitor/browser_bootstrap/manifest.json',
                     'macos/local.x-feishu-monitor.plist.example']:
            self.assertTrue(check.allowed_path(name))

    def test_credential_patterns_and_synthetic_values(self):
        samples = {
            'private-key': b'-----BEGIN ' + b'RSA PRIVATE KEY-----',
            'jwt': b'eyJ' + b'a' * 16 + b'.' + b'b' * 20 + b'.' + b'c' * 24,
            'github-token': b'ghp_' + b'a' * 36,
            'openai-token': b'sk-proj-' + b'a' * 40,
            'feishu-hook': b'https://open.feishu.cn/open-apis/bot/v2/hook/' + b'a' * 36,
            'email': b'person@' + b'nonexample.dev',
            'personal-home': b'/Users/' + b'example/private/',
        }
        for category, data in samples.items():
            self.assertIn(category, check.content_categories(data))
        self.assertEqual(check.content_categories(b'user@example.test https://open.feishu.cn/open-apis/bot/v2/hook/test'), [])

    def test_index_secret_cannot_hide_behind_clean_worktree(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            (root / 'monitor.py').write_text('safe')
            secret = b'ghp_' + b'a' * 36
            def git(*args):
                if args == ('rev-parse', '--show-toplevel'):
                    return str(root).encode() + b'\n'
                if args == ('ls-files', '-z', '--cached'):
                    return b'monitor.py\0'
                if args == ('ls-files', '--stage', '-z'):
                    return b'100644 abc123 0\tmonitor.py\0'
                if args == ('cat-file', 'blob', 'abc123'):
                    return secret
                raise AssertionError('Unexpected Git invocation')
            with patch.object(check, 'ROOT', root), patch.object(check, 'git', side_effect=git):
                self.assertIn(('monitor.py', 'github-token'), check.scan())
                output = io.StringIO()
                with patch('sys.argv', ['check_publish.py']), contextlib.redirect_stderr(output):
                    self.assertEqual(check.main(), 1)
                self.assertNotIn(secret.decode(), output.getvalue())
                self.assertIn('github-token', output.getvalue())

    def test_tree_rejects_nonallowlisted_and_symlink(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            (root / 'delivery.json').write_text('{}')
            (root / 'monitor.py').symlink_to(root / 'delivery.json')
            with patch.object(check, 'ROOT', root):
                findings = check.scan(tree=True)
            self.assertIn(('delivery.json', 'path-not-allowlisted'), findings)
            self.assertIn(('monitor.py', 'symlink'), findings)
