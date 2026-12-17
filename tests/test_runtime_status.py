import json
import os
import tempfile
import unittest
from pathlib import Path

from x_monitor.runtime_status import latest_preview, runtime_status
from x_monitor.state import add_tweet, new_state, save_state


class RuntimeStatusTests(unittest.TestCase):
    def test_blocked_is_not_reported_as_running(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            (root / 'state').mkdir()
            (root / 'state/supervisor.json').write_text(json.dumps({'status': 'blocked', 'worker_pid': os.getpid()}))
            save_state(root / 'state/tweets.json', new_state('example_account'), 'example_account')
            before = {p.name: p.read_bytes() for p in (root / 'state').iterdir()}
            result = runtime_status(root)
            self.assertEqual(result['state'], 'attention')
            self.assertEqual(result['tweet_count'], 0)
            self.assertEqual(before, {p.name: p.read_bytes() for p in (root / 'state').iterdir()})

    def test_cooldown_requires_live_supervisor_and_never_claims_scanning(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            (root / 'state').mkdir()
            for status, reason, expected in [('waiting', 'restart_rate_limit', 'waiting'),
                                             ('restart', 'worker_exited', 'waiting'),
                                             ('waiting', 'access_state_or_configuration_requires_attention', 'attention')]:
                with self.subTest(status=status, reason=reason):
                    path = root / 'state/supervisor.json'
                    path.write_text(json.dumps({'status': status, 'reason': reason,
                                                'supervisor_pid': os.getpid(), 'retry_at': 20000}))
                    before = path.read_bytes()
                    result = runtime_status(root)
                    self.assertEqual(result['state'], expected)
                    self.assertEqual(result['retry_at'], 20000)
                    self.assertEqual(before, path.read_bytes())
                    path.write_text(json.dumps({'status': status, 'reason': reason, 'supervisor_pid': None}))
                    self.assertEqual(runtime_status(root)['state'], 'stopped')

    def test_live_processes_and_missing_files(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            self.assertEqual(runtime_status(root)['state'], 'unknown')
            (root / 'state').mkdir()
            (root / 'state/supervisor.json').write_text(json.dumps({'status': 'running', 'worker_pid': os.getpid(), 'supervisor_pid': os.getpid()}))
            self.assertEqual(runtime_status(root)['state'], 'running')

    def test_running_guest_preview_is_not_claimed_as_verified_latest(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            (root / 'state').mkdir()
            (root / 'state/supervisor.json').write_text(json.dumps({'status': 'running', 'worker_pid': os.getpid(), 'supervisor_pid': os.getpid()}))
            state = new_state('example_account')
            state['scan_observation'] = {'coverage': 'public_preview', 'unique_posts': 5, 'new_posts': 0, 'warning': 'PRIVATE_DO_NOT_ECHO'}
            save_state(root / 'state/tweets.json', state, 'example_account')
            result = runtime_status(root)
            self.assertEqual(result['state'], 'running')
            self.assertEqual(result['coverage'], 'public_preview')
            self.assertEqual(result['unique_posts'], 5)
            self.assertIn('无法确认', result['warning'])
            self.assertNotIn('PRIVATE_DO_NOT_ECHO', json.dumps(result))

    def preview_state(self):
        state = new_state('example_account')
        for tweet_id, date in [('100', '2026-12-01T00:00:00Z'), ('200', '2026-12-04T00:00:00Z')]:
            add_tweet(state, {'id': tweet_id, 'author': 'example_account', 'published_at': date,
                             'url': f'https://x.com/example_account/status/{tweet_id}'},
                      {'text': 'Text '+tweet_id, 'post_kind': 'original', 'reply_classification': 'unknown'}, False)
        return state

    def test_preview_uses_observed_tweet_not_newer_local_history_and_is_read_only(self):
        state = self.preview_state()
        state['scan_observation'] = {'latest_visible_id': '100', 'checked_at': '2026-12-07T00:00:00Z'}
        state['tweets']['100']['translation'] = {'status': 'done', 'text': '已缓存译文', 'api_key': 'PRIVATE_KEY'}
        state['tweets']['100']['analysis'] = {'status': 'done', 'rationale': 'PRIVATE_RATIONALE'}
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            (root / 'state').mkdir()
            save_state(root / 'state/tweets.json', state, 'example_account')
            before = (root / 'state/tweets.json').read_bytes()
            result = runtime_status(root)['latest_tweet']
            self.assertEqual(result['id'], '100')
            self.assertEqual(result['source'], 'scan')
            self.assertEqual(result['text'], 'Text 100')
            self.assertEqual(result['translation'], '已缓存译文')
            self.assertNotIn('PRIVATE_', json.dumps(result))
            self.assertEqual(before, (root / 'state/tweets.json').read_bytes())

    def test_history_fallback_is_explicitly_labeled(self):
        result = latest_preview(self.preview_state())
        self.assertEqual(result['id'], '200')
        self.assertEqual(result['source'], 'history')
        self.assertIsNone(result['observed_at'])
        self.assertIsNone(result['translation'])

    def test_empty_or_unrecorded_scanned_tweet_does_not_fall_back_to_history(self):
        state = self.preview_state()
        for value in (None, '999', ['malformed']):
            state['scan_observation'] = {'latest_visible_id': value}
            self.assertIsNone(latest_preview(state))

    def test_corrupt_state_does_not_expose_raw_content(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            (root / 'state').mkdir()
            (root / 'state/supervisor.json').write_text('PRIVATE_INVALID_JSON')
            (root / 'state/tweets.json').write_text('PRIVATE_INVALID_JSON')
            self.assertNotIn('PRIVATE_INVALID_JSON', json.dumps(runtime_status(root)))


if __name__ == '__main__':
    unittest.main()
