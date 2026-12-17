"""Analysis-format failures must not masquerade as network/stream failures."""
import json
import unittest
from unittest.mock import patch

from x_monitor.analysis import assess_post
from x_monitor.settings import check_model
from x_monitor.translation import TranslationError

CONFIG = {'backend': 'codex', 'source': 'codex-user', 'provider': 'openai-codex', 'model': 'test'}
TWEET = {'text': 'Synthetic sample', 'translation': {'text': '合成样例'}, 'published_at': '2026-12-14T00:00:00Z'}
VALID = {'judgment': '无明确信号', 'reason': '仅合成样例', 'confidence': 'low', 'probability_24h': 0, 'probability_48h': 5}


class AnalysisResponseTests(unittest.TestCase):
    def test_format_failures_keep_their_safe_specific_code(self):
        cases = [
            ('PRIVATE_NOT_JSON', 'analysis_invalid_json'),
            ('[]', 'analysis_invalid_fields'),
            (json.dumps({**VALID, 'judgment': ''}), 'analysis_invalid_fields'),
            (json.dumps({**VALID, 'probability_24h': '10%'}), 'analysis_invalid_probabilities'),
            (json.dumps({**VALID, 'probability_24h': True}), 'analysis_invalid_probabilities'),
            (json.dumps({**VALID, 'confidence': 'PRIVATE_UNKNOWN'}), 'analysis_invalid_confidence'),
            (json.dumps({**VALID, 'probability_24h': 30, 'probability_48h': 10}), 'analysis_inconsistent_probabilities'),
        ]
        for raw, expected in cases:
            with self.subTest(expected=expected), patch('x_monitor.analysis.model_text', return_value=raw):
                with self.assertRaises(TranslationError) as caught:
                    assess_post(TWEET, CONFIG, '')
                self.assertEqual(caught.exception.code, expected)
                self.assertTrue(caught.exception.retryable)  # The existing three-attempt budget still applies.
                self.assertNotIn('PRIVATE', str(caught.exception))
                with patch('x_monitor.settings.translate_text', return_value='译文'):
                    with self.assertRaises(ValueError) as shown:
                        check_model(CONFIG, '')
                self.assertIn(expected, str(shown.exception))
                self.assertNotIn('invalid_response', str(shown.exception))
                self.assertNotIn('PRIVATE', str(shown.exception))

    def test_complete_fenced_json_is_accepted_without_relaxing_field_validation(self):
        raw = '\ufeff  ```json\n' + json.dumps(VALID) + '\n```  '
        with patch('x_monitor.analysis.model_text', return_value=raw):
            result = assess_post(TWEET, CONFIG, '')
        self.assertEqual(result['probability_48h'], 5)

    def test_duplicate_keys_and_nonfinite_numbers_are_not_silently_accepted(self):
        for raw in (json.dumps(VALID)[:-1] + ',"probability_24h":0}',
                    json.dumps({**VALID, 'probability_24h': float('nan')})):
            with self.subTest(raw=raw), patch('x_monitor.analysis.model_text', return_value=raw):
                with self.assertRaises(TranslationError) as caught:
                    assess_post(TWEET, CONFIG, '')
                self.assertEqual(caught.exception.code, 'analysis_invalid_json')


if __name__ == '__main__':
    unittest.main()
