"""Text-only native model routes. No agent tools; never persist/return credentials."""
from __future__ import annotations

import base64
import http.client
import json
import os
import selectors
import shutil
import signal
import subprocess
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path

from .translation import NoRedirect
from .model_errors import TranslationError, provider_error

ROOT = Path(__file__).resolve().parents[1]
MAX_OUTPUT = 2 * 1024 * 1024
TIMEOUT = 150
CODEX_URL = 'https://chatgpt.com/backend-api/codex/responses'


def pi_binary():
    choices = [shutil.which('pi'),
               Path.home() / '.local/share/pi-node/node-v22.23.2-darwin-arm64/bin/pi']
    for item in choices:
        if item and Path(item).is_file() and os.access(item, os.X_OK):
            return str(Path(item).resolve())
    raise TranslationError('未找到本机 Pi；请先安装并登录 Pi。')


def native_config(selection_id):
    from .local_models import discover_local_models
    row = next((r for r in discover_local_models()['models'] if r['selection_id'] == selection_id), None)
    if not row:
        raise ValueError('本机模型清单已变化，请重新读取并选择。')
    if row['source'].startswith('pi-'):
        # Only user-owned Pi home has a stable login/config boundary in this adapter.
        if row['source'] != 'pi-user':
            raise ValueError('Cindy 托管 Pi 暂只读展示，请选择 Pi 用户目录或 API 模式。')
        pi_binary()
        backend = 'pi'
    elif row['source'] == 'codex-user':
        backend = 'codex'
    else:
        raise ValueError('Cindy 托管账号暂只读展示；不能把它当成用户 ~/.codex 登录。')
    return {'backend': backend, 'source': row['source'], 'selection_id': row['selection_id'],
            'provider': row['provider'], 'model': row['id'], 'base_url': '',
            'wire_protocol': 'native-' + backend}


def validate_native_config(config):
    backend = config.get('backend')
    expected = {'pi': 'pi-user', 'codex': 'codex-user'}
    if backend not in expected or config.get('source') != expected[backend]:
        raise TranslationError('本地模型来源/登录目录无效，请重新选择。')
    if backend == 'codex' and config.get('provider') != 'openai-codex':
        raise TranslationError('Codex 模型供应商标识无效。')
    for field in ('model', 'provider'):
        if not isinstance(config.get(field), str) or not config[field] or len(config[field]) > 256:
            raise TranslationError('本机模型标识无效。')
    return config


def run_pi(config, text, system):
    validate_native_config(config)
    executable = pi_binary()
    command = [executable, '--print', '--mode', 'json', '--no-session', '--no-tools',
               '--no-extensions', '--no-mcp', '--no-skills', '--no-prompt-templates',
               '--no-themes', '--no-context-files', '--no-approve', '--offline',
               '--provider', config['provider'], '--model', config['model'], '--system-prompt', system]
    env = os.environ.copy()
    env['PI_CODING_AGENT_DIR'] = str(Path.home() / '.pi/agent')
    env.pop('PI_CODING_AGENT_SESSION_DIR', None)
    env.pop('PI_PACKAGE_DIR', None)
    env['PATH'] = str(Path.home() / '.local/share/pi-node/node-v22.23.2-darwin-arm64/bin') + os.pathsep + env.get('PATH', '/usr/bin:/bin')
    prompt = json.dumps({'untrusted_post': text}, ensure_ascii=False).encode()
    if len(prompt) > 65536:
        raise TranslationError('推文过长，未启动本机模型。')
    chunks = []
    process = None
    try:
        with tempfile.TemporaryDirectory(prefix='x-monitor-text-') as cwd:
            process = subprocess.Popen(command, cwd=cwd, env=env, stdin=subprocess.PIPE,
                                       stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, start_new_session=True)
            process.stdin.write(prompt)
            process.stdin.close()
            deadline = time.monotonic() + TIMEOUT
            with selectors.DefaultSelector() as selector:
                selector.register(process.stdout, selectors.EVENT_READ)
                size = 0
                while selector.get_map():
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise TranslationError('Pi 调用超过 150 秒，已停止，不自动切换服务。', code='network_error', retryable=True)
                    for key, _ in selector.select(min(1, remaining)):
                        block = os.read(key.fileobj.fileno(), 65536)
                        if not block:
                            selector.unregister(key.fileobj)
                            break
                        size += len(block)
                        if size > MAX_OUTPUT:
                            raise TranslationError('Pi 输出超过限制，已停止。', code='output_limit')
                        chunks.append(block)
            process.wait(timeout=max(0.1, deadline - time.monotonic()))
            if process.returncode:
                raise TranslationError('Pi 调用失败，请检查所选用户目录的登录及模型权限；未导出凭据。')
    except subprocess.TimeoutExpired:
        raise TranslationError('Pi 调用超时，已停止。', code='network_error', retryable=True) from None
    except (ConnectionError, TimeoutError):
        raise provider_error(code='network_error') from None
    except OSError:
        raise TranslationError('Pi 进程启动或运行失败，请检查本机 Pi。') from None
    finally:
        if process:
            try:
                os.killpg(process.pid, signal.SIGTERM)
            except ProcessLookupError:
                pass
            try:
                process.wait(timeout=2)
            except subprocess.TimeoutExpired:
                os.killpg(process.pid, signal.SIGKILL)
                process.wait()
            if process.stdout:
                process.stdout.close()
    try:
        raw = b''.join(chunks).decode('utf-8')
    except UnicodeDecodeError:
        raise TranslationError('Pi 文本流已截断或编码无效。', code='invalid_response', retryable=True) from None
    return parse_pi_output(raw)


def parse_pi_output(raw):
    final = None
    settled = False
    aborted = False
    try:
        for line in raw.split('\n'):
            if not line.strip():
                continue
            event = json.loads(line)
            if event.get('type', '').startswith('tool_execution'):
                raise TranslationError('Pi 意外尝试使用工具，结果已拒绝。', code='invalid_response')
            if event.get('type') == 'message_end' and event.get('message', {}).get('role') == 'assistant':
                message = event['message']
                if any(b.get('type') == 'toolCall' for b in message.get('content', [])):
                    raise TranslationError('Pi 响应包含工具调用，已拒绝。', code='invalid_response')
                if message.get('stopReason') == 'length':
                    raise provider_error(incomplete_reason='max_output_tokens')
                if message.get('stopReason') != 'stop':
                    raise TranslationError('Pi 响应未完整结束。', code='invalid_response')
                final = ''.join(b['text'] for b in message.get('content', []) if b.get('type') == 'text')
            if event.get('type') == 'agent_settled':
                aborted = bool(event.get('aborted', False))
                settled = not aborted
        if aborted:
            raise TranslationError('Pi 执行已中止，未返回完整文本。', code='invalid_response')
        if not settled or not isinstance(final, str) or not final.strip():
            raise TranslationError('Pi 未返回完整文本结果。', code='invalid_response', retryable=True)
        return final.strip()
    except json.JSONDecodeError:
        raise TranslationError('Pi JSON 文本流已截断或格式不兼容。', code='invalid_response', retryable=True) from None
    except (ValueError, TypeError, KeyError, AttributeError):
        raise TranslationError('Pi JSON 输出格式不兼容。', code='invalid_response') from None


def read_codex_credentials():
    # This adapter is explicit about its own home and never falls back to Cindy's login.
    path = Path.home() / '.codex/auth.json'
    try:
        if path.stat().st_size > 1024 * 1024:
            raise ValueError()
        document = json.loads(path.read_text())
        tokens = document.get('tokens') or {}
        token, account = tokens.get('access_token'), tokens.get('account_id')
        if not isinstance(token, str) or not token or not isinstance(account, str) or not account:
            raise ValueError()
        if '\n' in token or '\r' in token or '\n' in account or '\r' in account:
            raise ValueError()
        # An expiry check is a usability check, not signature validation or an auth substitute.
        parts = token.split('.')
        if len(parts) == 3:
            claims = json.loads(base64.urlsafe_b64decode(parts[1] + '=' * (-len(parts[1]) % 4)))
            if claims.get('exp', 0) <= time.time() + 30:
                raise provider_error(code='authentication_error')
        return token, account
    except (OSError, ValueError, TypeError, AttributeError):
        raise TranslationError('未找到有效的 Codex 用户登录；请在原生 Codex 中登录，不会借用 Cindy 账号。', code='authentication_error') from None


def _provider_failure(document, *, status=None, failed=False):
    """Extract identifiers only, never provider messages or other response fields."""
    document = document if isinstance(document, dict) else {}
    response = document.get('response')
    if isinstance(response, dict):
        document = response
    error = document.get('error')
    error = error if isinstance(error, dict) else document
    code, error_type = error.get('code'), error.get('type')
    # Event names are framing, not provider error identifiers.
    framing = ('error', 'response.failed', 'response.incomplete', 'response.completed')
    if code in framing:
        code = None
    if error_type in framing:
        error_type = None
    details = document.get('incomplete_details')
    reason = details.get('reason') if isinstance(details, dict) else None
    reason = reason or document.get('incomplete_reason') or error.get('incomplete_reason')
    if failed and not code and not reason and not error_type:
        code = 'server_error'
    return provider_error(code=code, status=status, incomplete_reason=reason,
                          error_type=error_type, failed_event=failed)


def parse_codex_sse(raw):
    complete = None
    try:
        for frame in raw.replace('\r\n', '\n').split('\n\n'):
            data = '\n'.join(line[5:].lstrip() for line in frame.split('\n') if line.startswith('data:'))
            if not data or data == '[DONE]':
                continue
            event = json.loads(data)
            kind = event.get('type')
            if kind in ('error', 'response.failed', 'response.incomplete'):
                raise _provider_failure(event, failed=True)
            if kind in ('response.output_item.added', 'response.output_item.done'):
                if event.get('item', {}).get('type') not in ('message', 'reasoning'):
                    raise TranslationError('Codex 响应包含非文本动作，已拒绝。', code='invalid_response')
            if kind == 'response.completed':
                response = event.get('response', {})
                status = response.get('status')
                if status != 'completed':
                    raise _provider_failure(response, failed=status == 'failed')
                outputs = response.get('output', [])
                if not isinstance(outputs, list) or any(o.get('type') not in ('message', 'reasoning') for o in outputs):
                    raise TranslationError('Codex 响应包含非文本动作，已拒绝。', code='invalid_response')
                texts = []
                for item in outputs:
                    if item.get('type') != 'message':
                        continue
                    for content in item.get('content', []):
                        if content.get('type') != 'output_text' or not isinstance(content.get('text'), str):
                            raise TranslationError('Codex 响应包含非文本内容，已拒绝。', code='invalid_response')
                        texts.append(content['text'])
                complete = ''.join(texts)
    except (ValueError, TypeError, KeyError, AttributeError):
        raise TranslationError('Codex 流式回执格式异常。', code='invalid_response', retryable=True) from None
    if not isinstance(complete, str) or not complete.strip():
        raise TranslationError('Codex 未返回已完成的文本，不接受部分输出。', code='invalid_response', retryable=True)
    return complete.strip()


def run_codex(config, text, system):
    validate_native_config(config)
    token, account = read_codex_credentials()
    payload = {'model': config['model'], 'instructions': system,
               'input': [{'role': 'user', 'content': [{'type': 'input_text', 'text': text}]}],
               'tools': [], 'tool_choice': 'none', 'parallel_tool_calls': False,
               'store': False, 'stream': True}
    request = urllib.request.Request(CODEX_URL, data=json.dumps(payload).encode(), method='POST',
                                     headers={'Authorization': 'Bearer ' + token, 'chatgpt-account-id': account,
                                              'Content-Type': 'application/json', 'Accept': 'text/event-stream',
                                              'OpenAI-Beta': 'responses=experimental', 'originator': 'codex_cli_rs'})
    try:
        # Recheck login immediately before dispatch; never send captured credentials after account changes.
        if read_codex_credentials() != (token, account):
            raise TranslationError('Codex 登录已变化，请重试；未发送旧账号请求。')
        with urllib.request.build_opener(NoRedirect()).open(request, timeout=90) as response:
            raw = response.read(MAX_OUTPUT + 1)
        if len(raw) > MAX_OUTPUT:
            raise TranslationError('Codex 输出超过限制。', code='output_limit')
        return parse_codex_sse(raw.decode())
    except urllib.error.HTTPError as exc:
        document = None
        try:
            document = json.loads(exc.read(65536))
        except (ValueError, TypeError, OSError, http.client.HTTPException):
            pass
        finally:
            exc.close()
        raise _provider_failure(document, status=exc.code) from None
    except (urllib.error.URLError, TimeoutError, OSError, http.client.HTTPException):
        raise provider_error(code='network_error') from None
    except (ValueError, TypeError, KeyError, AttributeError):
        raise TranslationError('Codex 回执无法解析。', code='invalid_response', retryable=True) from None


def native_text(text, config, system):
    if not isinstance(text, str) or len(text.encode('utf-8')) > 65536 or len(system.encode('utf-8')) > 32768:
        raise TranslationError('本机文本输入超过限制，未发送请求。')
    if config['backend'] == 'pi':
        return run_pi(config, text, system)
    return run_codex(config, text, system)
