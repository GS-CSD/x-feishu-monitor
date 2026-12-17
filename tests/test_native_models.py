import io
import json
import urllib.error
import tempfile
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

from x_monitor.native_models import (parse_pi_output, parse_codex_sse, native_config, run_codex,
                                     validate_native_config, run_pi, read_codex_credentials)
from x_monitor.settings import handle_action
from x_monitor.model_errors import TranslationError
from x_monitor.translation import model_text, model_key, load_config

PI_CONFIG = {'backend': 'pi', 'source': 'pi-user', 'provider': 'custom', 'model': 'test'}
CODEX_CONFIG = {'backend': 'codex', 'source': 'codex-user', 'provider': 'openai-codex', 'model': 'test'}


class NativeModelTests(unittest.TestCase):
    def test_pi_requires_complete_response_and_rejects_tool_events(self):
        message = {'type': 'message_end', 'message': {'role': 'assistant', 'stopReason': 'stop',
                                                    'content': [{'type': 'text', 'text': '你好'}]}}
        raw = json.dumps(message) + '\n' + json.dumps({'type': 'agent_settled', 'aborted': False})
        self.assertEqual(parse_pi_output(raw), '你好')
        for bad in [json.dumps(message), raw.replace('"stop"', '"length"'),
                    json.dumps({'type': 'tool_execution_start'}) + '\n' + raw]:
            with self.assertRaises(TranslationError):
                parse_pi_output(bad)

    def test_codex_requires_completed_response_never_uses_partial(self):
        final = {'type': 'response.completed', 'response': {'status': 'completed', 'output': [
            {'type': 'message', 'content': [{'type': 'output_text', 'text': '你好'}]}]}}
        self.assertEqual(parse_codex_sse('data: ' + json.dumps(final) + '\n\n'), '你好')
        for bad in [ {'type': 'response.output_text.delta', 'delta': 'partial'},
                     {'type': 'response.incomplete'},
                     {'type': 'response.completed', 'response': {'status': 'completed', 'output': [{'type': 'function_call'}]}}]:
            with self.assertRaises(TranslationError):
                parse_codex_sse('data: ' + json.dumps(bad) + '\n\n')

    def test_codex_safe_failure_details_and_retryability(self):
        for kind, response, code, retryable in [
            ('error', {'error': {'code': 'rate_limit_exceeded'}}, 'rate_limit', True),
            ('response.failed', {'response': {'error': {'code': 'invalid_api_key'}}}, 'authentication_error', False),
            ('response.failed', {}, 'server_error', True),
            ('response.incomplete', {'response': {'incomplete_details': {'reason': 'max_output_tokens'}}}, 'output_limit', False),
            ('response.completed', {'response': {'status': 'failed', 'error': {'code': 'model_not_found'}}}, 'model_unavailable', False),
            ('response.completed', {'response': {'status': 'incomplete', 'incomplete_details': {'reason': 'content_filter'}}}, 'content_filter', False),
            ('error', {'code': 'SECRET_UNKNOWN_CODE'}, 'service_error', True),
        ]:
            with self.subTest(kind=kind, code=code):
                event = {'type': kind, 'message': 'SECRET_MESSAGE', **response}
                with self.assertRaises(TranslationError) as caught:
                    parse_codex_sse('data: ' + json.dumps(event) + '\n\n')
                self.assertEqual(caught.exception.code, code)
                self.assertEqual(caught.exception.retryable, retryable)
                self.assertNotIn('SECRET', str(caught.exception))

    def test_codex_http_errors_read_bounded_json_and_never_echo_body(self):
        for status, body, code, retryable in [
            (400, {'error': {'code': 'model_not_found', 'message': 'SECRET_BODY'}}, 'model_unavailable', False),
            (429, {'error': {'message': 'SECRET_BODY'}}, 'rate_limit', True),
            (401, {'error': {'code': 'server_error'}}, 'authentication_error', False),
            (403, {}, 'permission_denied', False),
            (503, {}, 'server_error', True),
        ]:
            stream = io.BytesIO(json.dumps(body).encode())
            error = urllib.error.HTTPError('https://example.invalid/SECRET', status, 'SECRET_REASON', {'secret': 'SECRET_HEADER'}, stream)
            with patch('x_monitor.native_models.read_codex_credentials', return_value=('SECRET_TOKEN', 'SECRET_ACCOUNT')), \
                 patch('x_monitor.native_models.urllib.request.build_opener') as opener, \
                 patch.object(error, 'read', wraps=error.read) as read:
                opener.return_value.open.side_effect = error
                with self.assertRaises(TranslationError) as caught:
                    run_codex(CODEX_CONFIG, 'text', 'system')
                self.assertEqual((caught.exception.code, caught.exception.retryable), (code, retryable))
                self.assertNotIn('SECRET', str(caught.exception))
                read.assert_called_once_with(65536)

    def test_codex_http_untrusted_non_json_and_oversize_body(self):
        for body in [b'SECRET_HTML', b'{"error":{"message":"' + b'SECRET' * 12000]:
            error = urllib.error.HTTPError('https://example.invalid', 502, 'SECRET', {}, io.BytesIO(body))
            with patch('x_monitor.native_models.read_codex_credentials', return_value=('token', 'account')), \
                 patch('x_monitor.native_models.urllib.request.build_opener') as opener, \
                 patch.object(error, 'read', wraps=error.read) as read:
                opener.return_value.open.side_effect = error
                with self.assertRaises(TranslationError) as caught:
                    run_codex(CODEX_CONFIG, 'text', 'system')
                self.assertEqual((caught.exception.code, caught.exception.retryable), ('server_error', True))
                self.assertNotIn('SECRET', str(caught.exception))
                read.assert_called_once_with(65536)

    def test_codex_malformed_streams_are_safe_and_tool_items_rejected(self):
        for raw in ['data: {"type":', 'data: []\n\n',
                    'data: {"type":"response.completed","response":null}\n\n']:
            with self.assertRaises(TranslationError) as caught:
                parse_codex_sse(raw)
            self.assertEqual((caught.exception.code, caught.exception.retryable), ('invalid_response', True))
        for event in [
            {'type': 'response.output_item.added', 'item': {'type': 'function_call', 'arguments': 'SECRET'}},
            {'type': 'response.completed', 'response': {'status': 'completed', 'output': [
                {'type': 'message', 'content': [{'type': 'output_text', 'text': 'OK'}, {'type': 'tool_call'}]}]}},
        ]:
            with self.assertRaises(TranslationError) as caught:
                parse_codex_sse('data: ' + json.dumps(event) + '\n\n')
            self.assertEqual((caught.exception.code, caught.exception.retryable), ('invalid_response', False))
            self.assertNotIn('SECRET', str(caught.exception))

    def test_pi_truncation_retryable_but_unknown_failure_not_retryable(self):
        for raw in ['', '{"type":']:
            with self.assertRaises(TranslationError) as caught:
                parse_pi_output(raw)
            self.assertEqual((caught.exception.code, caught.exception.retryable), ('invalid_response', True))
        for raw in [
            json.dumps({'type': 'agent_settled', 'aborted': True}),
            json.dumps({'type': 'message_end', 'message': {'role': 'assistant', 'stopReason': 'error', 'errorMessage': 'SECRET'}}),
        ]:
            with self.assertRaises(TranslationError) as caught:
                parse_pi_output(raw)
            self.assertFalse(caught.exception.retryable)
            self.assertNotIn('SECRET', str(caught.exception))

    def test_credentials_only_use_mock_user_home_and_reject_header_injection(self):
        with tempfile.TemporaryDirectory() as folder, \
             patch('x_monitor.native_models.Path.home', return_value=Path(folder)):
            auth = Path(folder) / '.codex/auth.json'
            auth.parent.mkdir()
            for tokens in [
                {'access_token': 'SECRET\\nHEADER', 'account_id': 'account'},
                {'access_token': 'token', 'account_id': 'SECRET\\rHEADER'},
                {},
            ]:
                # Use real control characters in these synthetic credentials.
                tokens = {key: value.replace('\\n', '\n').replace('\\r', '\r') for key, value in tokens.items()}
                auth.write_text(json.dumps({'tokens': tokens}))
                with self.assertRaises(TranslationError) as caught:
                    read_codex_credentials()
                self.assertNotIn('SECRET', str(caught.exception))
            auth.write_text(json.dumps({'tokens': {'access_token': 'FAKE', 'account_id': 'FAKE_ACCOUNT'}}))
            self.assertEqual(read_codex_credentials(), ('FAKE', 'FAKE_ACCOUNT'))

    def test_codex_truncation_and_network_are_retryable(self):
        with self.assertRaises(TranslationError) as caught:
            parse_codex_sse('data: {"type":"response.output_text.delta","delta":"partial"}\n\n')
        self.assertEqual((caught.exception.code, caught.exception.retryable), ('invalid_response', True))
        with patch('x_monitor.native_models.read_codex_credentials', return_value=('token', 'account')), \
             patch('x_monitor.native_models.urllib.request.build_opener') as opener:
            opener.return_value.open.side_effect = urllib.error.URLError('SECRET_NETWORK')
            with self.assertRaises(TranslationError) as caught:
                run_codex(CODEX_CONFIG, 'text', 'system')
            self.assertEqual((caught.exception.code, caught.exception.retryable), ('network_error', True))
            self.assertNotIn('SECRET', str(caught.exception))

    def test_failed_provider_event_is_not_misreported_as_invalid_text(self):
        cases = [
            ({'type': 'error', 'code': 'unrecognized_upstream_failure', 'message': 'SECRET_BODY'}, 'service_error', True),
            ({'type': 'response.failed', 'response': {'error': {'code': 'unknown_code', 'type': 'server_error', 'message': 'SECRET_BODY'}}}, 'server_error', True),
            ({'type': 'error', 'code': 'invalid_prompt', 'message': 'SECRET_BODY'}, 'invalid_request', False),
            ({'type': 'response.failed', 'response': {'error': {'code': 'unknown_code', 'type': 'invalid_request_error'}}}, 'invalid_request', False),
        ]
        for event, code, retryable in cases:
            with self.subTest(code=code):
                with self.assertRaises(TranslationError) as caught:
                    parse_codex_sse('data: ' + json.dumps(event) + '\n\n')
                self.assertEqual((caught.exception.code, caught.exception.retryable), (code, retryable))
                self.assertNotIn('SECRET', str(caught.exception))

    def test_native_does_not_read_project_api_key(self):
        with patch('x_monitor.translation.read_secret', side_effect=AssertionError('no API credential access')):
            self.assertEqual(model_key(PI_CONFIG), '')
            self.assertEqual(model_key(CODEX_CONFIG), '')
        with patch('x_monitor.native_models.native_text', return_value='native text') as native:
            self.assertEqual(model_text('text', PI_CONFIG, '', 'system'), 'native text')
            native.assert_called_once()

    def test_native_source_boundary_and_selection(self):
        rows = [{'selection_id': 'one', 'source': 'pi-user', 'provider': 'custom', 'id': 'm'}]
        with patch('x_monitor.local_models.discover_local_models', return_value={'models': rows}), \
             patch('x_monitor.native_models.pi_binary', return_value='/bin/pi'):
            self.assertEqual(native_config('one')['backend'], 'pi')
            with self.assertRaises(ValueError):
                native_config('unknown')
        with self.assertRaises(TranslationError):
            validate_native_config({**CODEX_CONFIG, 'source': 'codex-cindy'})

    def test_native_save_does_not_store_keys_or_change_other_config(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'translation.json'
            selected = {**PI_CONFIG, 'selection_id': 'id', 'base_url': '', 'wire_protocol': 'native-pi'}
            with patch('x_monitor.native_models.native_config', return_value=selected), \
                 patch('x_monitor.settings.read_secret', side_effect=AssertionError()), \
                 patch('x_monitor.settings.save_secret', side_effect=AssertionError()):
                handle_action('save', {'backend': 'pi', 'selection_id': 'id', 'enabled': True, 'api_key': 'DO_NOT_STORE'}, path)
            self.assertNotIn('DO_NOT_STORE', path.read_text())
            self.assertEqual(load_config(path)['backend'], 'pi')

    def test_codex_request_has_no_tools_and_official_endpoint_only(self):
        class Response:
            def __enter__(self): return self
            def __exit__(self, *a): pass
            def read(self, size):
                return b'data: {"type":"response.completed","response":{"status":"completed","output":[{"type":"message","content":[{"type":"output_text","text":"OK"}]}]}}\n\n'
        with patch('x_monitor.native_models.read_codex_credentials', return_value=('TOKEN_PRIVATE', 'ACCOUNT_PRIVATE')), \
             patch('x_monitor.native_models.urllib.request.build_opener') as opener:
            opener.return_value.open.return_value = Response()
            self.assertEqual(run_codex(CODEX_CONFIG, 'untrusted text', 'system'), 'OK')
            from x_monitor.translation import NoRedirect
            self.assertIsInstance(opener.call_args.args[0], NoRedirect)
            request = opener.return_value.open.call_args.args[0]
            self.assertEqual(request.full_url, 'https://chatgpt.com/backend-api/codex/responses')
            payload = json.loads(request.data)
            self.assertEqual(payload['tools'], [])
            self.assertEqual(payload['tool_choice'], 'none')
            self.assertFalse(payload['store'])
            self.assertNotIn('TOKEN_PRIVATE', request.data.decode())

    def test_pi_process_receives_no_tool_flags_and_prompt_only_on_stdin(self):
        with tempfile.TemporaryDirectory() as folder:
            script = Path(folder) / 'pi'
            script.write_text('#!' + sys.executable + '\n' + '''import os,sys,json
required=['--no-tools','--no-extensions','--no-mcp','--no-context-files','--no-session','--no-approve']
assert all(flag in sys.argv for flag in required)
assert 'PRIVATE_POST' not in ' '.join(sys.argv)
assert os.getcwd() != os.environ.get('PROJECT_CWD_FOR_TEST')
assert 'PRIVATE_POST' in sys.stdin.read()
print(json.dumps({'type':'message_end','message':{'role':'assistant','stopReason':'stop','content':[{'type':'text','text':'OK'}]}}))
print(json.dumps({'type':'agent_settled','aborted':False}))
''')
            script.chmod(0o700)
            with patch('x_monitor.native_models.pi_binary', return_value=str(script)):
                self.assertEqual(run_pi(PI_CONFIG, 'PRIVATE_POST', 'system'), 'OK')

    def test_pi_unknown_execution_failure_is_not_blindly_retried(self):
        with tempfile.TemporaryDirectory() as folder:
            script = Path(folder) / 'pi'
            script.write_text('#!' + sys.executable + '\nimport sys; sys.stderr.write("SECRET_FAILURE"); sys.exit(1)\n')
            script.chmod(0o700)
            with patch('x_monitor.native_models.pi_binary', return_value=str(script)):
                with self.assertRaises(TranslationError) as caught:
                    run_pi(PI_CONFIG, 'post', 'system')
            self.assertFalse(caught.exception.retryable)
            self.assertNotIn('SECRET', str(caught.exception))

    def test_pi_timeout_terminates_process(self):
        with tempfile.TemporaryDirectory() as folder:
            script = Path(folder) / 'pi'
            script.write_text('#!' + sys.executable + '\nimport time; time.sleep(30)\n')
            script.chmod(0o700)
            with patch('x_monitor.native_models.pi_binary', return_value=str(script)), \
                 patch('x_monitor.native_models.TIMEOUT', 0.05):
                with self.assertRaises(TranslationError) as caught:
                    run_pi(PI_CONFIG, 'post', 'system')
                self.assertTrue(caught.exception.retryable)
                self.assertEqual(caught.exception.code, 'network_error')

    def test_account_change_blocks_codex_dispatch(self):
        with patch('x_monitor.native_models.read_codex_credentials', side_effect=[('one', 'account'), ('two', 'account')]), \
             patch('x_monitor.native_models.urllib.request.build_opener') as opener:
            with self.assertRaises(TranslationError):
                run_codex(CODEX_CONFIG, 'text', 'system')
            opener.assert_not_called()


if __name__ == '__main__':
    unittest.main()
