import copy
import json
import tempfile
import unittest
from pathlib import Path

from x_monitor.state import add_tweet, new_state
from x_monitor.translation import TranslationError, load_config, translate_pending


def make_state():
    state = new_state('example_account')
    for index in range(1, 4):
        add_tweet(state, {'id': str(index), 'author': 'example_account', 'url': f'https://x.com/example_account/status/{index}',
                          'published_at': '2026-01-01T00:00:00Z'},
                  {'text': f'post {index}', 'post_kind': 'original', 'reply_classification': 'unknown'}, index == 1)
    state['tweets']['2']['translation'] = {'status': 'done', 'text': 'cached'}
    return state


class TranslationTests(unittest.TestCase):
    def test_only_new_pending_records_and_preserve_delivery(self):
        state = make_state()
        old = copy.deepcopy(state)
        calls = []
        result = translate_pending(state, {'model': 'test-model', 'base_url': 'https://example.com/v1'},
                                   request=lambda text, config, key: calls.append(text) or '译文', key_reader=lambda: 'test')
        self.assertEqual(calls, ['post 3'])
        self.assertEqual(result['translated'], 1)
        self.assertEqual(state['tweets']['1'], old['tweets']['1'])
        self.assertEqual(state['tweets']['2'], old['tweets']['2'])
        self.assertEqual(state['tweets']['3']['delivery'], old['tweets']['3']['delivery'])
        self.assertEqual(state['tweets']['3']['translation']['text'], '译文')

    def test_failed_translation_does_not_retry_automatically(self):
        state = make_state()
        def fail(*args):
            raise TranslationError('Model HTTP 429')
        result = translate_pending(state, {'model': 'm', 'base_url': 'https://example.com'}, request=fail, key_reader=lambda: 'test')
        self.assertEqual(result['translation_failed'], 1)
        self.assertEqual(state['tweets']['3']['translation']['status'], 'failed')
        result = translate_pending(state, {}, request=lambda *args: self.fail('must not retry'), key_reader=lambda: self.fail('must not read key'))
        self.assertEqual(result['translated'], 0)

    def test_missing_key_preserves_pending_state(self):
        state = make_state()
        before = copy.deepcopy(state)
        def fail():
            raise TranslationError('missing key')
        with self.assertRaises(TranslationError):
            translate_pending(state, {}, key_reader=fail)
        self.assertEqual(state, before)

    def test_disabled_config_and_reject_insecure_endpoint(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'config.json'
            path.write_text(json.dumps({'enabled': False}))
            self.assertIsNone(load_config(path))
            path.write_text(json.dumps({'enabled': True, 'base_url': 'http://example.com', 'model': 'm'}))
            with self.assertRaises(TranslationError):
                load_config(path)


if __name__ == '__main__':
    unittest.main()
