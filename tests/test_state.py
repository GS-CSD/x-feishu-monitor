import copy
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from x_monitor.state import StateError, add_tweet, load_state, new_state, save_state, state_lock


def populated():
    state = new_state('example_account')
    add_tweet(state, {'id': '100', 'author': 'example_account', 'url': 'https://x.com/example_account/status/100',
                      'published_at': '2026-01-01T08:00:00Z'},
              {'text': 'hello', 'post_kind': 'original', 'reply_classification': 'unknown'}, True)
    return state


class StateTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / 'tweets.json'

    def test_restart_preserves_translation_delivery_and_unknown_fields(self):
        state = populated()
        tweet = state['tweets']['100']
        tweet['translation'] = {'status': 'done', 'text': '你好', 'model': 'future'}
        tweet['delivery'] = {'status': 'sent', 'message_id': 'abc', 'attempts': 2}
        tweet['future_field'] = {'keep': True}
        with state_lock(self.path):
            save_state(self.path, state, 'example_account')
            resumed = load_state(self.path, 'example_account')
            old = copy.deepcopy(resumed)
            self.assertFalse(add_tweet(resumed, {'id': '100'}, {}, False))
            save_state(self.path, resumed, 'example_account')
        self.assertEqual(load_state(self.path, 'example_account'), old)
        self.assertEqual(json.loads(self.path.with_suffix('.json.bak').read_text()), old)

    def test_bad_json_never_overwrites_current_or_backup(self):
        self.path.write_text('{broken')
        backup = self.path.with_suffix('.json.bak')
        backup.write_text('previous backup')
        with self.assertRaises(StateError):
            load_state(self.path, 'example_account')
        with self.assertRaises(StateError):
            save_state(self.path, populated(), 'example_account')
        self.assertEqual(self.path.read_text(), '{broken')
        self.assertEqual(backup.read_text(), 'previous backup')

    def test_invalid_schema_and_account_rejected(self):
        invalids = []
        for key, value in [('schema_version', 2), ('tweets', []), ('account', {'handle': 'other'})]:
            state = populated()
            state[key] = value
            invalids.append(state)
        state = populated()
        state['tweets']['100']['author'] = None
        invalids.append(state)
        state = populated()
        state['tweets']['100']['published_at'] = 'yesterday'
        invalids.append(state)
        for state in invalids:
            with self.subTest(state=state):
                self.path.write_text(json.dumps(state))
                before = self.path.read_bytes()
                with self.assertRaises(StateError):
                    load_state(self.path, 'example_account')
                self.assertEqual(before, self.path.read_bytes())

    def test_duplicate_json_keys_rejected(self):
        self.path.write_text('{"schema_version":1,"schema_version":1}')
        with self.assertRaises(StateError):
            load_state(self.path, 'example_account')

    def test_missing_main_with_backup_refuses_empty_start(self):
        self.path.with_suffix('.json.bak').write_text('{}')
        with self.assertRaises(StateError):
            load_state(self.path, 'example_account')

    def test_atomic_replace_failure_keeps_previous_and_cleans_temp(self):
        original = populated()
        save_state(self.path, original, 'example_account')
        before = self.path.read_bytes()
        updated = copy.deepcopy(original)
        updated['tweets']['100']['text'] = 'changed'
        import os
        real_replace = os.replace
        calls = []

        def fail_main(source, target):
            self.assertEqual(Path(source).parent, self.path.parent)
            calls.append(Path(target))
            if Path(target) == self.path:
                raise OSError('injected failure before commit')
            return real_replace(source, target)

        with patch('x_monitor.state.os.replace', side_effect=fail_main):
            with self.assertRaises(OSError):
                save_state(self.path, updated, 'example_account')
        self.assertEqual(self.path.read_bytes(), before)
        self.assertEqual(self.path.with_suffix('.json.bak').read_bytes(), before)
        self.assertFalse(list(self.path.parent.glob('*.tmp')))
        self.assertEqual(calls, [self.path.with_suffix('.json.bak'), self.path])

    def test_cross_process_lock_and_release(self):
        code = ('from pathlib import Path; from x_monitor.state import state_lock; '
                f'\nwith state_lock(Path({str(self.path)!r})): print("acquired")')
        with state_lock(self.path):
            child = subprocess.run([sys.executable, '-c', code], capture_output=True, text=True)
            self.assertNotEqual(child.returncode, 0)
            self.assertIn('Another collector holds', child.stderr)
        child = subprocess.run([sys.executable, '-c', code], capture_output=True, text=True)
        self.assertEqual(child.returncode, 0, child.stderr)


if __name__ == '__main__':
    unittest.main()
