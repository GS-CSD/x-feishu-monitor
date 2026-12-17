"""Manage up to 20 independent Feishu robots without exposing webhook secrets."""
import json

from .delivery import CONFIG_PATH, configured_bots, target_id_for, webhook_key, signing_key
from .secrets import has_secret, read_secret, save_secret
from .state import _atomic_bytes, state_lock, utc_now


def public_delivery_config(path=CONFIG_PATH):
    bots = configured_bots(path)
    public = [{'name': bot.get('name', '默认机器人'), 'target_id': bot['target_id'],
               'enabled': bot['enabled'], 'signing_enabled': bot['signing_enabled'],
               'enabled_at': bot['enabled_at'], 'webhook_saved': has_secret(webhook_key(bot['target_id']))}
              for bot in bots]
    first = public[0] if public else {}
    return {**first, 'bots': public, 'enabled': any(b['enabled'] for b in public),
            'send_policy': 'latest_only_per_target'}


def save_delivery_settings(data, path=CONFIG_PATH):
    action = data.get('action', 'save')
    if action not in ('save', 'delete'):
        raise ValueError('未知机器人操作。')
    selected = data.get('target_id') or None
    webhook = data.get('webhook', '')
    signing = data.get('signing_secret', '')
    name = data.get('name', '默认机器人')
    if (not isinstance(webhook, str) or not isinstance(signing, str) or len(signing) > 16384
            or not isinstance(name, str) or not name.strip() or len(name) > 60):
        raise ValueError('名称需为 1～60 字，Webhook/密钥格式需有效。')
    with state_lock(path):
        bots = configured_bots(path)
        previous = next((bot for bot in bots if bot['target_id'] == selected), None)
        if selected and previous is None:
            raise ValueError('机器人已被删除或更改，请刷新列表。')
        if action == 'delete':
            if not previous:
                raise ValueError('请选择要移除的机器人。')
            bots = [b for b in bots if b['target_id'] != selected]
        else:
            enabled = data.get('enabled') is True
            signing_enabled = data.get('signing_enabled') is True
            target = target_id_for(webhook) if webhook else selected
            if not target:
                raise ValueError('新增机器人请填写 Webhook。')
            if any(b['target_id'] == target and b['target_id'] != selected for b in bots):
                raise ValueError('该 Webhook 已配置，请编辑现有机器人，避免重复发送。')
            if signing_enabled and not signing and not has_secret(signing_key(target)):
                raise ValueError('当前目标需要签名密钥，不能复用其他机器人的密钥。')
            if not webhook and not has_secret(webhook_key(target)):
                raise ValueError('Webhook 凭据缺失，请重新填写。')
            if not previous and len(bots) >= 20:
                raise ValueError('最多配置 20 个机器人。')
            if webhook:
                save_secret(webhook_key(target), webhook)
            if signing:
                save_secret(signing_key(target), signing)
            bot = {**(previous or {}), 'name': name.strip(), 'enabled': enabled,
                   'signing_enabled': signing_enabled, 'target_id': target,
                   'send_policy': 'latest_only_per_target',
                   'enabled_at': (previous or {}).get('enabled_at') or utc_now(),
                   'analysis_target': 'codex_quota_reset_or_increase', 'analysis_model': 'same_as_translation'}
            if previous:
                bots = [bot if b['target_id'] == selected else b for b in bots]
            else:
                bots.append(bot)
        document = {'schema_version': 2, 'bots': bots, 'send_policy': 'latest_only_per_target'}
        _atomic_bytes(path, (json.dumps(document, ensure_ascii=False, indent=2) + '\n').encode())
    # Removing a robot never erases receipts or shared keychain entries; re-add preserves deduplication.
    return {'target_id': None if action == 'delete' else target,
            'message': '机器人已移除，历史发送回执保留。' if action == 'delete' else '机器人已保存；所有启用的机器人分别接收最新一条，成功记录独立。'}
