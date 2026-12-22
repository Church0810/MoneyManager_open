import json
import logging
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4

import httpx
from django.test import SimpleTestCase, override_settings
from openai import APIStatusError

from ai_assistant.services.llm_client import LLMClient, LLMUnavailable
from ai_assistant.services.receipt_cost import ReceiptCost
from ai_assistant.tests.test_t24b_vision import CASE, SDK
from scripts.t24_receipt_measure import receipt_row, report, score_receipt
from scripts.t24c_receipt_diagnose import claim_attempt


MARKER = 'dummy-sensitive-t24c-only'
SCHEMA = {'type': 'object', 'required': ['merchant'], 'properties': {'merchant': {'type': 'string'}}}


@override_settings(LLM_API_KEY=MARKER, LLM_VISION_MODEL='qwen3-vl-plus',
                   LLM_BASE_URL='https://dashscope.aliyuncs.com/compatible-mode/v1')
class VisionDiagnosticTests(SimpleTestCase):
    def diagnose(self):
        return LLMClient().diagnose_vision(MARKER, 'data:image/jpeg;base64,AAAA', SCHEMA,
                                            image_size=(200, 180), accounting=ReceiptCost())

    def test_exact_status_and_allowlisted_provider_code_survive_sdk_failure(self):
        for status, code in ((400, 'InvalidParameter'), (403, 'AccessDenied'),
                             (404, 'ModelNotFound'), (404, 'model_not_found')):
            with self.subTest(status=status), patch(SDK) as sdk, patch(
                    'ai_assistant.services.llm_client.DefaultHttpxClient') as http:
                request = httpx.Request('POST', 'https://example.invalid')
                error = APIStatusError(MARKER, response=httpx.Response(status, request=request),
                                       body={'code': code, 'message': MARKER})
                completions = sdk.return_value.chat.completions
                completions.with_raw_response.create.side_effect = error
                with self.assertRaises(LLMUnavailable) as caught:
                    self.diagnose()
                self.assertEqual((caught.exception.http_status, caught.exception.provider_code), (status, code))
                self.assertIsNone(caught.exception.__context__)
                self.assertNotIn(MARKER, str(caught.exception))
                self.assertEqual(sdk.call_args.kwargs['max_retries'], 0)
                http.assert_called_once_with(follow_redirects=False)
                completions.with_raw_response.create.assert_called_once()
                completions.create.assert_not_called()

    def test_untrusted_provider_code_never_enters_logs_or_reports(self):
        for code in (MARKER, {'arbitrary': MARKER}, 'AccessDenied\n' + MARKER, None):
            with self.subTest(code_type=type(code)), TemporaryDirectory() as temporary, patch(SDK) as sdk, patch(
                    'ai_assistant.services.llm_client.DefaultHttpxClient'):
                child_logger_name = 'openai.t24c_sensitive_child_' + uuid4().hex

                def fail(**kwargs):
                    logging.getLogger(child_logger_name).error('Provider output: %s', MARKER)
                    request = httpx.Request('POST', 'https://example.invalid', content=MARKER)
                    raise APIStatusError(MARKER, response=httpx.Response(403, request=request),
                                         body={'code': code, 'message': MARKER})

                sdk.return_value.chat.completions.with_raw_response.create.side_effect = fail
                row = receipt_row(CASE)
                with self.assertLogs('openai', level='ERROR') as logs, patch(
                        'scripts.t24_receipt_measure.prepare_receipt_card', side_effect=lambda *args: self.diagnose()):
                    self.assertTrue(score_receipt(row, None, None))
                self.assertEqual((row['http_status'], row['provider_code']), (403, 'unknown'))
                stem = Path(temporary) / 'test'
                report(dict(code_commit='test', model='qwen3-vl-plus', passed=0, accuracy_pct=0, gate_met=False,
                            before={'counts': []}, backup={'bytes': 1, 'sha256': 'test'}, manifest_sha256='test',
                            rows=[row], cost=ReceiptCost().snapshot()), stem)
                self.assertNotIn(MARKER, '\n'.join(logs.output))
                for ext in ('.json', '.md'):
                    self.assertNotIn(MARKER, stem.with_suffix(ext).read_text(encoding='utf-8'))
                saved = json.loads(stem.with_suffix('.json').read_text(encoding='utf-8'))['rows'][0]
                self.assertEqual((saved['http_status'], saved['provider_code']), (403, 'unknown'))

    def test_invalid_model_json_does_not_retry_and_retains_http_status(self):
        with patch(SDK) as sdk, patch('ai_assistant.services.llm_client.DefaultHttpxClient'):
            create = sdk.return_value.chat.completions.with_raw_response.create
            create.return_value.status_code = 200
            create.return_value.parse.return_value = SimpleNamespace(choices=[])
            with self.assertRaises(LLMUnavailable) as caught:
                self.diagnose()
            self.assertEqual((caught.exception.error_class, caught.exception.http_status,
                              caught.exception.provider_code), ('schema', 200, None))
            create.assert_called_once()

    def test_success_returns_status_only(self):
        with patch(SDK) as sdk, patch('ai_assistant.services.llm_client.DefaultHttpxClient'):
            create = sdk.return_value.chat.completions.with_raw_response.create
            create.return_value.status_code = 200
            create.return_value.parse.return_value = SimpleNamespace(choices=[SimpleNamespace(
                message=SimpleNamespace(content=json.dumps({'merchant': MARKER})))])
            self.assertEqual(self.diagnose(), 200)
            create.assert_called_once()

    def test_marker_prevents_a_second_attempt(self):
        with TemporaryDirectory() as temporary:
            marker = Path(temporary) / 'started'
            claim_attempt(marker, 'first')
            with self.assertRaises(FileExistsError):
                claim_attempt(marker, 'second')
            self.assertEqual(marker.read_text(encoding='utf-8'), 'first\n')
