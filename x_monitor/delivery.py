"""Feishu cards, endpoint-bound secrets and conservative crash-safe delivery."""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import re
import time
from contextlib import nullcontext
import urllib.error
import urllib.request
from datetime import datetime
from pathlib import Path
from urllib.parse import urlparse
from zoneinfo import ZoneInfo

from .secrets import read_secret
from .state import require_time, state_lock
from .translation import NoRedirect

CONFIG_PATH = Path(__file__).resolve().parents[1] / 'delivery.json'
WEBHOOK_KEY = 'https://x-monitor.invalid/feishu-webhook'
SIGNING_KEY = 'https://x-monitor.invalid/feishu-signing-key'


def normalize_webhook(value):
    if not isinstance(value, str):
        raise ValueError('飞书 Webhook 无效。')
    parsed = urlparse(value)
    if (parsed.scheme != 'https' or parsed.hostname != 'open.feishu.cn' or parsed.netloc != 'open.feishu.cn'
            or parsed.query or parsed.fragment or not re.fullmatch(r'/open-apis/bot/v2/hook/[A-Za-z0-9_-]+', parsed.path)):
        raise ValueError('请填写 https://open.feishu.cn/open-apis/bot/v2/hook/… 格式的群机器人地址。')
    return value


def configured_bots(path=CONFIG_PATH):
    if not path.exists():
        return []
    document = json.loads(path.read_text())
    if not isinstance(document, dict):
        raise ValueError('Invalid delivery configuration')
    bots = document.get('bots', [document] if document.get('target_id') else [])
    if not isinstance(bots, list) or len(bots) > 20:
        raise ValueError('Invalid robot list')
    targets = set()
    for bot in bots:
        if not isinstance(bot, dict) or type(bot.get('enabled')) is not bool or type(bot.get('signing_enabled')) is not bool:
            raise ValueError('Invalid robot configuration')
        target = bot.get('target_id', '')
        if not isinstance(target, str) or not re.fullmatch(r'[a-f0-9]{64}', target) or target in targets:
            raise ValueError('Invalid or duplicate robot target')
        targets.add(target)
        require_time(bot.get('enabled_at'), 'delivery.enabled_at')
    return bots


def load_delivery_configs(path=CONFIG_PATH):
    return [bot for bot in configured_bots(path) if bot['enabled']]


def load_delivery_config(path=CONFIG_PATH, target_id=None):
    bots = load_delivery_configs(path)
    return next((bot for bot in bots if target_id is None or bot['target_id'] == target_id), None)


def target_id_for(webhook):
    return hashlib.sha256(normalize_webhook(webhook).encode()).hexdigest()


def webhook_key(target_id):
    return WEBHOOK_KEY + '/' + target_id


def signing_key(target_id):
    return SIGNING_KEY + '/' + target_id


def target_delivery(tweet, config):
    delivery = tweet['delivery']
    if delivery.get('status') == 'per_target':
        return delivery.get('targets', {}).get(config['target_id'], {'status': 'pending'})
    # Legacy status is only valid for the explicitly migrated legacy destination.
    if config.get('legacy_target_id') == config['target_id']:
        return delivery
    if delivery.get('status') in ('sent', 'sending', 'uncertain'):
        raise ValueError('旧发送记录未确认所属 Webhook，拒绝猜测并重发。')
    return {'status': 'pending'}


def ensure_target_delivery(tweet, config):
    stage = dict(target_delivery(tweet, config))
    delivery = tweet['delivery']
    if delivery.get('status') != 'per_target':
        targets = {}
        if config.get('legacy_target_id'):
            targets[config['legacy_target_id']] = dict(delivery)
        tweet['delivery'] = {'status': 'per_target', 'targets': targets, 'legacy_record': dict(delivery)}
    return tweet['delivery'].setdefault('targets', {}).setdefault(config['target_id'], stage)


def eligible_tweet(tweet, config):
    # Baseline/discovery date never means delivered; receipt is scoped to destination.
    return target_delivery(tweet, config).get('status') != 'sent'


def latest_tweet(state):
    if not state['tweets']:
        return None
    return max(state['tweets'].values(), key=lambda t: (
        datetime.fromisoformat(t['published_at'].replace('Z', '+00:00')), int(t['id'])))


def pending_latest(state, config):
    # Select latest BEFORE filtering receipts: never walk backwards through history.
    tweet = latest_tweet(state)
    return [tweet] if tweet is not None and eligible_tweet(tweet, config) else []


def beijing(value):
    return datetime.fromisoformat(value.replace('Z', '+00:00')).astimezone(ZoneInfo('Asia/Shanghai')).strftime('%Y-%m-%d %H:%M:%S')


def build_card(tweet, *, test=False):
    """Classic interactive card: small structured sections, no model-generated markup."""
    analysis = tweet['analysis']
    confidence = {'low': '低', 'medium': '中', 'high': '高'}[analysis['confidence']]
    title = f"@{tweet['author']} · 推文动态"
    if test:
        title = f"测试预览 · @{tweet['author']}"
    elif tweet.get('baseline'):
        title = f"历史补发 · @{tweet['author']}"

    # All untrusted text stays plain_text. Only the validated source URL is clickable.
    expected_url = f"https://x.com/{tweet['author']}/status/{tweet['id']}"
    if tweet['url'] != expected_url or not re.fullmatch(r'[A-Za-z0-9_]{1,15}', tweet['author']) or not re.fullmatch(r'[0-9]+', tweet['id']):
        raise ValueError('推文链接无效，未生成卡片。')

    def paragraph(label, text):
        return {'tag': 'div', 'text': {'tag': 'plain_text', 'content': f'{label}\n{text}'}}

    elements = [
        paragraph('中文翻译', tweet['translation']['text']),
        {'tag': 'hr'},
        paragraph('AI 判断', analysis['judgment']),
        {'tag': 'div', 'fields': [
            {'is_short': True, 'text': {'tag': 'plain_text', 'content': f"未来 24 小时\n{analysis['probability_24h']:g}%"}},
            {'is_short': True, 'text': {'tag': 'plain_text', 'content': f"未来 48 小时\n{analysis['probability_48h']:g}%"}},
        ]},
        {'tag': 'note', 'elements': [{'tag': 'plain_text', 'content': f'置信度：{confidence}（{analysis["confidence"]}） · 概率为模型估计'}]},
        {'tag': 'hr'},
        {'tag': 'action', 'actions': [
            {'tag': 'button', 'text': {'tag': 'plain_text', 'content': '查看原推文 ↗'},
             'type': 'default', 'url': tweet['url']},
        ]},
        {'tag': 'note', 'elements': [{'tag': 'plain_text', 'content':
            f"推文发布  {beijing(tweet['published_at'])}\nAI 分析    {beijing(analysis['analyzed_at'])}\n以上均为北京时间"}]},
        {'tag': 'note', 'elements': [{'tag': 'plain_text', 'content': '仅基于此推文分析；概率未经校准，不代表官方公告。'}]},
    ]
    payload = {'msg_type': 'interactive', 'card': {
        'config': {'wide_screen_mode': True},
        'header': {'template': 'blue', 'title': {'tag': 'plain_text', 'content': title}},
        'elements': elements,
    }}
    if len(json.dumps(payload, ensure_ascii=False).encode('utf-8')) > 28000:
        raise ValueError('卡片文本过长，未发送，请人工处理。')
    return payload


class DeliveryFailure(Exception):
    def __init__(self, message, uncertain=False):
        super().__init__(message)
        self.uncertain = uncertain


def send_card(payload, webhook, signing_secret=''):
    normalize_webhook(webhook)
    data = dict(payload)
    if signing_secret:
        timestamp = str(int(time.time()))
        signing_key = f'{timestamp}\n{signing_secret}'.encode()
        data.update(timestamp=timestamp, sign=base64.b64encode(hmac.new(signing_key, b'', hashlib.sha256).digest()).decode())
    request = urllib.request.Request(webhook, data=json.dumps(data, ensure_ascii=False).encode(),
                                     headers={'Content-Type': 'application/json'}, method='POST')
    try:
        with urllib.request.build_opener(NoRedirect()).open(request, timeout=20) as response:
            body = response.read(65537)
        if len(body) > 65536:
            raise DeliveryFailure('飞书响应过大，送达结果未知。', uncertain=True)
        result = json.loads(body)
    except urllib.error.HTTPError as exc:
        raise DeliveryFailure(f'飞书 HTTP {exc.code}', uncertain=exc.code >= 500) from None
    except (urllib.error.URLError, TimeoutError, OSError):
        raise DeliveryFailure('飞书连接中断或超时，送达结果未知。', uncertain=True) from None
    except (ValueError, TypeError):
        raise DeliveryFailure('无法解析飞书回执，送达结果未知。', uncertain=True) from None
    if not isinstance(result, dict):
        raise DeliveryFailure('飞书回执格式异常，送达结果未知。', uncertain=True)
    code = result.get('code', result.get('StatusCode'))
    if type(code) is not int or code != 0:
        # Do not log response text: it may echo webhook/secrets.
        raise DeliveryFailure('飞书未确认成功（错误码 %s）。' % (code if type(code) is int else 'unknown'), uncertain=code is None)


def deliver_pending(state, config, *, persist, sender=send_card, secret_reader=read_secret, config_path=None):
    # Serialize target changes against sends; an old in-flight round never silently
    # applies its receipt to a newly selected destination.
    with state_lock(config_path) if config_path is not None else nullcontext():
        if config_path is not None:
            current = load_delivery_config(config_path, target_id=config['target_id'])
            if current is None or current['target_id'] != config['target_id']:
                return {'sent': 0, 'delivery_failed': 0, 'delivery_uncertain': 0, 'target_changed': True}
            config = current
        return _deliver_pending(state, config, persist=persist, sender=sender, secret_reader=secret_reader)


def _deliver_pending(state, config, *, persist, sender, secret_reader):
    stats = {'sent': 0, 'delivery_failed': 0, 'delivery_uncertain': 0}
    tweets = pending_latest(state, config)
    for tweet in tweets:
        stage = ensure_target_delivery(tweet, config)
        if stage['status'] == 'sending':
            # Crash between remote acceptance and local save cannot be made exactly-once with webhook.
            stage.update(status='uncertain', error='上次发送被中断，请检查群消息后再决定重试。')
            persist()
    ready = [t for t in tweets if t['translation'].get('status') == 'done'
             and t.get('analysis', {}).get('status') == 'done'
             and target_delivery(t, config)['status'] == 'pending'][:5]
    if not ready:
        return stats
    webhook = normalize_webhook(secret_reader(webhook_key(config['target_id'])))
    if target_id_for(webhook) != config['target_id']:
        raise ValueError('Webhook 与发送目标不匹配，已停止发送。')
    signing = secret_reader(signing_key(config['target_id'])) if config['signing_enabled'] else ''
    for tweet in ready:
        payload = build_card(tweet)
        stage = ensure_target_delivery(tweet, config)
        stage.update(status='sending', attempts=stage.get('attempts', 0) + 1)
        persist()  # Intent is durable BEFORE network; never automatically re-send an interrupted intent.
        try:
            sender(payload, webhook, signing)
        except DeliveryFailure as exc:
            status = 'uncertain' if exc.uncertain else 'failed'
            stage.update(status=status, error=str(exc))
            stats['delivery_uncertain' if exc.uncertain else 'delivery_failed'] += 1
        else:
            from .state import utc_now
            stage.update(status='sent', sent_at=utc_now())
            stage.pop('error', None)
            stats['sent'] += 1
        persist()
    return stats
