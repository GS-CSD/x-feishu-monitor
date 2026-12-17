import json
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from unittest.mock import patch

from settings_server import SettingsServer
from x_monitor.secrets import account_for
from x_monitor.settings import discover_models, handle_action, normalize_url, public_config, parse_models_list_response
from x_monitor.translation import NoRedirect, TranslationError


class SettingsTests(unittest.TestCase):
    def test_keys_are_endpoint_bound(self):
        self.assertEqual(account_for('https://a.test/v1/'), account_for('https://a.test/v1'))
        self.assertNotEqual(account_for('https://a.test/v1'), account_for('https://b.test/v1'))

    def test_reject_unsafe_urls(self):
        for value in ['http://example.com', 'https://key@example.com', 'https://example.com?key=abc']:
            with self.assertRaises(ValueError):
                normalize_url(value)

    def test_discovery_save_and_public_config_do_not_leak_key(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'translation.json'
            data = {'base_url': 'https://example.com/v1', 'api_key': 'TEST-SECRET', 'model': 'test', 'enabled': True}
            with patch('x_monitor.settings.discover_models', return_value=['test']) as discover:
                self.assertEqual(handle_action('models', data, path), {'models': ['test']})
                discover.assert_called_once_with(data['base_url'], 'TEST-SECRET')
            with patch('x_monitor.settings.save_secret') as save:
                result = handle_action('save', data, path)
                save.assert_called_once_with(data['base_url'], 'TEST-SECRET')
            with patch('x_monitor.settings.has_secret', return_value=True):
                public = public_config(path)
            self.assertNotIn('TEST-SECRET', path.read_text() + json.dumps(result) + json.dumps(public))
            self.assertTrue(public['key_saved'])

    def test_model_directory_shapes_and_limits(self):
        for payload in [
            {'data': [{'id': 'b'}, {'id': 'a'}, {'id': 'b'}]},
            {'models': [{'id': 'b'}, {'slug': 'a'}, {'slug': 'b'}]},
            ['b', 'a', 'b'],
        ]:
            with self.subTest(payload=payload):
                self.assertEqual(parse_models_list_response(payload), ['a', 'b'])
        self.assertEqual(parse_models_list_response({'data': []}), [])
        self.assertEqual(parse_models_list_response(['ok', '', ' ', 'bad\nname', 'bad\x7fname',
                                                     'bad\x85name', 'x' * 257, None, 12]), ['ok'])
        self.assertEqual(len(parse_models_list_response([f'm{i:04}' for i in range(2100)])), 2000)
        for payload in [None, {}, {'data': {}}, {'message': 'SECRET'},
                        {'data': [], 'error': {'message': 'SECRET'}},
                        {'models': ['ok'], 'error_code': 5}, {'data': [], 'success': False}]:
            with self.subTest(payload=payload), self.assertRaises(ValueError) as caught:
                parse_models_list_response(payload)
            self.assertNotIn('SECRET', str(caught.exception))

    def test_discovery_reuses_parser_and_preserves_transport_boundary(self):
        with patch('x_monitor.settings.urllib.request.build_opener') as opener:
            response = opener.return_value.open.return_value.__enter__.return_value
            response.read.return_value = b'{"models":[{"slug":"model-a"}]}'
            self.assertEqual(discover_models('https://example.com/v1', 'SECRET'), ['model-a'])
            self.assertIsInstance(opener.call_args.args[0], NoRedirect)
            request = opener.return_value.open.call_args.args[0]
            self.assertEqual(request.full_url, 'https://example.com/v1/models')
            self.assertEqual(request.get_header('Authorization'), 'Bearer SECRET')
            response.read.assert_called_once_with(1024 * 1024 + 1)
            opener.return_value.open.side_effect = urllib.error.HTTPError(
                'https://example.com/SECRET', 401, 'SECRET_REASON', {}, None)
            with self.assertRaises(ValueError) as caught:
                discover_models('https://example.com/v1', 'SECRET')
            self.assertIn('401', str(caught.exception))
            self.assertNotIn('SECRET', str(caught.exception))

    def test_connection_checks_both_stages_without_persistence_or_delivery(self):
        for backend in ('api', 'pi', 'codex'):
            with self.subTest(backend=backend), tempfile.TemporaryDirectory() as folder:
                path = Path(folder) / 'translation.json'
                path.write_text('{"enabled":false}')
                before = path.read_bytes()
                config = {'backend': backend, 'model': 'm', 'source': backend + '-user'}
                data = {**config, 'base_url': 'https://example.com/v1', 'api_key': 'SECRET'}
                with patch('x_monitor.native_models.native_config', return_value=config), \
                     patch('x_monitor.settings.translate_text', return_value='SECRET_TRANSLATION') as translate, \
                     patch('x_monitor.settings.assess_post', return_value={'judgment': 'SECRET_ANALYSIS'}) as assess, \
                     patch('x_monitor.settings.read_secret', side_effect=AssertionError('no credential reads')), \
                     patch('x_monitor.settings.save_secret', side_effect=AssertionError('no writes')), \
                     patch('x_monitor.settings._atomic_bytes', side_effect=AssertionError('no writes')), \
                     patch('x_monitor.delivery.send_card', side_effect=AssertionError('no delivery')):
                    result = handle_action('test', data, path)
                    self.assertEqual(result['checks'], {'translation': 'done', 'analysis': 'done'})
                    self.assertNotIn('SECRET', json.dumps(result))
                    self.assertEqual(translate.call_args.args[1:], assess.call_args.args[1:])
                    self.assertEqual(assess.call_args.args[0]['translation']['text'], 'SECRET_TRANSLATION')
                    assess.side_effect = TranslationError('SECRET_PROVIDER_TEXT')
                    with self.assertRaises(ValueError) as caught:
                        handle_action('test', data, path)
                    self.assertIn('分析', str(caught.exception))
                    self.assertNotIn('SECRET', str(caught.exception))
                    assess.reset_mock()
                    translate.side_effect = TranslationError('SECRET_PROVIDER_TEXT')
                    with self.assertRaises(ValueError) as caught:
                        handle_action('test', data, path)
                    self.assertIn('翻译', str(caught.exception))
                    self.assertNotIn('SECRET', str(caught.exception))
                    assess.assert_not_called()
                self.assertEqual(path.read_bytes(), before)

    def test_connection_requires_valid_structured_assessment(self):
        data = {'base_url': 'https://example.com/v1', 'api_key': 'SECRET', 'model': 'm'}
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'translation.json'
            with patch('x_monitor.settings.translate_text', return_value='你好'), \
                 patch('x_monitor.analysis.model_text', return_value='SECRET_NOT_JSON') as model:
                with self.assertRaises(ValueError) as caught:
                    handle_action('test', data, path)
                self.assertIn('分析', str(caught.exception))
                self.assertNotIn('SECRET', str(caught.exception))
                model.return_value = json.dumps({'judgment': '测试', 'reason': '仅合成内容',
                                                 'confidence': 'low', 'probability_24h': 0,
                                                 'probability_48h': 0})
                self.assertEqual(handle_action('test', data, path)['checks']['analysis'], 'done')
            self.assertFalse(path.exists())

    def test_transient_analysis_test_retries_only_analysis_once(self):
        from x_monitor.model_errors import provider_error
        config = {'backend': 'codex', 'model': 'm'}
        with patch('x_monitor.settings.translate_text', return_value='cached test translation') as translate, \
             patch('x_monitor.settings.assess_post', side_effect=[provider_error(code='service_error'), {'judgment': 'ok'}]) as assess, \
             patch('x_monitor.settings.time.sleep') as sleep:
            from x_monitor.settings import check_model
            result = check_model(config, '')
        translate.assert_called_once()
        self.assertEqual(assess.call_count, 2)
        self.assertEqual(result['analysis_attempts'], 2)
        sleep.assert_called_once_with(1)

    def test_analysis_test_does_not_retry_hard_failures_or_loop(self):
        from x_monitor.model_errors import provider_error
        from x_monitor.settings import check_model
        for code, expected in (('service_error', 2), ('authentication_error', 1),
                               ('rate_limit', 1), ('invalid_request', 1), ('content_filter', 1)):
            with self.subTest(code=code), \
                 patch('x_monitor.settings.translate_text', return_value='译文') as translate, \
                 patch('x_monitor.settings.assess_post', side_effect=provider_error(code=code)) as assess, \
                 patch('x_monitor.settings.time.sleep'):
                with self.assertRaises(ValueError) as caught:
                    check_model({'model': 'm'}, '')
                self.assertIn(code, str(caught.exception))
                self.assertEqual(assess.call_count, expected)
                translate.assert_called_once()

    def test_explicit_api_and_native_saves_refresh_revision(self):
        for backend in ('api', 'pi', 'codex'):
            with self.subTest(backend=backend), tempfile.TemporaryDirectory() as folder:
                path = Path(folder) / 'translation.json'
                data = {'backend': backend, 'base_url': 'https://example.com/v1', 'api_key': 'SECRET',
                        'model': 'm', 'enabled': True}
                with patch('x_monitor.native_models.native_config', side_effect=lambda _: {'backend': backend, 'model': 'm'}), \
                     patch('x_monitor.settings.save_secret'), \
                     patch('x_monitor.settings.utc_now', side_effect=['first', 'second']):
                    handle_action('save', data, path)
                    self.assertEqual(json.loads(path.read_text())['revision'], 'first')
                    handle_action('save', data, path)
                    self.assertEqual(json.loads(path.read_text())['revision'], 'second')

    def test_server_rejects_cross_origin_and_missing_token(self):
        server = SettingsServer(('127.0.0.1', 0))
        worker = threading.Thread(target=server.serve_forever, daemon=True)
        worker.start()
        try:
            with urllib.request.urlopen(server.origin + '/') as response:
                self.assertEqual(response.status, 200)
                self.assertIn('读取模型列表', response.read().decode())
            request = urllib.request.Request(server.origin + '/api/config', data=b'{}', headers={'Content-Type': 'application/json'}, method='POST')
            with self.assertRaises(urllib.error.HTTPError) as error:
                urllib.request.urlopen(request)
            self.assertEqual(error.exception.code, 403)
            request.add_header('Origin', server.origin)
            request.add_header('X-Settings-Token', server.token)
            with patch('settings_server.public_config', return_value={'enabled': False}):
                with urllib.request.urlopen(request) as response:
                    self.assertEqual(json.load(response), {'enabled': False})
        finally:
            server.shutdown()
            server.server_close()
            worker.join()


if __name__ == '__main__':
    unittest.main()
