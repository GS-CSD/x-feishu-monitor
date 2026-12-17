import unittest

from x_monitor.model_errors import TranslationError, provider_error


class ModelErrorTests(unittest.TestCase):
    def test_compatible_runtime_error_and_defaults(self):
        error = TranslationError('本地说明')
        self.assertIsInstance(error, RuntimeError)
        self.assertEqual(str(error), '本地说明')
        self.assertEqual((error.code, error.retryable), ('model_error', False))

    def test_provider_allowlist(self):
        for inputs, expected, retryable in [
            ({'code': 'rate_limit_exceeded'}, 'rate_limit', True),
            ({'code': 'server_error'}, 'server_error', True),
            ({'code': 'invalid_api_key'}, 'authentication_error', False),
            ({'status': 403}, 'permission_denied', False),
            ({'code': 'model_not_found'}, 'model_unavailable', False),
            ({'code': 'unsupported_model'}, 'model_unavailable', False),
            ({'code': 'invalid_request_error'}, 'invalid_request', False),
            ({'incomplete_reason': 'max_output_tokens'}, 'output_limit', False),
            ({'incomplete_reason': 'content_filter'}, 'content_filter', False),
            ({'status': 502}, 'server_error', True),
            ({'status': 429, 'code': 'model_error'}, 'rate_limit', True),
            ({'code': 'unknown_code', 'error_type': 'invalid_request_error'}, 'invalid_request', False),
            ({'status': 401, 'code': 'server_error'}, 'authentication_error', False),
            ({'code': 'SECRET_ACCOUNT_TOKEN'}, 'invalid_response', False),
            ({'code': ['SECRET'], 'incomplete_reason': {'SECRET': True}}, 'invalid_response', False),
        ]:
            with self.subTest(inputs=inputs):
                error = provider_error(**inputs)
                self.assertEqual((error.code, error.retryable), (expected, retryable))
                self.assertNotIn('SECRET', str(error))
                self.assertIn(expected, str(error))


if __name__ == '__main__':
    unittest.main()
