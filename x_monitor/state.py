"""Strict local state, nonblocking POSIX process lock, and atomic persistence."""
from __future__ import annotations

import copy
import fcntl
import json
import os
import re
import tempfile
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path

SCHEMA_VERSION = 1


class StateError(RuntimeError):
    pass


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat().replace('+00:00', 'Z')


def require_time(value: object, label: str) -> None:
    try:
        if not isinstance(value, str):
            raise ValueError()
        parsed = datetime.fromisoformat(value.replace('Z', '+00:00'))
        if parsed.utcoffset() is None:
            raise ValueError()
    except (ValueError, TypeError):
        raise StateError(f'{label} must be an ISO timestamp with timezone') from None


def new_state(account: str) -> dict:
    return {
        'schema_version': SCHEMA_VERSION,
        'account': {'handle': account, 'url': f'https://x.com/{account}'},
        'created_at': utc_now(),
        'baseline_completed_at': None,
        'tweets': {},
    }


def validate(state: object, account: str) -> dict:
    if not isinstance(state, dict) or type(state.get('schema_version')) is not int or state['schema_version'] != SCHEMA_VERSION:
        raise StateError('Unsupported or missing schema_version; no files changed')
    meta = state.get('account')
    if not isinstance(meta, dict) or meta.get('handle') != account or meta.get('url') != f'https://x.com/{account}':
        raise StateError('State account does not match the requested account')
    require_time(state.get('created_at'), 'created_at')
    if 'baseline_completed_at' not in state:
        raise StateError('Missing baseline_completed_at')
    if 'last_success_at' in state:
        require_time(state['last_success_at'], 'last_success_at')
    if state.get('baseline_completed_at') is not None:
        require_time(state['baseline_completed_at'], 'baseline_completed_at')
    tweets = state.get('tweets')
    if not isinstance(tweets, dict):
        raise StateError('tweets must be an object keyed by tweet ID')
    for key, tweet in tweets.items():
        if not isinstance(key, str) or not re.fullmatch(r'[0-9]+', key) or not isinstance(tweet, dict) or tweet.get('id') != key:
            raise StateError('Invalid tweet key or mismatched ID')
        if not isinstance(tweet.get('author'), str) or tweet['author'].lower() != account.lower() or tweet.get('url') != f'https://x.com/{tweet["author"]}/status/{key}':
            raise StateError(f'Invalid author or URL for {key}')
        if not isinstance(tweet.get('text'), str) or type(tweet.get('baseline')) is not bool:
            raise StateError(f'Invalid text or baseline flag for {key}')
        require_time(tweet.get('published_at'), f'{key}.published_at')
        require_time(tweet.get('first_seen_at'), f'{key}.first_seen_at')
        if tweet.get('post_kind') not in ('original', 'quote') or tweet.get('reply_classification') not in ('unknown', 'explicit_reply'):
            raise StateError(f'Invalid classification for {key}')
        if 'analysis' in tweet:
            analysis = tweet['analysis']
            if not isinstance(analysis, dict) or not isinstance(analysis.get('status'), str):
                raise StateError(f'Invalid analysis for {key}')
        for field in ('translation', 'delivery'):
            stage = tweet.get(field)
            if not isinstance(stage, dict) or not isinstance(stage.get('status'), str) or not stage['status']:
                raise StateError(f'Invalid {field} for {key}')
        delivery = tweet['delivery']
        if delivery['status'] == 'per_target':
            targets = delivery.get('targets')
            if not isinstance(targets, dict):
                raise StateError(f'Invalid delivery targets for {key}')
            for target, record in targets.items():
                if not re.fullmatch(r'[a-f0-9]{64}', target) or not isinstance(record, dict):
                    raise StateError(f'Invalid delivery target for {key}')
                if record.get('status') not in ('pending', 'sending', 'sent', 'failed', 'uncertain'):
                    raise StateError(f'Invalid delivery target status for {key}')
                if record['status'] == 'sent':
                    require_time(record.get('sent_at'), f'{key}.delivery.sent_at')
    return state


def _unique_pairs(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise StateError(f'Duplicate JSON key: {key}')
        result[key] = value
    return result


def load_state(path: Path, account: str) -> dict:
    if not path.exists():
        if path.with_name(path.name + '.bak').exists():
            raise StateError('State is missing but backup exists; restore deliberately instead of silently starting over')
        return new_state(account)
    try:
        state = json.loads(path.read_text(encoding='utf-8'), object_pairs_hook=_unique_pairs,
                           parse_constant=lambda value: (_ for _ in ()).throw(StateError(f'Invalid JSON constant: {value}')))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise StateError(f'Cannot read state {path}: {exc}; refusing to replace it') from exc
    return validate(state, account)


@contextmanager
def state_lock(path: Path):
    path.parent.mkdir(parents=True, exist_ok=True)
    lock_path = path.with_name(path.name + '.lock')
    # Never unlink lock files: doing so can create separate locked inodes.
    with lock_path.open('a+b') as lock:
        os.chmod(lock_path, 0o600)
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise StateError(f'Another collector holds {lock_path}') from None
        try:
            yield
        finally:
            fcntl.flock(lock, fcntl.LOCK_UN)


def _atomic_bytes(path: Path, payload: bytes) -> None:
    fd, temp_name = tempfile.mkstemp(prefix=f'.{path.name}.', suffix='.tmp', dir=path.parent)
    try:
        with os.fdopen(fd, 'wb') as out:
            out.write(payload)
            out.flush()
            os.fsync(out.fileno())
        os.replace(temp_name, path)
        directory_fd = os.open(path.parent, os.O_RDONLY)
        try:
            os.fsync(directory_fd)
        finally:
            os.close(directory_fd)
    finally:
        if os.path.exists(temp_name):
            os.unlink(temp_name)


def save_state(path: Path, state: dict, account: str) -> None:
    """Caller must hold state_lock for the whole read/collect/save transaction."""
    validate(state, account)
    payload = (json.dumps(state, ensure_ascii=False, indent=2, allow_nan=False) + '\n').encode('utf-8')
    if path.exists():
        # A corrupt current file is never replaced or copied over a good backup.
        load_state(path, account)
        _atomic_bytes(path.with_name(path.name + '.bak'), path.read_bytes())
    _atomic_bytes(path, payload)


def add_tweet(state: dict, identity: dict, content: dict, baseline: bool) -> bool:
    tweet_id = identity['id']
    if tweet_id in state['tweets']:
        return False
    tweet = {key: identity[key] for key in ('id', 'author', 'published_at', 'url')}
    if identity.get('published_at_source') == 'snowflake_id':
        # Exact integer timestamp encoded in modern X IDs, never guessed from '2 hours ago'.
        milliseconds = (int(tweet_id) >> 22) + 1288834974657
        published = datetime(1970, 1, 1, tzinfo=timezone.utc) + timedelta(milliseconds=milliseconds)
        tweet['published_at'] = published.isoformat(timespec='milliseconds').replace('+00:00', 'Z')
        tweet['published_at_source'] = 'snowflake_id'
        tweet['published_at_display'] = identity.get('published_at_display', '')
    else:
        tweet['published_at_source'] = 'dom_time'
    tweet.update({key: content[key] for key in ('text', 'post_kind', 'reply_classification')})
    tweet.update(first_seen_at=utc_now(), baseline=baseline,
                 translation={'status': 'pending'}, delivery={'status': 'pending'})
    # Validate before updating memory; never rewrite existing per-ID records.
    candidate = copy.copy(state)
    candidate['tweets'] = {tweet_id: tweet}
    validate(candidate, state['account']['handle'])
    state['tweets'][tweet_id] = tweet
    return True
