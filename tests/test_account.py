import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from monitor import parse_args
from x_monitor.account import configured_account
from x_monitor.runtime_status import runtime_status
from x_monitor.state import new_state, save_state


class AccountTests(unittest.TestCase):
    def test_default_and_normalization(self):
        with patch.dict(os.environ, {}, clear=True):
            self.assertEqual(configured_account(), 'example_account')
        with patch.dict(os.environ, {'X_MONITOR_ACCOUNT': 'Demo_Account'}):
            self.assertEqual(configured_account(), 'demo_account')
            self.assertEqual(parse_args([]).account, 'demo_account')

    def test_invalid_value_is_never_echoed(self):
        for value in ['', 'x' * 16, 'bad/value', 'ümlaut', '<script>', 'secret@example.test']:
            with self.subTest(length=len(value)), patch.dict(os.environ, {'X_MONITOR_ACCOUNT': value}):
                with self.assertRaises(ValueError) as error:
                    configured_account()
                if value:
                    self.assertNotIn(value, str(error.exception))

    def test_runtime_uses_configured_account(self):
        with tempfile.TemporaryDirectory() as folder, patch.dict(os.environ, {'X_MONITOR_ACCOUNT': 'demo_account'}):
            root = Path(folder)
            (root / 'state').mkdir()
            save_state(root / 'state/tweets.json', new_state('demo_account'), 'demo_account')
            result = runtime_status(root)
            self.assertEqual(result['tweet_count'], 0)
