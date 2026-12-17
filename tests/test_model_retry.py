import copy
import unittest
from unittest.mock import patch

from x_monitor.analysis import analyze_pending
from x_monitor.model_errors import provider_error
from x_monitor.model_retry import public_stage
from x_monitor.state import add_tweet, new_state
from x_monitor.translation import TranslationError, translate_pending

CONFIG = {'backend': 'codex', 'source': 'codex-user', 'provider': 'openai-codex', 'model': 'm'}
BOT = {'target_id': 'a' * 64}
ASSESSMENT = {'judgment': '暂无明确信号', 'reason': '合成样例', 'confidence': 'low',
              'probability_24h': 10, 'probability_48h': 20, 'analyzed_at': '2026-12-14T00:00:00Z'}


def state_with_post():
    state = new_state('example_account')
    add_tweet(state, {'id': '1', 'author': 'example_account', 'url': 'https://x.com/example_account/status/1',
                     'published_at': '2026-12-14T00:00:00Z'},
              {'text': 'Synthetic post', 'post_kind': 'original', 'reply_classification': 'unknown'}, False)
    return state


class ModelRetryTests(unittest.TestCase):
    def test_transient_translation_is_durable_bounded_and_not_retried_before_due(self):
        state = state_with_post()
        persisted = []
        calls = []

        def fail(*args):
            calls.append(args)
            self.assertEqual(persisted[-1]['status'], 'processing')
            raise provider_error(code='server_error')

        for moment, expected_calls in ((1000, 1), (1059, 1), (1060, 2), (1179, 2), (1180, 3), (99999, 3)):
            with patch('x_monitor.model_retry.time.time', return_value=moment):
                translate_pending(state, CONFIG, request=fail, key_reader=lambda: '',
                                  persist=lambda: persisted.append(copy.deepcopy(state['tweets']['1']['translation'])))
            self.assertEqual(len(calls), expected_calls)
        stage = state['tweets']['1']['translation']
        self.assertEqual(stage['attempts'], 3)
        self.assertEqual(stage['error_code'], 'server_error')
        self.assertNotIn('next_retry_at', stage)

    def test_analysis_recovers_without_retranslating_or_touching_delivery(self):
        state = state_with_post()
        tweet = state['tweets']['1']
        tweet['translation'] = {'status': 'done', 'text': '已缓存译文'}
        before = copy.deepcopy(tweet)
        with patch('x_monitor.model_retry.time.time', return_value=1000):
            analyze_pending(state, CONFIG, BOT, request=lambda *a: (_ for _ in ()).throw(provider_error(code='network_error')), key_reader=lambda: '')
        with patch('x_monitor.model_retry.time.time', return_value=1060):
            result = analyze_pending(state, CONFIG, BOT, request=lambda *a: ASSESSMENT, key_reader=lambda: '')
        self.assertEqual(result['analyzed'], 1)
        self.assertEqual(tweet['analysis']['attempts'], 2)
        self.assertEqual(tweet['analysis']['status'], 'done')
        self.assertEqual(tweet['translation'], before['translation'])
        self.assertEqual(tweet['delivery'], before['delivery'])

    def test_permanent_failure_waits_for_explicit_new_config_revision(self):
        state = state_with_post()
        with patch('x_monitor.model_retry.time.time', return_value=1000):
            translate_pending(state, CONFIG, request=lambda *a: (_ for _ in ()).throw(provider_error(status=401)), key_reader=lambda: '')
        translate_pending(state, CONFIG, request=lambda *a: self.fail('must not retry invalid auth'), key_reader=lambda: '')
        result = translate_pending(state, {**CONFIG, 'revision': 'explicit-new-save'}, request=lambda *a: '译文', key_reader=lambda: '')
        self.assertEqual(result['translated'], 1)
        self.assertEqual(state['tweets']['1']['translation']['attempts'], 1)
        translate_pending(state, {**CONFIG, 'revision': 'another-save'}, request=lambda *a: self.fail('do not redo success'), key_reader=lambda: '')

    def test_legacy_codex_failure_can_recover_but_unknown_legacy_failure_does_not_retry(self):
        for error, expected in (('Codex 响应失败或未完成。', 1), ('PRIVATE_UNKNOWN_ERROR', 0)):
            with self.subTest(error=error):
                state = state_with_post()
                state['tweets']['1']['translation'] = {'status': 'failed', 'error': error,
                                                     'updated_at': '2026-01-01T00:00:00Z'}
                result = translate_pending(state, CONFIG, request=lambda *a: '译文', key_reader=lambda: '')
                self.assertEqual(result['translated'], expected)

    def test_exhausted_interrupted_attempt_is_not_shown_as_processing_forever(self):
        state = state_with_post()
        stage = {'status': 'processing', 'attempts': 3, 'next_retry_at': '1970-01-01T00:23:00Z'}
        state['tweets']['1']['translation'] = stage
        with patch('x_monitor.model_retry.time.time', return_value=1379):
            self.assertEqual(public_stage(stage)['status'], 'processing')
        with patch('x_monitor.model_retry.time.time', return_value=1380):
            result = translate_pending(state, CONFIG, request=lambda *a: self.fail('budget is exhausted'), key_reader=lambda: '')
            display = public_stage(stage)
        self.assertEqual(result['translated'], 0)
        self.assertEqual(display['status'], 'failed')
        self.assertIn('重新保存模型', display['message'])
        self.assertEqual(stage['status'], 'processing')  # Read-only display never mutates durable state.

    def test_interrupted_attempt_is_persisted_before_call_and_respects_cooldown(self):
        state = state_with_post()
        persisted = []
        with patch('x_monitor.model_retry.time.time', return_value=1000):
            with self.assertRaises(SystemExit):
                translate_pending(state, CONFIG, request=lambda *a: (_ for _ in ()).throw(SystemExit()), key_reader=lambda: '',
                                  persist=lambda: persisted.append(copy.deepcopy(state)))
        self.assertEqual(persisted[-1]['tweets']['1']['translation']['attempts'], 1)
        with patch('x_monitor.model_retry.time.time', return_value=1001):
            result = translate_pending(state, CONFIG, request=lambda *a: self.fail('must honor cooldown after restart'), key_reader=lambda: '')
        self.assertEqual(result['translated'], 0)


if __name__ == '__main__':
    unittest.main()
