"""Validated local account selection; never include the supplied value in errors."""
from __future__ import annotations

import os
import re


def configured_account():
    value = os.environ.get('X_MONITOR_ACCOUNT', 'example_account')
    if not re.fullmatch(r'[A-Za-z0-9_]{1,15}', value):
        raise ValueError('X_MONITOR_ACCOUNT must contain 1..15 ASCII letters, digits or underscores')
    return value.lower()
