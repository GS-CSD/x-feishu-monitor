import asyncio
import copy
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from monitor import process_cached
from x_monitor.delivery import (configured_bots, load_delivery_config, load_delivery_configs,
                               target_id_for, deliver_pending, target_delivery)
from x_monitor.delivery_settings import save_delivery_settings, public_delivery_config
from x_monitor.state import StateError, save_state, new_state, add_tweet

URL_A = 'https://open.feishu.cn/open-apis/bot/v2/hook/robotA'
URL_B = 'https://open.feishu.cn/open-apis/bot/v2/hook/robotB'


def bot(url, name, enabled=True):
    return {'name': name, 'target_id': target_id_for(url), 'enabled': enabled,
            'enabled_at': '2026-01-01T00:00:00Z', 'signing_enabled': False}


class RobotSettingsTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / 'delivery.json'
        self.keys = {}
        self.addCleanup(patch.stopall)
        patch('x_monitor.delivery_settings.has_secret', side_effect=lambda k: k in self.keys).start()
        patch('x_monitor.delivery_settings.save_secret', side_effect=lambda k, v: self.keys.__setitem__(k, v)).start()
        patch('x_monitor.delivery_settings.read_secret', side_effect=lambda k: self.keys[k]).start()

    def save(self, **kwargs):
        return save_delivery_settings({'name': '机器人', 'enabled': True, **kwargs}, self.path)

    def test_migrate_legacy_add_edit_disable_and_delete(self):
        old = bot(URL_A, '旧机器人')
        self.path.write_text(json.dumps(old))
        self.save(webhook=URL_B, name='新机器人')
        self.assertEqual(len(configured_bots(self.path)), 2)
        self.assertEqual(configured_bots(self.path)[0], old)  # no credential/receipt reset
        self.save(target_id=target_id_for(URL_B), name='重命名', enabled=False)
        self.assertEqual([b['name'] for b in load_delivery_configs(self.path)], ['旧机器人'])
        self.assertEqual(load_delivery_config(self.path, target_id=target_id_for(URL_B)), None)
        self.save(action='delete', target_id=target_id_for(URL_B))
        self.assertEqual(len(configured_bots(self.path)), 1)
        self.assertEqual(self.path.read_text().count(URL_B), 0)

    def test_duplicate_webhook_rejected(self):
        self.save(webhook=URL_A)
        before = self.path.read_bytes()
        with self.assertRaises(ValueError):
            self.save(webhook=URL_A)
        self.assertEqual(self.path.read_bytes(), before)

    def test_public_list_never_returns_webhooks_or_signing_keys(self):
        self.save(webhook=URL_A, signing_enabled=True, signing_secret='SECRET_SIGNING')
        result = json.dumps(public_delivery_config(self.path))
        self.assertNotIn(URL_A, result)
        self.assertNotIn('SECRET_SIGNING', result)
        self.assertEqual(len(public_delivery_config(self.path)['bots']), 1)

    def test_sender_checks_selected_robot_not_first_robot(self):
        first, second = bot(URL_A, 'A'), bot(URL_B, 'B')
        self.path.write_text(json.dumps({'bots': [first, second]}))
        item = {'id': '123', 'author': 'example_account', 'url': 'https://x.com/example_account/status/123',
                'published_at': '2026-01-02T00:00:00Z', 'translation': {'status': 'done', 'text': '译文'},
                'analysis': {'status': 'done', 'judgment': '无', 'reason': '无', 'confidence': 'low',
                             'probability_24h': 2, 'probability_48h': 4, 'analyzed_at': '2026-01-02T00:00:00Z'},
                'delivery': {'status': 'pending'}}
        result = deliver_pending({'tweets': {'123': item}}, second, persist=lambda: None,
                                 sender=lambda *a: None, secret_reader=lambda _: URL_B, config_path=self.path)
        self.assertEqual(result['sent'], 1)
        self.assertEqual(target_delivery(item, first)['status'], 'pending')
        self.assertEqual(target_delivery(item, second)['status'], 'sent')
        self.path.write_text(json.dumps({'bots': [first]}))
        result = deliver_pending({'tweets': {'123': item}}, second, persist=lambda: None, config_path=self.path)
        self.assertTrue(result['target_changed'])


class MultiRobotPipelineTests(unittest.IsolatedAsyncioTestCase):
    async def test_models_prepare_once_broadcast_independently_and_failure_isolated(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'tweets.json'
            state = new_state('example_account')
            add_tweet(state, {'id': '123', 'author': 'example_account', 'url': 'https://x.com/example_account/status/123',
                              'published_at': '2026-01-02T00:00:00Z'},
                      {'text': 'hello', 'post_kind': 'original', 'reply_classification': 'unknown'}, False)
            save_state(path, state, 'example_account')
            configs = [bot(URL_A, 'A'), bot(URL_B, 'B')]
            with patch('monitor.load_delivery_configs', return_value=configs), \
                 patch('monitor.load_config', return_value={'model': 'test'}), \
                 patch('monitor.translate_pending', return_value={'translated': 1}) as translate, \
                 patch('monitor.analyze_pending', return_value={'analyzed': 1}) as analyze, \
                 patch('monitor.deliver_pending', side_effect=[ValueError('missing key'), {'sent': 1}]) as deliver:
                result = await process_cached(SimpleNamespace(state=path, account='example_account'))
            translate.assert_called_once()
            analyze.assert_called_once()
            self.assertEqual(deliver.call_count, 2)
            self.assertEqual(result['sent'], 1)
            self.assertIn('error', result['robots'][0])
            self.assertEqual(result['robots'][1]['name'], 'B')


if __name__ == '__main__':
    unittest.main()
