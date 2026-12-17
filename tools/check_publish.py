#!/usr/bin/env python3
"""Fail closed on non-allowlisted paths and credential-shaped content.

Default: inspect BOTH tracked working files and the staged blobs (not just diffs).
--tree: inspect a pristine export before a Git repository has been created.
Diagnostics contain only a path and category, never matched content.
"""
from __future__ import annotations

import argparse
from pathlib import Path, PurePosixPath
import re
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[1]
ROOT_FILES = frozenset('monitor.py supervisor.py settings_server.py setup_translation_key.py retry_delivery.py requirements.txt .gitignore README.md'.split())
MODULES = frozenset('__init__ account analysis collector delivery delivery_settings dom hidden_browser local_models manual_test model_errors model_retry native_models pipeline_status runtime_status scan_settings secrets settings state translation'.split())
TESTS = frozenset('account analysis_response check_publish cli delivery dom hidden_browser local_models manual_test model_errors model_retry monitor_pipeline monitor_recovery native_models pipeline_status robots runtime_status scan_settings settings settings_ui state supervisor translation'.split())
EXTRA = frozenset({
    'web/settings.css', 'web/settings.html', 'web/settings.js',
    'tests/fixtures/public_timeline.html', 'tests/fixtures/timeline.html',
    'x_monitor/browser_bootstrap/blank.html', 'x_monitor/browser_bootstrap/blank.js',
    'x_monitor/browser_bootstrap/bootstrap.js', 'x_monitor/browser_bootstrap/manifest.json',
    'macos/local.x-feishu-monitor.plist.example',
    'macos/local.x-feishu-monitor.settings.plist.example',
    'tools/check_publish.py', '.githooks/pre-commit',
})
PATTERNS = {
    'private-key': re.compile(rb'-----BEGIN (?:[A-Z0-9]+ )*PRIVATE KEY-----'),
    'jwt': re.compile(rb'\beyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{10,}\b'),
    'github-token': re.compile(rb'\b(?:gh[pousr]_[A-Za-z0-9]{36,}|github_pat_[A-Za-z0-9_]{22,})\b'),
    'openai-token': re.compile(rb'\bsk-(?:proj-|svcacct-)?[A-Za-z0-9_-]{20,}\b'),
    'feishu-hook': re.compile(rb'https://(?:open\.feishu\.cn|open\.larksuite\.com)/open-apis/bot/v2/hook/[A-Za-z0-9_-]{20,}', re.I),
    'personal-home': re.compile(rb'/(?:Users|home)/[A-Za-z0-9_.-]+/'),
}
EMAIL = re.compile(rb'\b[A-Za-z0-9_.+-]+@([A-Za-z0-9.-]+\.[A-Za-z]{2,})\b')


def allowed_path(name):
    p = PurePosixPath(name)
    if p.is_absolute() or '..' in p.parts or str(p) != name:
        return False
    if name in ROOT_FILES or name in EXTRA:
        return True
    if len(p.parts) == 2 and p.parts[0] == 'x_monitor':
        return p.suffix == '.py' and p.stem in MODULES
    if len(p.parts) == 2 and p.parts[0] == 'tests':
        return p.suffix == '.py' and p.stem.startswith('test_') and p.stem[5:] in TESTS
    return False


def content_categories(data):
    found = [label for label, pattern in PATTERNS.items() if pattern.search(data)]
    for match in EMAIL.finditer(data):
        domain = match[1].lower()
        if not (domain in (b'example.com', b'example.org', b'example.net')
                or domain.endswith((b'.test', b'.invalid', b'.example'))):
            found.append('email')
            break
    return found


def git(*args):
    return subprocess.check_output(['git', '-C', str(ROOT), *args], stderr=subprocess.DEVNULL)


def inspect(name, data, findings):
    if not allowed_path(name):
        findings.add((name, 'path-not-allowlisted'))
    for category in content_categories(data):
        findings.add((name, category))


def scan(tree=False):
    findings = set()
    if tree:
        entries = [(p.relative_to(ROOT).as_posix(), p) for p in ROOT.rglob('*') if p.is_file() or p.is_symlink()]
    else:
        # Refuse to scan an enclosing repository by accident.
        if Path(git('rev-parse', '--show-toplevel').decode().strip()).resolve() != ROOT:
            raise ValueError('not-repository-root')
        names = git('ls-files', '-z', '--cached').decode('utf-8').split('\0')
        entries = [(name, ROOT / name) for name in set(names) if name]
        # Read the index independently: a cleaned worktree must not hide a staged secret.
        for entry in git('ls-files', '--stage', '-z').split(b'\0'):
            if not entry:
                continue
            metadata, raw_name = entry.split(b'\t', 1)
            mode, oid, stage = metadata.split()
            name = raw_name.decode('utf-8')
            if mode not in (b'100644', b'100755') or stage != b'0':
                findings.add((name, 'index-file-type'))
            if mode in (b'100644', b'100755', b'120000'):
                inspect(name, git('cat-file', 'blob', oid.decode('ascii')), findings)
            elif not allowed_path(name):
                findings.add((name, 'path-not-allowlisted'))
    for name, path in entries:
        if path.is_symlink() or any(parent.is_symlink() for parent in path.parents if parent != ROOT):
            findings.add((name, 'symlink'))
            continue
        if not path.exists():
            if not allowed_path(name):
                findings.add((name, 'path-not-allowlisted'))
            continue
        if not path.is_file():
            findings.add((name, 'file-type'))
            continue
        inspect(name, path.read_bytes(), findings)
    return findings


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--tree', action='store_true', help='scan all export files without Git')
    args = parser.parse_args()
    try:
        findings = scan(args.tree)
    except (OSError, ValueError, subprocess.SubprocessError, UnicodeError):
        print('.: scan-failed', file=sys.stderr)
        return 1
    for path, category in sorted(findings):
        # repr escapes malicious filenames; matched secret values are never printed.
        print(f'{path!r}: {category}', file=sys.stderr)
    if findings:
        return 1
    print('Publish scan passed.')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
