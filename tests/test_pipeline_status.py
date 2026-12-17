import copy
import json
import tempfile
import unittest
from pathlib import Path

from x_monitor.pipeline_status import pipeline_status
from x_monitor.state import add_tweet, new_state


class PipelineStatusTests(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.addCleanup(self.folder.cleanup)
        self.root = Path(self.folder.name)
        (self.root / 'translation.json').write_text(json.dumps({'enabled': True, 'api_key': 'PRIVATE_CONFIG'}))
        (self.root / 'delivery.json').write_text(json.dumps({'bots': [{'target_id': 'a'*64, 'name': '工作群', 'enabled': True,
                                                                   'signing_enabled': False, 'enabled_at': '2026-01-01T00:00:00Z'}]}))
        self.state = new_state('example_account')
        add_tweet(self.state, {'id': '1', 'author': 'example_account', 'url': 'https://x.com/example_account/status/1',
                              'published_at': '2026-12-14T00:00:00Z'},
                  {'text': 'PRIVATE_POST_BODY', 'post_kind': 'original', 'reply_classification': 'unknown'}, False)
        self.tweet = self.state['tweets']['1']

    def test_failed_analysis_explains_blockage_without_echoing_stored_errors(self):
        self.tweet['translation'] = {'status': 'done', 'text': 'PRIVATE_TRANSLATION'}
        self.tweet['analysis'] = {'status': 'failed', 'error': 'PRIVATE_KEY_AND_SERVER_BODY',
                                  'error_code': 'server_error', 'retryable': True, 'attempts': 1,
                                  'next_retry_at': '2026-12-14T01:00:00Z'}
        before = copy.deepcopy(self.state)
        files = {p.name: p.read_bytes() for p in self.root.iterdir()}
        result = pipeline_status(self.state, self.root)
        self.assertEqual(result['translation']['status'], 'done')
        self.assertEqual(result['analysis']['label'], '等待重试')
        self.assertEqual(result['delivery']['label'], '等待分析恢复')
        self.assertIn('暂时故障', result['message'])
        self.assertNotIn('PRIVATE', json.dumps(result))
        self.assertEqual(self.state, before)
        self.assertEqual(files, {p.name: p.read_bytes() for p in self.root.iterdir()})

    def test_unknown_delivery_does_not_offer_automatic_retry(self):
        self.tweet['delivery'] = {'status': 'per_target', 'targets': {'a'*64: {'status': 'uncertain', 'error': 'PRIVATE_WEBHOOK'}}}
        result = pipeline_status(self.state, self.root)
        self.assertEqual(result['delivery']['status'], 'uncertain')
        self.assertIn('不会自动重发', result['message'])
        self.assertNotIn('PRIVATE', json.dumps(result))

    def test_completed_cached_delivery_is_shown_even_if_model_is_now_disabled(self):
        (self.root / 'translation.json').write_text('{"enabled":false}')
        self.tweet['translation'] = {'status': 'done', 'text': 'cached'}
        self.tweet['analysis'] = {'status': 'done'}
        self.tweet['delivery'] = {'status': 'per_target', 'targets': {'a'*64: {'status': 'sent'}}}
        result = pipeline_status(self.state, self.root)
        self.assertEqual(result['delivery']['status'], 'sent')
        self.assertEqual(result['translation']['status'], 'done')

    def test_missing_model_and_robots_are_explained(self):
        (self.root / 'translation.json').write_text('{"enabled":false}')
        result = pipeline_status(self.state, self.root)
        self.assertEqual(result['translation']['status'], 'disabled')
        (self.root / 'delivery.json').write_text('{"bots":[]}')
        result = pipeline_status(self.state, self.root)
        self.assertEqual(result['delivery']['status'], 'disabled')


if __name__ == '__main__':
    unittest.main()
