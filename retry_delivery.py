#!/usr/bin/env python3
"""Explicitly retry one failed/uncertain delivery without calling a model."""
import argparse
from pathlib import Path

from x_monitor.account import configured_account
from x_monitor.delivery import deliver_pending, load_delivery_config, ensure_target_delivery, CONFIG_PATH
from x_monitor.state import load_state, save_state, state_lock


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('tweet_id')
    parser.add_argument('--target-id', required=True, help='saved robot target ID (visible in settings API)')
    parser.add_argument('--confirm-not-delivered', action='store_true', required=True,
                        help='I checked the group; the card was not delivered (duplicates remain possible)')
    args = parser.parse_args()
    path = Path(__file__).resolve().parent / 'state/tweets.json'
    config = load_delivery_config(target_id=args.target_id)
    if not config:
        raise SystemExit('飞书未启用。')
    with state_lock(path):
        account = configured_account()
        state = load_state(path, account)
        item = state['tweets'].get(args.tweet_id)
        if not item:
            raise SystemExit('推文不存在。')
        stage = ensure_target_delivery(item, config)
        if stage['status'] not in ('failed', 'uncertain'):
            raise SystemExit('只能人工确认后重试 failed/uncertain 记录。')
        if item['translation'].get('status') != 'done' or item.get('analysis', {}).get('status') != 'done':
            raise SystemExit('缺少已缓存翻译或分析，不会调用模型。')
        stage['status'] = 'pending'
        persist = lambda: save_state(path, state, account)
        persist()
        # Only the selected item can be sent by this invocation.
        result = deliver_pending({'tweets': {args.tweet_id: item}}, config, persist=persist, config_path=CONFIG_PATH)
        print(result)


if __name__ == '__main__':
    main()
