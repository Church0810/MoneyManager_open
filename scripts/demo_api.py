"""Run the synthetic API walkthrough in Django's isolated test database."""
import os
import subprocess
import sys
from pathlib import Path

if __name__ == '__main__':
    root = Path(__file__).resolve().parent.parent
    env = os.environ.copy(); env['PYTHONIOENCODING'] = 'utf-8'; env['LLM_API_KEY'] = ''
    print("开始演示合成账单流程，使用独立测试库。", flush=True)
    result = subprocess.call([sys.executable, str(root/'manage.py'), 'test',
        'ai_assistant.tests.test_t16_integration.T16IntegrationTests.test_api_walkthrough_extract_neutral_ask_warning_import_dedup',
        '-v','2','--noinput'], cwd=str(root), env=env)
    print('演示通过。' if result == 0 else '演示失败，请查看上方测试输出。')
    raise SystemExit(result)
