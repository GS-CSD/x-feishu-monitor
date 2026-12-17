import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from x_monitor.local_models import discover_local_models, safe_endpoint


class LocalModelTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.home = Path(self.tmp.name)

    def put(self, path, data):
        p = self.home / path
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps(data))

    def test_pi_custom_models_import_only_metadata_never_commands_or_keys(self):
        self.put('.pi/agent/models.json', {'providers': {'custom': {
            'baseUrl': 'https://api.example.com/v1', 'api': 'openai-completions',
            'apiKey': '!echo PRIVATE_SECRET', 'headers': {'X-Secret': 'DO_NOT_EXPORT'},
            'models': [{'id': 'm1', 'name': 'One'}, {'id': 'm2', 'api': 'anthropic-messages'}]}}})
        with patch('subprocess.run', side_effect=AssertionError('must not execute any command')):
            result = discover_local_models(self.home)
        self.assertEqual(len(result['models']), 2)
        self.assertTrue(result['models'][0]['importable'])
        self.assertFalse(result['models'][1]['importable'])
        self.assertNotIn('PRIVATE_SECRET', json.dumps(result))
        self.assertNotIn('DO_NOT_EXPORT', json.dumps(result))

    def test_codex_cindy_home_is_not_read_or_listed(self):
        cache = {'fetched_at': '2026-12-01T00:00:00Z', 'models': [{'slug': 'gpt-test', 'display_name': 'GPT Test'}]}
        self.put('.codex/models_cache.json', cache)
        self.put('Library/Application Support/CindyGlobal/codex-home/models_cache.json', cache)
        original = Path.read_text
        def guarded(path, *args, **kwargs):
            self.assertNotIn('codex-home', path.parts)
            return original(path, *args, **kwargs)
        with patch.object(Path, 'read_text', guarded):
            result = discover_local_models(self.home)
        self.assertEqual(len(result['models']), 1)
        self.assertEqual(result['models'][0]['source'], 'codex-user')
        self.assertTrue(result['models'][0]['native_usable'])
        self.assertNotIn('codex-cindy', json.dumps(result))

    def test_auth_files_are_never_opened_and_broken_metadata_is_not_silently_claimed_success(self):
        self.put('.pi/agent/auth.json', {'access_token': 'PRIVATE_AUTH'})
        p = self.home / '.pi/agent/models.json'
        p.write_text('{broken')
        original = Path.read_text
        def guarded(path, *args, **kwargs):
            self.assertNotEqual(path.name, 'auth.json')
            return original(path, *args, **kwargs)
        with patch.object(Path, 'read_text', guarded):
            result = discover_local_models(self.home)
        self.assertEqual(result['models'], [])
        self.assertTrue(result['warnings'])
        self.assertNotIn('PRIVATE_AUTH', json.dumps(result))

    def test_reject_secret_bearing_urls_and_non_literal_endpoints(self):
        for url in ['https://user:secret@example.com/v1', 'https://example.com/v1?key=secret',
                    'https://example.com/#secret', '!command', '${ENDPOINT}']:
            self.assertEqual(safe_endpoint(url), '')

    def test_pi_store_cache_is_labeled_and_no_credentials_readiness_is_inferred(self):
        self.put('.pi/agent/models-store.json', {'openai-codex': {'models': [
            {'id': 'gpt-test', 'api': 'openai-codex-responses', 'baseUrl': 'https://chatgpt.com/backend-api'}]}})
        result = discover_local_models(self.home)
        row = result['models'][0]
        self.assertEqual(row['wire_protocol'], 'codex-subscription')
        self.assertTrue(row['cached'])
        self.assertFalse(row['importable'])


if __name__ == '__main__':
    unittest.main()
