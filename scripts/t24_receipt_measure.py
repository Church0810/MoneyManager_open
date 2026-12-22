"""T-24 committed-code-only synthetic vision evaluation in a restored isolation DB.

No writes to managedb. Dump and raw logs stay in .venv; reports contain only
synthetic receipt fields, counters, hashes and model usage. Never overwrites.
"""
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
from collections import Counter
from datetime import datetime, timezone
from decimal import Decimal
from uuid import uuid4

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
os.environ.setdefault('DJANGO_SETTINGS_MODULE', 'MoneyManager.settings')
import django
django.setup()
from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.management import call_command
from django.db import connection
from ai_assistant.models import FeedbackSample, KnowledgeDoc, QaEvalSample
from ai_assistant.services.llm_client import action_accounting, LLMUnavailable
from ai_assistant.services.receipt import prepare_receipt_card
from ai_assistant.services.receipt_cost import ReceiptCost
from bills.models import BillRecord
from bills.services.default_categories import initialize_default_categories

MYSQL = Path(os.environ.get('MYSQL_BIN_DIR', '.'))
EXPECTED = json.loads(os.environ.get('RECEIPT_EXPECTED_DB', 'null'))


def git(*args):
    return subprocess.check_output(['git', *args], cwd=ROOT, text=True).strip()


def snapshot():
    counts = [model.objects.count() for model in
              (get_user_model(), BillRecord, KnowledgeDoc, QaEvalSample, FeedbackSample)]
    with connection.cursor() as cursor:
        cursor.execute('SELECT * FROM bills_billrecord ORDER BY id')
        digest = hashlib.sha256(repr(cursor.fetchall()).encode('utf-8')).hexdigest()
    return dict(counts=counts, bill_rows_sha256=digest)


ERROR_TEXT = {
    'timeout': '视觉请求超过时限。',
    'http_4xx': '视觉服务返回 HTTP 4xx。',
    'http_5xx': '视觉服务返回 HTTP 5xx。',
    'schema': '识别结果未通过结构或字段校验。',
    'transport': '视觉连接或请求配置不可用。',
    'budget_refused': '调用或费用预算拒绝继续。',
    'not_called': '本张未调用视觉服务。',
}


def receipt_row(case):
    return dict(id=case['id'], image=case['image'], sha256=case['sha256'],
                expected=case['expected'], passed=False, mismatches=[], error_class=None,
                http_status=None, provider_code=None)


def score_receipt(row, owner, upload):
    """Report comparison results, never arbitrary values from provider output."""
    try:
        card = prepare_receipt_card(owner, upload, {})['cards'][0]
        fields = card['fields']
        actual = dict(amount=fields['amount'], merchant=card['merchant'],
                      date=fields['trade_time'][:10], bill_type=fields['bill_type'],
                      category_code=fields['category_code'])
        row['mismatches'] = [k for k, v in row['expected'].items() if actual[k] != v]
        row['passed'] = not row['mismatches']
    except LLMUnavailable as error:
        row.update(error_class=error.error_class, http_status=error.http_status, provider_code=error.provider_code)
        return error.permanent_http
    except ValueError:
        row['error_class'] = 'schema'
    return False


def report(output, stem):
    with stem.with_suffix('.json').open('x', encoding='utf-8') as file:
        json.dump(output, file, ensure_ascii=False, indent=2)
        file.write('\n')
    lines = ['# T-24b 合成票据视觉固定集', '',
             '**仅限本地 PIL 渲染的合成票据，不代表真实票据准确率。**', '',
             f"测量代码提交：`{output['code_commit']}`；模型：`{output['model']}`。",
             f"严格五字段全对：{output['passed']}/20；合成集准确率：{output['accuracy_pct']:.1f}%；门禁：{'达到' if output['gate_met'] else '未达到'}。",
             f"mock：{output.get('mock', '未执行')}；实库前后：{output['before']['counts']} / {output.get('after', {}).get('counts', '未核对')}。",
             f"隔离库恢复验证：{output.get('restore_verified', False)}；已 DROP：{output.get('isolation_dropped', False)}；实库 11 行摘要不变：{output.get('real_unchanged', False)}。", '',
             '|票据|结果|安全错误分类|HTTP|Provider code|不符字段 / 失败说明|', '|-|-|-|-|-|-|']
    for row in output['rows']:
        kind = row['error_class']
        details = ERROR_TEXT[kind] if kind else ('、'.join(row['mismatches']) or '五字段相符')
        lines.append(f"|{row['id']}|{'通过' if row['passed'] else '失败'}|{kind or '—'}|{row['http_status'] or '—'}|{row['provider_code'] or '—'}|{details}|")
    cost = output['cost']
    lines += ['', f"SDK {cost['sdk_calls']} 次（含 JSON 重试），输入 {cost['input_tokens']} / 输出 {cost['output_tokens']} tokens（实测 usage 与尚未结算预留合计），估算费用 ¥{cost['estimated_cost']}。",
              f"{cost['label']}。每百万 tokens 输入 ¥{cost['input_cny_per_million']} / 输出 ¥{cost['output_cny_per_million']} 采用 D-36 批准的中国内地 0–32K 历史价目；[百炼原公告](https://www.aliyun.com/notice/117515)。未知模型拒绝。",
              f"未观测用量的预留：{cost['unobserved_reservations']} 次；费用/调用预留拒绝：{cost['refused']}。",
              '成本硬上限 ¥1、SDK 尝试硬上限 20；每次调用前预留，缺 usage 保留保守预留，不按图片 base64 长度冒充 token。', '',
              f"备份：{output['backup']['bytes']} bytes；SHA256 `{output['backup']['sha256']}`（文件仅保留 .venv/backups/）。",
              f"清单 SHA256：`{output['manifest_sha256']}`。每图哈希、合成期望值、字段差异与安全错误分类见 JSON；不保存模型原文或实库个人内容。",
              f"中止说明：{output.get('halt_reason') or '无'}。"]
    with stem.with_suffix('.md').open('x', encoding='utf-8') as file:
        file.write('\n'.join(lines) + '\n')


def main():
    os.chdir(ROOT)
    if git('branch', '--show-current') != 'master' or git('diff', '--name-only') or git('diff', '--cached', '--name-only'):
        raise SystemExit('halt：须在 master 已提交代码上测量。')
    if settings.LLM_VISION_MODEL != 'qwen-vl-plus':
        raise SystemExit('halt：本轮只授权 qwen-vl-plus。')
    stem = ROOT / 'eval_reports' / 't24b_receipt_synthetic'
    mock_stem = ROOT / 'eval_reports' / 't24b_mock'
    if any(path.with_suffix(ext).exists() for path in (stem, mock_stem) for ext in ('.json', '.md')):
        raise SystemExit('halt：禁止覆盖既有报告。')
    manifest_path = ROOT / 'fixtures/receipts_t24/manifest.json'
    manifest = json.loads(manifest_path.read_text(encoding='utf-8'))
    assert manifest['synthetic_only'] and len(manifest['cases']) == 20
    for case in manifest['cases']:
        assert case['synthetic'] and hashlib.sha256((manifest_path.parent / case['image']).read_bytes()).hexdigest() == case['sha256']
    before = snapshot()
    assert before['counts'] == EXPECTED, 'halt：实库五元组与批准基线不符。'
    real_name = connection.settings_dict['NAME']
    assert real_name.startswith('managedb_fixture_'), 'halt: use a disposable synthetic database'
    stamp = datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ')
    isolated = 'managedb_t24b_' + uuid4().hex[:12]
    backup_path = ROOT / '.venv/backups' / ('t24b_' + stamp + '.sql')
    backup_path.parent.mkdir(parents=True, exist_ok=True)
    config = settings.DATABASES['default']
    env = {**os.environ, 'MYSQL_PWD': config.get('PASSWORD', '')}
    args = ['--host=' + (config.get('HOST') or '127.0.0.1'), '--port=' + str(config.get('PORT') or 3306),
            '--user=' + config['USER'], '--default-character-set=utf8mb4']
    subprocess.run([str(MYSQL/'mysqldump.exe'), *args, '--column-statistics=0', '--single-transaction',
                    '--result-file=' + str(backup_path), real_name], env=env, check=True,
                   stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    backup = dict(file=backup_path.name, bytes=backup_path.stat().st_size,
                  sha256=hashlib.sha256(backup_path.read_bytes()).hexdigest())
    assert backup['bytes'] > 0
    output = dict(code_commit=git('rev-parse', 'HEAD'), model=settings.LLM_VISION_MODEL,
                  synthetic_only=True, before=before, backup=backup, rows=[],
                  manifest_sha256=hashlib.sha256(manifest_path.read_bytes()).hexdigest())
    budget = ReceiptCost()
    created = False
    stage = '恢复或核对隔离库失败。'
    try:
        with connection.cursor() as cursor:
            cursor.execute('CREATE DATABASE `' + isolated + '` CHARACTER SET utf8mb4')
        created = True
        with backup_path.open('rb') as dump:
            subprocess.run([str(MYSQL/'mysql.exe'), *args, isolated], env=env, stdin=dump,
                           check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        connection.close()
        connection.settings_dict['NAME'] = isolated
        with connection.cursor() as cursor:
            cursor.execute('SELECT DATABASE()')
            assert cursor.fetchone()[0] == isolated
        assert snapshot() == before, 'halt：隔离恢复不一致。'
        output['restore_verified'] = True
        stage = 'mock 固定集执行或门禁失败。'
        call_command('run_eval', mode='mock', report=str(mock_stem.parent), name=mock_stem.name)
        mock = json.loads(mock_stem.with_suffix('.json').read_text(encoding='utf-8'))
        output['mock'] = {key: mock[key] for key in ('passed', 'total', 'rate')}
        assert mock['passed'] == mock['total'] == 60 and not mock.get('halted'), 'halt：mock 固定集未达到 60/60。'
        stage = '合成用户或默认类目初始化失败。'
        owner = get_user_model().objects.create_user('t24-vision-synthetic')
        initialize_default_categories(owner)
        stage = '进程未配置 LLM_API_KEY，未发起真测。'
        if not settings.LLM_API_KEY or not settings.LLM_API_KEY.strip():
            raise RuntimeError
        stage = '视觉固定集执行或零写入检查异常。'
        stop = None
        with action_accounting(budget):
            for case in manifest['cases']:
                row = receipt_row(case)
                if stop or budget.refused or budget.calls >= budget.MAX_CALLS:
                    row['error_class'] = 'not_called'
                else:
                    path = manifest_path.parent/case['image']
                    upload = SimpleUploadedFile(path.name, path.read_bytes())
                    if score_receipt(row, owner, upload):
                        stop = '视觉服务返回不可继续的认证、授权或端点状态，剩余样本未调用。'
                    if row['error_class'] == 'budget_refused' or budget.refused:
                        stop = ERROR_TEXT['budget_refused']
                output['rows'].append(row)
                label = 'PASS' if row['passed'] else (row['error_class'] or 'mismatch')
                print('synthetic receipt %02d: %s; sdk_calls=%d' %
                      (case['id'], label, budget.calls), flush=True)
        assert BillRecord.objects.filter(user=owner).count() == 0
        if stop:
            output['halt_reason'] = stop
    except Exception:
        # Even unexpected runtime errors can contain arbitrary provider strings.
        output['halt_reason'] = stage
    finally:
        connection.close()
        connection.settings_dict['NAME'] = real_name
        if created:
            with connection.cursor() as cursor:
                cursor.execute('DROP DATABASE `' + isolated + '`')
            output['isolation_dropped'] = True
        output['after'] = snapshot()
        output['real_unchanged'] = output['after'] == before
        output['cost'] = budget.snapshot()
        for case in manifest['cases'][len(output['rows']):]:
            output['rows'].append(dict(receipt_row(case), error_class='not_called'))
        output['error_counts'] = dict(Counter(row['error_class'] for row in output['rows']
                                              if row['error_class']))
        output['passed'] = sum(row['passed'] for row in output['rows'])
        output['accuracy_pct'] = output['passed'] * 5
        output['gate_met'] = (not output.get('halt_reason') and output['real_unchanged']
                              and output.get('restore_verified') and output.get('isolation_dropped')
                              and output.get('mock', {}).get('passed') == output.get('mock', {}).get('total') == 60
                              and not budget.refused and output['passed'] >= 16
                              and budget.calls <= 20 and Decimal(output['cost']['estimated_cost']) <= 1)
        report(output, stem)
    print(json.dumps({key: output[key] for key in ('passed', 'accuracy_pct', 'gate_met', 'cost', 'backup', 'real_unchanged')}, ensure_ascii=False))
    return 0 if output['gate_met'] else 1


if __name__ == '__main__':
    raise SystemExit(main())
