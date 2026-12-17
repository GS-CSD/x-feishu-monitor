"""Read-only, credential-free status for the settings UI; never resumes services."""
import json
import os
from pathlib import Path

from .account import configured_account
from .state import StateError, load_state, require_time
from .delivery import latest_tweet
from .pipeline_status import pipeline_status

ROOT = Path(__file__).resolve().parents[1]


def process_alive(pid):
    if type(pid) is not int or pid <= 0:
        return False
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def latest_preview(state):
    """Only expose display fields; never return credentials, analysis or receipts."""
    observation = state.get('scan_observation')
    if isinstance(observation, dict):
        tweet_id = observation.get('latest_visible_id')
        tweet = state['tweets'].get(tweet_id) if isinstance(tweet_id, str) else None
        source = 'scan'
        checked_at = observation.get('checked_at')
        try:
            require_time(checked_at, 'scan_observation.checked_at')
            observed_at = checked_at
        except StateError:
            observed_at = None
    else:
        tweet = latest_tweet(state)
        source = 'history'
        observed_at = None
    if not tweet:
        return None
    stage = tweet.get('translation', {})
    translated = stage.get('text') if stage.get('status') == 'done' else None
    return {'id': tweet['id'], 'author': tweet['author'], 'text': tweet['text'],
            'published_at': tweet['published_at'], 'first_seen_at': tweet['first_seen_at'],
            'url': f'https://x.com/{tweet["author"]}/status/{tweet["id"]}',
            'translation': translated if isinstance(translated, str) and translated.strip() else None,
            'source': source, 'observed_at': observed_at}


def runtime_status(root=ROOT):
    root = Path(root)
    result = {'state': 'unknown', 'last_success_at': None, 'tweet_count': None,
              'coverage': 'unknown', 'unique_posts': None, 'new_posts': None,
              'latest_visible_id': None, 'latest_visible_at': None, 'latest_tweet': None, 'warning': '',
              'message': '暂时无法核实后台状态。设置页不会自动启动或恢复扫描。'}
    try:
        supervisor = json.loads((root / 'state/supervisor.json').read_text())
        alive = process_alive(supervisor.get('supervisor_pid'))
        if supervisor.get('status') == 'blocked':
            result.update(state='attention', message='旧版保护状态；新守护器启动后将先冷却再低频复查，不绕过访问限制。')
        elif supervisor.get('status') in ('waiting', 'restart', 'starting') and alive:
            attention = supervisor.get('reason') in ('access_state_or_configuration_requires_attention', 'legacy_stop_cooldown')
            result.update(state='attention' if attention else 'waiting',
                          message=('守护器在线，等待至少一小时的正常复查；请检查登录、访问限制或配置，不会绕过保护。'
                                   if attention else '守护器在线，正在启动或冷却等待，之后自动恢复；当前未确认正在扫描。'))
            deadline = supervisor.get('retry_at')
            if type(deadline) in (int, float) and 0 <= deadline < float('inf'):
                result['retry_at'] = deadline
        elif supervisor.get('status') == 'running' and process_alive(supervisor.get('supervisor_pid')) and process_alive(supervisor.get('worker_pid')):
            result.update(state='running', message='后台进程运行中；上次扫描结果见「扫描设置」。')
        else:
            result.update(state='stopped', message='扫描服务当前未运行。修改设置不会自动拉起服务。')
    except (OSError, ValueError, AttributeError):
        pass
    try:
        state = load_state(root / 'state/tweets.json', configured_account())
        result.update(last_success_at=state.get('last_success_at'), tweet_count=len(state['tweets']))
        result['latest_tweet'] = latest_preview(state)
        result['pipeline'] = pipeline_status(state, root)
        observation = state.get('scan_observation', {})
        if isinstance(observation, dict):
            if observation.get('coverage') in ('public_preview', 'visible_only'):
                result['coverage'] = observation['coverage']
            for key in ('unique_posts', 'new_posts'):
                value = observation.get(key)
                if type(value) is int and value >= 0:
                    result[key] = value
            tweet_id = observation.get('latest_visible_id')
            if isinstance(tweet_id, str) and tweet_id.isascii() and tweet_id.isdecimal():
                result['latest_visible_id'] = tweet_id
                result['latest_visible_at'] = state['tweets'].get(tweet_id, {}).get('published_at')
            if result['coverage'] == 'public_preview':
                result['warning'] = 'X 当前显示公开预览，无法确认已覆盖最新推文；只监控页面实际展示的内容。'
                if result['state'] == 'running':
                    result['message'] = '后台正在读取，但当前公开预览不能保证包含最新推文。'
    except (OSError, ValueError, RuntimeError):
        result['message'] += ' 推文状态文件暂时不可读，未修改任何文件。'
    return result
