"""Explicit, idempotent manual card tests; isolated from automatic delivery state."""
from __future__ import annotations

import copy
import json
import re
import threading
import uuid
from datetime import datetime
from pathlib import Path

from .account import configured_account
from .analysis import assess_post, validate_assessment
from .delivery import (CONFIG_PATH, DeliveryFailure, build_card, load_delivery_config,
                       send_card, signing_key, target_id_for, webhook_key)
from .secrets import read_secret
from .state import StateError, _atomic_bytes, load_state, state_lock, utc_now
from .translation import TranslationError, load_config, translate_text, model_key

ROOT = Path(__file__).resolve().parents[1]
TERMINAL = {'sent', 'failed', 'uncertain'}


class ManualTestService:
    def __init__(self, root=ROOT):
        self.mutex = threading.RLock()
        self.root = Path(root)
        self.path = self.root / 'state' / 'manual-tests.json'
        self.delivery_path = self.root / 'delivery.json'
        self.path.parent.mkdir(parents=True, exist_ok=True)
        # The settings process is the sole job owner. Restart never replays a POST.
        with state_lock(self.path):
            data = self._load()
            changed = False
            for job in data['jobs'].values():
                if job['status'] not in TERMINAL:
                    job.update(status='uncertain' if job['status'] == 'sending' else 'failed',
                               message='设置服务曾中断；不会自动重发。请先检查群消息。', updated_at=utc_now())
                    changed = True
            if changed:
                self._save(data)

    def _load(self):
        if not self.path.exists():
            return {'jobs': {}, 'latest_id': None}
        data = json.loads(self.path.read_text())
        if not isinstance(data, dict) or not isinstance(data.get('jobs'), dict):
            raise ValueError('手动测试记录损坏，请先检查，未发送。')
        return data

    def _save(self, data):
        _atomic_bytes(self.path, (json.dumps(data, ensure_ascii=False, indent=2) + '\n').encode())

    @staticmethod
    def public(job):
        return {k: job[k] for k in ('request_id', 'status', 'message', 'tweet_id', 'created_at', 'updated_at') if k in job}

    def status(self, request_id=None):
        data = self._load()
        job = data['jobs'].get(request_id or data.get('latest_id'))
        return self.public(job) if job else {'status': 'idle', 'message': '尚未手动测试。'}

    def start(self, request_id, target_id=None):
        if not isinstance(request_id, str) or not re.fullmatch(r'[a-f0-9-]{36}', request_id):
            raise ValueError('测试请求标识无效，请刷新页面后重试。')
        try:
            uuid.UUID(request_id)
        except ValueError:
            raise ValueError('测试请求标识无效。') from None
        with self.mutex, state_lock(self.path):
            data = self._load()
            if request_id in data['jobs']:
                return self.public(data['jobs'][request_id])  # Same click/retried HTTP never sends twice.
            latest = data['jobs'].get(data.get('latest_id'))
            if latest and latest['status'] not in TERMINAL:
                raise ValueError('已有手动测试正在处理，请等待结果，不要重复点击。')
            if latest:
                elapsed = (datetime.now().astimezone() - datetime.fromisoformat(latest['created_at'].replace('Z', '+00:00'))).total_seconds()
                if elapsed < 30:
                    raise ValueError('请至少间隔 30 秒再发起另一张测试卡片，避免重复刷屏。')
            config = load_delivery_config(self.delivery_path, target_id=target_id)
            if not config:
                raise ValueError('请先选择并启用要测试的机器人。')
            job = {'request_id': request_id, 'status': 'queued', 'message': '已排队，正在读取最新已采集推文…',
                   'created_at': utc_now(), 'updated_at': utc_now(), 'target_id': config['target_id']}
            data['jobs'][request_id] = job
            data['latest_id'] = request_id
            self._save(data)
        threading.Thread(target=self._run, args=(request_id,), daemon=True, name='manual-feishu-test').start()
        return self.public(job)

    def _update(self, request_id, **changes):
        with self.mutex, state_lock(self.path):
            data = self._load()
            data['jobs'][request_id].update(**changes, updated_at=utc_now())
            self._save(data)

    def _run(self, request_id):
        sending = False
        try:
            # A durable, atomic read snapshot: do not contend for the collector's lifetime lock.
            state = load_state(self.root / 'state' / 'tweets.json', configured_account())
            if not state['tweets']:
                raise ValueError('没有已采集推文；请先完成一次成功扫描。')
            tweet = copy.deepcopy(max(state['tweets'].values(), key=lambda t: datetime.fromisoformat(t['published_at'].replace('Z', '+00:00'))))
            selected = self._load()['jobs'][request_id].get('target_id')
            config = load_delivery_config(self.delivery_path, target_id=selected)
            if not config:
                raise ValueError('飞书未启用，未发送。')
            self._update(request_id, status='preparing', tweet_id=tweet['id'], target_id=config['target_id'],
                         message='正在准备最新一条卡片，优先使用缓存…')
            # Reuse independently cached manual results when automatic pipeline has not prepared this ID.
            for old in reversed(list(self._load()['jobs'].values())):
                if old.get('tweet_id') == tweet['id'] and old.get('source_text') == tweet['text']:
                    for stage in ('translation', 'analysis'):
                        if tweet.get(stage, {}).get('status') != 'done' and old.get(stage, {}).get('status') == 'done':
                            tweet[stage] = copy.deepcopy(old[stage])
            needs_translation = tweet['translation'].get('status') != 'done'
            needs_analysis = tweet.get('analysis', {}).get('status') != 'done'
            if needs_translation or needs_analysis:
                model = load_config(self.root / 'translation.json')
                if not model:
                    raise ValueError('缺少完整缓存，请先保存并启用翻译模型。')
                key = model_key(model)
                if needs_translation:
                    if not tweet['text'].strip():
                        raise ValueError('最新推文没有可翻译文字，本次未发送。')
                    translated = translate_text(tweet['text'], model, key)
                    tweet['translation'] = {'status': 'done', 'text': translated, 'model': model['model']}
                    self._update(request_id, source_text=tweet['text'], translation=tweet['translation'])
                if needs_analysis:
                    result = assess_post(tweet, model, key)
                    tweet['analysis'] = {**validate_assessment(result), 'status': 'done',
                                         'analyzed_at': result['analyzed_at'], 'model': model['model']}
            self._update(request_id, source_text=tweet['text'], translation=tweet['translation'], analysis=tweet['analysis'])
            payload = build_card(tweet, test=True)
            payload['card']['header']['title']['content'] = '手动测试 · @' + tweet['author']
            # Use the saved destination, not unsaved form values. Stop if changed mid-preparation.
            with state_lock(self.delivery_path):
                current = load_delivery_config(self.delivery_path, target_id=config['target_id'])
                if not current or current['target_id'] != config['target_id']:
                    raise ValueError('准备期间飞书目标已修改或停用，本次未发送，请重新点击。')
                webhook = read_secret(webhook_key(current['target_id']))
                if target_id_for(webhook) != current['target_id']:
                    raise ValueError('Webhook 身份不一致，本次未发送。')
                signing = read_secret(signing_key(current['target_id'])) if current['signing_enabled'] else ''
                self._update(request_id, status='sending', message='卡片已准备好，正在发送飞书…')
                sending = True
                send_card(payload, webhook, signing)
                self._update(request_id, status='sent', sent_at=utc_now(), message='飞书接口返回成功，请查看群里的「手动测试」卡片。')
        except DeliveryFailure as exc:
            self._update(request_id, status='uncertain' if exc.uncertain else 'failed', message=str(exc))
        except Exception:
            # Never expose arbitrary exception text (may contain credentials or a model response).
            self._update(request_id, status='uncertain' if sending else 'failed',
                         message='送达结果未知，请先检查群消息，不会自动重发。' if sending else '测试准备失败或配置正在使用，请检查配置、已采集推文及模型连接后再试。')
