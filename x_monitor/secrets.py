"""macOS Keychain access. Values never enter argv, logs, JSON files or responses."""
from __future__ import annotations

import ctypes
import hashlib
import subprocess
import sys

SERVICE = 'local.x-feishu-monitor.translation'


def account_for(base_url: str) -> str:
    # Bind a stored key to one exact endpoint; changing servers never forwards the old key.
    return 'endpoint-' + hashlib.sha256(base_url.rstrip('/').encode()).hexdigest()


def read_secret(base_url: str) -> str:
    result = subprocess.run(
        ['security', 'find-generic-password', '-s', SERVICE, '-a', account_for(base_url), '-w'],
        capture_output=True, text=True, check=False,
    )
    if result.returncode or not result.stdout.strip():
        raise ValueError('该地址尚未保存 API Key，请在本地设置页填写。')
    return result.stdout.rstrip('\r\n')


def has_secret(base_url: str) -> bool:
    # Do not read secret bytes just to render configuration status.
    result = subprocess.run(
        ['security', 'find-generic-password', '-s', SERVICE, '-a', account_for(base_url)],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False,
    )
    return result.returncode == 0


def save_secret(base_url: str, password: str) -> None:
    if sys.platform != 'darwin':
        raise ValueError('此版本的安全凭据保存仅支持 macOS 钥匙串。')
    if not password or len(password) > 16384 or '\n' in password or '\r' in password:
        raise ValueError('API Key 不能为空或包含换行。')
    secret = password.encode()
    service, account = SERVICE.encode(), account_for(base_url).encode()
    security = ctypes.CDLL('/System/Library/Frameworks/Security.framework/Security')
    core = ctypes.CDLL('/System/Library/Frameworks/CoreFoundation.framework/CoreFoundation')
    security.SecKeychainFindGenericPassword.argtypes = [ctypes.c_void_p, ctypes.c_uint32, ctypes.c_char_p, ctypes.c_uint32, ctypes.c_char_p, ctypes.c_void_p, ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p)]
    security.SecKeychainFindGenericPassword.restype = ctypes.c_int32
    security.SecKeychainAddGenericPassword.argtypes = [ctypes.c_void_p, ctypes.c_uint32, ctypes.c_char_p, ctypes.c_uint32, ctypes.c_char_p, ctypes.c_uint32, ctypes.c_char_p, ctypes.c_void_p]
    security.SecKeychainAddGenericPassword.restype = ctypes.c_int32
    security.SecKeychainItemModifyAttributesAndData.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_uint32, ctypes.c_char_p]
    security.SecKeychainItemModifyAttributesAndData.restype = ctypes.c_int32
    core.CFRelease.argtypes = [ctypes.c_void_p]
    item = ctypes.c_void_p()
    result = security.SecKeychainFindGenericPassword(None, len(service), service, len(account), account, None, None, ctypes.byref(item))
    if result == -25300:
        result = security.SecKeychainAddGenericPassword(None, len(service), service, len(account), account, len(secret), secret, None)
    elif result == 0:
        try:
            result = security.SecKeychainItemModifyAttributesAndData(item, None, len(secret), secret)
        finally:
            core.CFRelease(item)
    if result:
        raise ValueError(f'钥匙串保存失败（系统状态码 {result}），未启用翻译。')
