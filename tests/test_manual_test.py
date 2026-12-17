import copy
import json
import tempfile
import unittest
import uuid
from pathlib import Path
from unittest.mock import patch

from x_monitor.delivery import DeliveryFailure, target_id_for
from x_monitor.manual_test import ManualTestService
from x_monitor.state import add_tweet, new_state, save_state

URL = 'https://open.feishu.cn/open-apis/bot/v2/hook/test'
CONFIG = {'enabled': True, 'target_id': target_id_for(URL), 'signing_enabled': False,
          'enabled_at': '2026-01-01T00:00:00Z'}
ASSESSMENT = {'status': 'done', 'judgment': '无信号', 'reason': '测试依据', 'probability_24h': 2,
              'probability_48h': 4, 'confidence': 'low', 'analyzed_at': '2026-01-01T00:00:00Z'}


class ManualTestTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.service = ManualTestService(self.root)
        self.path = self.root / 'state/tweets.json'
        state = new_state('example_account')
        # Order is intentionally opposite to publication time.
        for key, date in [('300', '2026-01-03T00:00:00Z'), ('100', '2026-01-01T00:00:00Z')]:
            add_tweet(state, {'id': key, 'author': 'example_account', 'url': f'https://x.com/example_account/status/{key}',
                              'published_at': date},
                      {'text': 'hello', 'post_kind': 'original', 'reply_classification': 'unknown'}, True)
            state['tweets'][key]['translation'] = {'status': 'done', 'text': '你好'}
            state['tweets'][key]['analysis'] = copy.deepcopy(ASSESSMENT)
        save_state(self.path, state, 'example_account')

    def start(self):
        request_id = str(uuid.uuid4())
        with patch('x_monitor.manual_test.load_delivery_config', return_value=CONFIG), patch('x_monitor.manual_test.threading.Thread.start'):
            self.service.start(request_id)
        return request_id

    def run_job(self, request_id, sender=None):
        with patch('x_monitor.manual_test.load_delivery_config', return_value=CONFIG), \
             patch('x_monitor.manual_test.read_secret', return_value=URL), \
             patch('x_monitor.manual_test.send_card', side_effect=sender) as send, \
             patch('x_monitor.manual_test.load_config') as model:
            self.service._run(request_id)
            return send, model

    def test_latest_by_publication_time_uses_cache_and_preserves_formal_state(self):
        before = self.path.read_bytes()
        request_id = self.start()
        send, model = self.run_job(request_id)
        self.assertEqual(self.service.status(request_id)['status'], 'sent')
        self.assertEqual(self.service.status(request_id)['tweet_id'], '300')
        send.assert_called_once()
        payload = send.call_args.args[0]
        self.assertEqual(payload['card']['header']['title']['content'], '手动测试 · @example_account')
        model.assert_not_called()
        self.assertEqual(self.path.read_bytes(), before)
        self.assertNotIn(URL, json.dumps(self.service.status(request_id)))

    def test_same_request_is_idempotent_and_parallel_click_is_blocked(self):
        request_id = self.start()
        with patch('x_monitor.manual_test.threading.Thread.start') as spawn:
            self.assertEqual(self.service.start(request_id)['request_id'], request_id)
            with self.assertRaises(ValueError):
                self.service.start(str(uuid.uuid4()))
            spawn.assert_not_called()
        self.run_job(request_id)
        self.assertEqual(self.service.start(request_id)['status'], 'sent')
        with self.assertRaises(ValueError):
            self.service.start(str(uuid.uuid4()))  # cooldown

    def test_uncertain_send_is_not_marked_success_and_never_replayed(self):
        request_id = self.start()
        def timeout(*args):
            raise DeliveryFailure('timeout', uncertain=True)
        self.run_job(request_id, timeout)
        self.assertEqual(self.service.status(request_id)['status'], 'uncertain')
        with patch('x_monitor.manual_test.threading.Thread.start') as spawn:
            self.service.start(request_id)
            spawn.assert_not_called()

    def test_destination_changed_during_preparation_stops_send(self):
        request_id = self.start()
        with patch('x_monitor.manual_test.load_delivery_config', side_effect=[CONFIG, {**CONFIG, 'target_id': 'a'*64}]), \
             patch('x_monitor.manual_test.send_card') as send:
            self.service._run(request_id)
            send.assert_not_called()
        self.assertEqual(self.service.status(request_id)['status'], 'failed')

    def test_missing_cache_uses_model_and_preserves_database(self):
        state = json.loads(self.path.read_text())
        state['tweets']['300']['translation'] = {'status': 'pending'}
        state['tweets']['300'].pop('analysis')
        save_state(self.path, state, 'example_account')
        before = self.path.read_bytes()
        request_id = self.start()
        with patch('x_monitor.manual_test.load_delivery_config', return_value=CONFIG), \
             patch('x_monitor.manual_test.read_secret', return_value=URL), \
             patch('x_monitor.manual_test.load_config', return_value={'model': 'm', 'base_url': 'https://example.com'}), \
             patch('x_monitor.manual_test.model_key', return_value='test-key'), \
             patch('x_monitor.manual_test.translate_text', return_value='你好') as translate, \
             patch('x_monitor.manual_test.assess_post', return_value=ASSESSMENT) as assess, \
             patch('x_monitor.manual_test.send_card') as send:
            self.service._run(request_id)
            translate.assert_called_once()
            assess.assert_called_once()
            send.assert_called_once()
        self.assertEqual(self.path.read_bytes(), before)

    def test_restart_marks_inflight_unknown_without_sending(self):
        request_id = self.start()
        self.service._update(request_id, status='sending')
        with patch('x_monitor.manual_test.send_card') as send:
            restarted = ManualTestService(self.root)
            self.assertEqual(restarted.status(request_id)['status'], 'uncertain')
            send.assert_not_called()

    def test_empty_state_never_sends(self):
        save_state(self.path, new_state('example_account'), 'example_account')
        request_id = self.start()
        send, model = self.run_job(request_id)
        send.assert_not_called()
        model.assert_not_called()
        self.assertEqual(self.service.status(request_id)['status'], 'failed')


if __name__ == '__main__':
    unittest.main()
