import contextlib
import io
from types import SimpleNamespace
from unittest.mock import patch

from django.test import SimpleTestCase, override_settings

from smart_suggestions.services.api_integrator import APIIntegrator


class T00ConfigurationTests(SimpleTestCase):
    def test_missing_key_has_explicit_message_and_no_client(self):
        with override_settings(LLM_API_KEY=None), patch(
            'ai_assistant.services.llm_client.OpenAI'
        ) as sdk:
            integrator = APIIntegrator()
            result = integrator.enhance_suggestions([], '生成建议')
            self.assertIn('AI 服务未配置', result[0]['content'])
            self.assertFalse(result[0]['enhanced'])
            sdk.assert_not_called()
            with contextlib.redirect_stdout(io.StringIO()), self.assertLogs(
                'smart_suggestions.services.api_integrator', level='WARNING'
            ):
                entities = integrator.recognize_entities('餐饮支出')
            self.assertIn('entities', entities)

    def test_environment_configuration_and_existing_suggestions(self):
        env = {'LLM_API_KEY': 'test-credential',
               'LLM_BASE_URL': 'https://example.invalid/v1',
               'LLM_MODEL': 'test-model'}
        with override_settings(**env), patch(
            'ai_assistant.services.llm_client.OpenAI'
        ) as sdk, contextlib.redirect_stdout(io.StringIO()):
            sdk.return_value.chat.completions.create.return_value = SimpleNamespace(
                choices=[SimpleNamespace(message=SimpleNamespace(
                    content='{"suggestions": [{"type": "other", "title": "建议", "content": "回归内容"}]}'
                ))]
            )
            integrator = APIIntegrator()
            initial = [{'content': '基础建议', 'data': {'source': 'regression'}}]
            result = integrator.enhance_suggestions(initial, '生成建议')
            sdk.assert_called_once_with(api_key=env['LLM_API_KEY'], base_url=env['LLM_BASE_URL'], max_retries=0, timeout=15.0)
            self.assertEqual(result[0]['content'], '回归内容')
            self.assertTrue(result[0]['enhanced'])
            self.assertEqual(result[0]['data'], initial[0]['data'])
            self.assertEqual(sdk.return_value.chat.completions.create.call_args.kwargs['model'], 'test-model')
            sdk.return_value.chat.completions.create.return_value.choices[0].message.content = '{"entities": [], "entity_groups": []}'
            self.assertEqual(integrator.recognize_entities('测试'), {'entities': [], 'entity_groups': []})

    def test_existing_api_failure_falls_back_to_initial_suggestions(self):
        with override_settings(LLM_API_KEY='test-credential'), patch(
            'ai_assistant.services.llm_client.OpenAI'
        ) as sdk, contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            sdk.return_value.chat.completions.create.side_effect = RuntimeError('unavailable')
            initial = [{'content': '基础建议', 'data': {}}]
            self.assertEqual(APIIntegrator().enhance_suggestions(initial, '生成建议'), initial)
