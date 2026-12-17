import copy
import json
import unittest
from unittest.mock import patch

from x_monitor.analysis import analyze_pending, validate_assessment
from x_monitor.delivery import (DeliveryFailure, build_card, deliver_pending, eligible_tweet,
                                normalize_webhook, target_id_for, target_delivery, ensure_target_delivery)
from x_monitor.translation import TranslationError

URL = 'https://open.feishu.cn/open-apis/bot/v2/hook/test'
TARGET = target_id_for(URL)
CONFIG = {'enabled_at': '2026-09-24T00:00:00Z', 'signing_enabled': False,
          'target_id': TARGET, 'legacy_target_id': TARGET}
ASSESSMENT = {'judgment': '暂无明确的 Codex 额度重置信号。', 'probability_24h': 2,
              'probability_48h': 4, 'confidence': 'low', 'reason': '只讨论语音。',
              'analyzed_at': '2026-09-24T10:05:14Z'}


def tweet():
    return {'id': '123', 'author': 'example_account', 'text': 'Voice!', 'baseline': False,
            'url': 'https://x.com/example_account/status/123', 'published_at': '2026-09-24T01:00:00Z',
            'first_seen_at': '2026-09-24T01:01:00Z', 'translation': {'status': 'done', 'text': '语音！'},
            'analysis': {'status': 'done', **ASSESSMENT}, 'delivery': {'status': 'pending'}}


class DeliveryTests(unittest.TestCase):
    def test_format_and_beijing_times(self):
        card = build_card(tweet())
        self.assertEqual(card['card']['header']['title']['content'], '@example_account · 推文动态')
        elements = card['card']['elements']
        self.assertEqual(elements[0]['text'], {'tag': 'plain_text', 'content': '中文翻译\n语音！'})
        metrics = next(e['fields'] for e in elements if 'fields' in e)
        self.assertEqual([f['text']['content'] for f in metrics], ['未来 24 小时\n2%', '未来 48 小时\n4%'])
        raw = json.dumps(card, ensure_ascii=False)
        for expected in ['2026-09-24 18:05:14', '未经校准', '低（low）', '查看原推文']:
            self.assertIn(expected, raw)
        button = next(e for e in elements if e['tag'] == 'action')['actions'][0]
        self.assertEqual(button['url'], tweet()['url'])

    def test_card_omits_evidence_but_preserves_analysis_cache(self):
        item = tweet()
        reason = '此段完整依据只保存在本地，不出现在卡片中'
        item['analysis']['reason'] = reason
        item['translation']['text'] = '<at id=all>all</at> **literal text**'
        card = build_card(item)
        raw = json.dumps(card, ensure_ascii=False)
        self.assertNotIn('判断依据', raw)
        self.assertNotIn(reason, raw)
        self.assertEqual(item['analysis']['reason'], reason)
        self.assertEqual(card['card']['elements'][0]['text']['tag'], 'plain_text')
        self.assertEqual(item['delivery']['status'], 'pending')

    def test_card_labels_test_and_historical_backfill(self):
        item = tweet()
        item['baseline'] = True
        self.assertEqual(build_card(item)['card']['header']['title']['content'], '历史补发 · @example_account')
        self.assertEqual(build_card(item, test=True)['card']['header']['title']['content'], '测试预览 · @example_account')
        item['url'] = 'https://evil.test/'
        with self.assertRaises(ValueError):
            build_card(item)

    def test_unsent_baseline_and_old_post_remain_eligible(self):
        item = tweet()
        item['baseline'] = True
        self.assertTrue(eligible_tweet(item, CONFIG))
        item['published_at'] = '2026-09-23T23:59:59Z'
        self.assertTrue(eligible_tweet(item, CONFIG))
        item['delivery']['status'] = 'sent'
        self.assertFalse(eligible_tweet(item, CONFIG))

    def test_explicit_failure_does_not_mark_sent(self):
        item = tweet()
        def failure(*args):
            raise DeliveryFailure('rejected', uncertain=False)
        result = deliver_pending({'tweets': {'123': item}}, CONFIG, persist=lambda: None,
                                 sender=failure, secret_reader=lambda _: 'https://open.feishu.cn/open-apis/bot/v2/hook/test')
        self.assertEqual(target_delivery(item, CONFIG)['status'], 'failed')
        self.assertNotIn('sent_at', target_delivery(item, CONFIG))
        self.assertEqual(result['sent'], 0)

    def test_persist_intent_before_send_and_no_duplicate(self):
        item = tweet()
        state = {'tweets': {'123': item}}
        snapshots = []
        def sender(*args):
            self.assertEqual(target_delivery(snapshots[-1], CONFIG)['status'], 'sending')
        result = deliver_pending(state, CONFIG, persist=lambda: snapshots.append(copy.deepcopy(item)),
                                 sender=sender, secret_reader=lambda _: 'https://open.feishu.cn/open-apis/bot/v2/hook/test')
        self.assertEqual(result['sent'], 1)
        self.assertEqual(target_delivery(item, CONFIG)['status'], 'sent')
        deliver_pending(state, CONFIG, persist=lambda: None, sender=lambda *args: self.fail('duplicate'), secret_reader=lambda _: self.fail('unneeded key'))

    def test_timeout_and_interrupted_send_not_retried(self):
        item = tweet()
        state = {'tweets': {'123': item}}
        def timeout(*args):
            raise DeliveryFailure('timeout', uncertain=True)
        result = deliver_pending(state, CONFIG, persist=lambda: None, sender=timeout,
                                 secret_reader=lambda _: 'https://open.feishu.cn/open-apis/bot/v2/hook/test')
        self.assertEqual(result['delivery_uncertain'], 1)
        self.assertEqual(target_delivery(item, CONFIG)['status'], 'uncertain')
        ensure_target_delivery(item, CONFIG)['status'] = 'sending'
        deliver_pending(state, CONFIG, persist=lambda: None, sender=lambda *a: self.fail(), secret_reader=lambda _: self.fail())
        self.assertEqual(target_delivery(item, CONFIG)['status'], 'uncertain')

    def test_new_webhook_sends_again_and_switch_back_skips(self):
        item = tweet()
        state = {'tweets': {'123': item}}
        send = lambda *a: None
        deliver_pending(state, CONFIG, persist=lambda: None, sender=send, secret_reader=lambda _: URL)
        new_url = 'https://open.feishu.cn/open-apis/bot/v2/hook/other'
        new_config = {**CONFIG, 'target_id': target_id_for(new_url)}
        self.assertTrue(eligible_tweet(item, new_config))
        self.assertEqual(deliver_pending(state, new_config, persist=lambda: None, sender=send,
                                       secret_reader=lambda _: new_url)['sent'], 1)
        self.assertFalse(eligible_tweet(item, CONFIG))
        self.assertEqual(len(item['delivery']['targets']), 2)
        deliver_pending(state, CONFIG, persist=lambda: None, sender=lambda *a: self.fail('duplicate'),
                        secret_reader=lambda _: self.fail('unneeded secret'))

    def test_only_latest_sent_and_old_history_never_drained(self):
        newest = tweet()
        newest['id'] = '300'
        newest['url'] = 'https://x.com/example_account/status/300'
        newest['published_at'] = '2026-09-25T01:00:00Z'
        older = tweet()
        state = {'tweets': {'300': newest, '123': older}}
        sent = []
        result = deliver_pending(state, CONFIG, persist=lambda: None,
                                 sender=lambda payload, *a: sent.append(payload), secret_reader=lambda _: URL)
        self.assertEqual(result['sent'], 1)
        self.assertIn('/300', json.dumps(sent))
        self.assertEqual(target_delivery(older, CONFIG)['status'], 'pending')
        result = deliver_pending(state, CONFIG, persist=lambda: None,
                                 sender=lambda *a: self.fail('must not drain older records'),
                                 secret_reader=lambda _: self.fail('no credentials needed'))
        self.assertEqual(result['sent'], 0)

    def test_latest_without_complete_cache_does_not_send_older(self):
        older = tweet()
        newest = copy.deepcopy(older)
        newest.update(id='300', url='https://x.com/example_account/status/300', published_at='2026-09-25T00:00:00Z')
        newest['translation'] = {'status': 'pending'}
        result = deliver_pending({'tweets': {'123': older, '300': newest}}, CONFIG, persist=lambda: None,
                                 sender=lambda *a: self.fail('old record must not send'),
                                 secret_reader=lambda _: self.fail('not ready'))
        self.assertEqual(result['sent'], 0)

    def test_failure_is_scoped_to_target(self):
        item = tweet()
        ensure_target_delivery(item, CONFIG).update(status='uncertain')
        new_url = 'https://open.feishu.cn/open-apis/bot/v2/hook/other'
        new_config = {**CONFIG, 'target_id': target_id_for(new_url)}
        result = deliver_pending({'tweets': {'123': item}}, new_config, persist=lambda: None,
                                 sender=lambda *a: None, secret_reader=lambda _: new_url)
        self.assertEqual(result['sent'], 1)
        self.assertEqual(target_delivery(item, CONFIG)['status'], 'uncertain')

    def test_mismatched_secret_never_sends(self):
        with self.assertRaises(ValueError):
            deliver_pending({'tweets': {'123': tweet()}}, CONFIG, persist=lambda: None,
                            sender=lambda *a: self.fail('must not send'),
                            secret_reader=lambda _: 'https://open.feishu.cn/open-apis/bot/v2/hook/wrong')

    def test_analysis_cached_independent_of_delivery(self):
        item = tweet()
        item.pop('analysis')
        state = {'tweets': {'123': item}}
        result = analyze_pending(state, {'model': 'm', 'base_url': 'https://example.com'}, CONFIG,
                                 request=lambda *a: ASSESSMENT, key_reader=lambda: 'test')
        self.assertEqual(result['analyzed'], 1)
        analyze_pending(state, {}, CONFIG, request=lambda *a: self.fail(), key_reader=lambda: self.fail())
        self.assertEqual(item['delivery']['status'], 'pending')

    def test_invalid_probability_fails_instead_of_making_up_numbers(self):
        for change in [{'probability_24h': 101}, {'probability_24h': 20}, {'confidence': 'certain'}, {'probability_48h': float('nan')}]:
            with self.subTest(change=change), self.assertRaises(TranslationError):
                validate_assessment({**ASSESSMENT, **change})

    def test_webhook_rejects_unexpected_hosts_and_query_secrets(self):
        for url in ['http://open.feishu.cn/open-apis/bot/v2/hook/a', 'https://evil.test/open-apis/bot/v2/hook/a', 'https://open.feishu.cn/open-apis/bot/v2/hook/a?x=y']:
            with self.assertRaises(ValueError):
                normalize_webhook(url)


if __name__ == '__main__':
    unittest.main()
