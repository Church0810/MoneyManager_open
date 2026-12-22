import contextlib
import io
import json
import logging
import os
from pathlib import Path
import runpy
import threading
import time
import traceback
from types import SimpleNamespace
from unittest.mock import patch

import httpx
from django.test import SimpleTestCase, override_settings
from openai import OpenAI

from ai_assistant.services.llm_client import (
    LLMClient, LLMUnavailable, chat_json, chat_text,
)
from smart_suggestions.services.api_integrator import APIIntegrator


def response(content):
    return SimpleNamespace(choices=[SimpleNamespace(
        message=SimpleNamespace(content=content))])


SCHEMA = {'type': 'object', 'required': ['category'],
          'properties': {'category': {'enum': ['food', 'transport']}},
          'additionalProperties': False}
VALID = '{"category": "food"}'
SDK = 'ai_assistant.services.llm_client.OpenAI'
CLOCK = 'ai_assistant.services.llm_client.time.monotonic'


@override_settings(LLM_API_KEY='test-credential',
                   LLM_BASE_URL='https://example.invalid/v1',
                   LLM_MODEL='test-model', LLM_TIMEOUT_SECONDS=15)
class T02LLMClientTests(SimpleTestCase):
    # SimpleTestCase forbids DB queries: every success/failure below must be
    # read-only. Only SDK responses are mocked, not the service under test.
    def test_valid_json_forces_format_and_standard_schema(self):
        with patch(SDK) as sdk:
            sdk.return_value.chat.completions.create.return_value = response(VALID)
            self.assertEqual(chat_json('JSON 分类', SCHEMA), {'category': 'food'})
            sdk.assert_called_once_with(api_key='test-credential',
                base_url='https://example.invalid/v1', max_retries=0, timeout=15)
            kwargs = sdk.return_value.chat.completions.create.call_args.kwargs
            self.assertEqual(kwargs['response_format'], {'type': 'json_object'})
            self.assertEqual(kwargs['timeout'], 15)
            self.assertEqual(kwargs['model'], 'test-model')
            self.assertIn(json.dumps(SCHEMA, ensure_ascii=False),
                          kwargs['messages'][-1]['content'])

    def test_text_call_preserves_text_without_json_format(self):
        with patch(SDK) as sdk:
            sdk.return_value.chat.completions.create.return_value = response('解释文字')
            self.assertEqual(chat_text('解释'), '解释文字')
            self.assertNotIn('response_format',
                sdk.return_value.chat.completions.create.call_args.kwargs)

    def test_ec09_invalid_json_retries_once_then_safe_failure(self):
        with patch(SDK) as sdk, patch(
                'django.db.backends.utils.CursorWrapper.execute') as execute:
            sdk.return_value.chat.completions.create.return_value = response('not JSON')
            with self.assertRaisesRegex(LLMUnavailable, '稍后重试'):
                chat_json('JSON 分类', SCHEMA)
            self.assertEqual(sdk.return_value.chat.completions.create.call_count, 2)
            execute.assert_not_called()  # Includes the SDK worker thread.

    def test_settings_read_environment_without_default_key(self):
        settings_path = Path(__file__).resolve().parents[2] / 'MoneyManager' / 'settings.py'
        with patch.dict(os.environ, {}, clear=True):
            configured = runpy.run_path(str(settings_path))
        self.assertIsNone(configured['LLM_API_KEY'])
        self.assertEqual(configured['LLM_TIMEOUT_SECONDS'], 15)
        with patch.dict(os.environ, {'LLM_API_KEY': 'test-credential',
                'LLM_BASE_URL': 'https://example.invalid/v1',
                'LLM_MODEL': 'env-model', 'LLM_TIMEOUT_SECONDS': '12'}, clear=True):
            configured = runpy.run_path(str(settings_path))
        self.assertEqual(configured['LLM_API_KEY'], 'test-credential')
        self.assertEqual(configured['LLM_BASE_URL'], 'https://example.invalid/v1')
        self.assertEqual(configured['LLM_MODEL'], 'env-model')
        self.assertEqual(configured['LLM_TIMEOUT_SECONDS'], 12)

    def test_json_schema_rejects_missing_wrong_enum_and_extra_fields(self):
        for content in ['{}', '{"category": 1}', '{"category": "unknown"}',
                        '{"category": "food", "extra": true}', '[]',
                        '{"category": NaN}']:
            with self.subTest(content=content), patch(SDK) as sdk:
                sdk.return_value.chat.completions.create.side_effect = [
                    response(content), response(VALID)]
                self.assertEqual(chat_json('JSON 分类', SCHEMA), {'category': 'food'})
                self.assertEqual(sdk.return_value.chat.completions.create.call_count, 2)

    def test_standard_schema_nested_constraints(self):
        schema = {'type': 'object', 'required': ['items'], 'properties': {
            'items': {'type': 'array', 'minItems': 1, 'items': {
                'type': 'object', 'required': ['confidence'], 'properties': {
                    'confidence': {'type': 'number', 'minimum': 0, 'maximum': 1}}}}}}
        with patch(SDK) as sdk:
            sdk.return_value.chat.completions.create.side_effect = [
                response('{"items": [{"confidence": 2}]}'),
                response('{"items": [{"confidence": 0.7}]}')]
            self.assertEqual(chat_json('JSON 抽取', schema),
                             {'items': [{'confidence': 0.7}]})

    def test_d5_fast_invalid_json_retries_with_remaining_budget(self):
        for second, fails in [(VALID, False), ('invalid again', True)]:
            with self.subTest(fails=fails), patch(SDK) as sdk:
                elapsed = [100.0]
                def create(**kwargs):
                    elapsed[0] += 1
                    return response('invalid' if sdk.return_value.chat.completions.create.call_count == 1 else second)
                sdk.return_value.chat.completions.create.side_effect = create
                with patch(CLOCK, side_effect=lambda: elapsed[0]):
                    if fails:
                        with self.assertRaises(LLMUnavailable):
                            chat_json('JSON 分类', SCHEMA)
                    else:
                        self.assertEqual(chat_json('JSON 分类', SCHEMA), {'category': 'food'})
                calls = sdk.return_value.chat.completions.create.call_args_list
                self.assertEqual(len(calls), 2)
                self.assertEqual(calls[0].kwargs['timeout'], 15)
                self.assertEqual(calls[1].kwargs['timeout'], 14)
                self.assertLessEqual(elapsed[0] - 100, 15)

    def test_d5_three_seconds_retry_threshold_inclusive(self):
        for remaining, expected_calls in [(3.0, 2), (2.999, 1), (0.0, 1)]:
            with self.subTest(remaining=remaining), patch(SDK) as sdk:
                elapsed = [0.0]
                def create(**kwargs):
                    elapsed[0] = 15 - remaining
                    return response('invalid')
                sdk.return_value.chat.completions.create.side_effect = create
                with patch(CLOCK, side_effect=lambda: elapsed[0]):
                    with self.assertRaises(LLMUnavailable):
                        chat_json('JSON 分类', SCHEMA)
                self.assertEqual(sdk.return_value.chat.completions.create.call_count,
                                 expected_calls)
                if expected_calls == 2:
                    self.assertEqual(sdk.return_value.chat.completions.create.call_args.kwargs['timeout'], 3)

    def test_d5_slow_response_real_wall_clock_deadline_no_retry(self):
        release = threading.Event()
        closed = threading.Event()
        with patch(SDK) as sdk:
            def slow(**kwargs):
                release.wait(20)  # Deliberately ignores the SDK timeout.
                return response('invalid')
            sdk.return_value.chat.completions.create.side_effect = slow
            sdk.return_value.close.side_effect = closed.set
            started = time.monotonic()
            try:
                with self.assertRaises(LLMUnavailable):
                    chat_json('JSON 分类', SCHEMA)
                elapsed = time.monotonic() - started
                self.assertGreaterEqual(elapsed, 14.9)
                # Account for OS thread scheduling when observing the 15s timer.
                self.assertLess(elapsed, 15.1)
            finally:
                release.set()
                self.assertTrue(closed.wait(1))
            self.assertEqual(sdk.return_value.chat.completions.create.call_count, 1)
            print('T-02 wall clock: {:.4f}s (15s deadline, 0.1s scheduling tolerance)'.format(elapsed))

    def test_late_valid_response_is_not_accepted(self):
        elapsed = [0.0]
        with patch(SDK) as sdk:
            def late(**kwargs):
                elapsed[0] = 15.01
                return response(VALID)
            sdk.return_value.chat.completions.create.side_effect = late
            with patch(CLOCK, side_effect=lambda: elapsed[0]):
                with self.assertRaises(LLMUnavailable):
                    chat_json('JSON 分类', SCHEMA)
            self.assertEqual(sdk.return_value.chat.completions.create.call_count, 1)

    def test_transport_failure_and_timeout_never_retry(self):
        for error in [RuntimeError('provider body'), TimeoutError('provider timeout')]:
            with self.subTest(error=type(error)), patch(SDK) as sdk:
                sdk.return_value.chat.completions.create.side_effect = error
                with self.assertRaises(LLMUnavailable):
                    chat_json('JSON 分类', SCHEMA)
                self.assertEqual(sdk.return_value.chat.completions.create.call_count, 1)

    def test_empty_response_uses_json_retry_and_text_fails_once(self):
        for value in ['', None]:
            with self.subTest(value=value), patch(SDK) as sdk:
                sdk.return_value.chat.completions.create.return_value = response(value)
                with self.assertRaises(LLMUnavailable):
                    chat_json('JSON 分类', SCHEMA)
                self.assertEqual(sdk.return_value.chat.completions.create.call_count, 2)
                sdk.return_value.chat.completions.create.reset_mock()
                with self.assertRaises(LLMUnavailable):
                    chat_text('解释')
                self.assertEqual(sdk.return_value.chat.completions.create.call_count, 1)

    def test_no_choices_is_invalid_json_response(self):
        with patch(SDK) as sdk:
            sdk.return_value.chat.completions.create.return_value = SimpleNamespace(choices=[])
            with self.assertRaises(LLMUnavailable):
                chat_json('JSON 分类', SCHEMA)
            self.assertEqual(sdk.return_value.chat.completions.create.call_count, 2)

    def test_missing_key_does_not_create_sdk(self):
        with override_settings(LLM_API_KEY=None), patch(SDK) as sdk:
            with self.assertRaises(LLMUnavailable):
                chat_text('解释')
            sdk.assert_not_called()

    def test_invalid_configuration_and_sdk_construction_are_safe(self):
        for timeout in [0, -1, float('inf'), float('nan'), 'invalid']:
            with self.subTest(timeout=timeout), override_settings(
                    LLM_TIMEOUT_SECONDS=timeout), patch(SDK) as sdk:
                with self.assertRaises(LLMUnavailable):
                    chat_text('解释')
                sdk.assert_not_called()
        with patch(SDK, side_effect=RuntimeError('test-credential')):
            with self.assertRaisesRegex(LLMUnavailable, '稍后重试'):
                chat_text('解释')

    def test_nfr07_exception_logs_stdout_and_representations_hide_key(self):
        key = 'test-credential'
        output = io.StringIO()
        with patch(SDK) as sdk, contextlib.redirect_stdout(output), \
                contextlib.redirect_stderr(output), self.assertLogs(
                    'smart_suggestions.services.api_integrator', level='WARNING') as logs:
            sdk.return_value.chat.completions.create.side_effect = RuntimeError(key)
            client = LLMClient()
            try:
                client.chat_json(key, SCHEMA)
            except LLMUnavailable as error:
                rendered = ''.join(traceback.format_exception(type(error), error, error.__traceback__))
                self.assertIsNone(error.__context__)
                self.assertNotIn(key, repr(error))
            else:
                self.fail('Expected safe failure')
            integrator = APIIntegrator()
            initial = [{'content': key, 'data': {'private': key}}]
            self.assertEqual(integrator.enhance_suggestions(initial, key), initial)
            self.assertEqual(integrator.recognize_entities(key),
                             {'entities': [], 'entity_groups': []})
            for representation in [repr(client), repr(integrator), repr(vars(client)),
                                   repr(vars(integrator))]:
                self.assertNotIn(key, representation)
        self.assertNotIn(key, rendered + output.getvalue() + '\n'.join(logs.output))

    def test_nfr07_real_sdk_debug_logging_and_http_error_do_not_leak(self):
        for status in [200, 401]:
            with self.subTest(status=status):
                requests = []
                def transport(request):
                    requests.append(request)
                    if status == 200:
                        return httpx.Response(200, json={'choices': [{
                            'index': 0, 'message': {'role': 'assistant',
                            'content': VALID}, 'finish_reason': 'stop'}]})
                    return httpx.Response(401, json={'error': {
                        'message': 'test-credential private-provider-response'}})
                def make_client(**kwargs):
                    return OpenAI(**kwargs, http_client=httpx.Client(
                        transport=httpx.MockTransport(transport)))
                with self.assertLogs(level='DEBUG') as logs, patch(
                        SDK, side_effect=make_client):
                    # Supply a sentinel so assertLogs also works when provider
                    # logs are correctly suppressed in the worker thread.
                    logging.getLogger(__name__).debug('privacy test started')
                    if status == 200:
                        self.assertEqual(chat_json('JSON private-prompt', SCHEMA),
                                         {'category': 'food'})
                    else:
                        with self.assertRaises(LLMUnavailable):
                            chat_json('JSON private-prompt', SCHEMA)
                self.assertEqual(len(requests), 1)
                self.assertEqual(requests[0].headers['authorization'],
                                 'Bearer test-credential')
                for private in ['test-credential', 'private-provider-response',
                                'private-prompt']:
                    self.assertNotIn(private, '\n'.join(logs.output))

    def test_legacy_singleton_defaults_empty_and_filter_behavior(self):
        with patch(SDK) as sdk:
            sdk.return_value.chat.completions.create.return_value = response(
                '{"suggestions": {"content": "建议"}}')
            initial = [{'content': '基础', 'data': {'source': 'local'}}]
            integrator = APIIntegrator()
            result = integrator.enhance_suggestions(initial, '生成建议',
                {'filter_conditions': {'time_range': '本月', 'income_types': ['工资'],
                    'expense_categories': ['餐饮'], 'budget_types': ['food'],
                    'budget_periods': ['month'], 'savings_periods': ['year']}})
            self.assertEqual(result, [{'type': 'other', 'title': '智能财务建议',
                'content': '建议', 'enhanced': True, 'source': 'tongyi',
                'data': initial[0]['data']}])
            messages = sdk.return_value.chat.completions.create.call_args.kwargs['messages']
            self.assertIn('时间范围：本月', messages[1]['content'])
            self.assertEqual(sdk.return_value.chat.completions.create.call_args.kwargs['max_tokens'], 800)
            before = sdk.return_value.chat.completions.create.call_count
            self.assertFalse(integrator.enhance_suggestions([], '诊断')[0]['enhanced'])
            self.assertEqual(sdk.return_value.chat.completions.create.call_count, before)
            sdk.return_value.chat.completions.create.return_value = response('{"suggestions": []}')
            self.assertEqual(integrator.enhance_suggestions(initial, '生成建议'), [])

    def test_legacy_entity_failure_uses_local_keyword_fallback(self):
        with patch(SDK) as sdk, self.assertLogs(
                'smart_suggestions.services.api_integrator', level='WARNING'):
            sdk.return_value.chat.completions.create.side_effect = TimeoutError()
            result = APIIntegrator().recognize_entities('餐饮支出')
            self.assertIn({'type': 'CATEGORY', 'word': '餐饮', 'offset': 0, 'length': 2},
                          result['entities'])
