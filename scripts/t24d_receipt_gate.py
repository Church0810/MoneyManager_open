"""D-38: committed-code gate for one probe plus twenty synthetic receipts."""
import argparse
import sys
from pathlib import Path
from contextlib import contextmanager
from threading import Lock

if __package__ in (None, ''):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from scripts.t24_receipt_measure import (
    BillRecord, EXPECTED, MYSQL, ROOT, Decimal, SimpleUploadedFile, call_command,
    connection, datetime, get_user_model, git, hashlib, initialize_default_categories,
    json, os, receipt_row, settings, snapshot, subprocess, timezone, uuid4,
)
from scripts.t24c_receipt_diagnose import ENDPOINT, FIXTURE_SHA256, claim_attempt
from ai_assistant.services.llm_client import LLMClient, LLMUnavailable
from ai_assistant.services.receipt import SCHEMA, normalize_receipt, receipt_image, user_receipt_prompt
from ai_assistant.services.receipt_cost import ReceiptCost

MODEL = 'qwen3-vl-plus'
PRICE_SOURCE = 'https://help.aliyun.com/zh/model-studio/model-pricing'
GIT_COMMANDS = ('log -1 --format=%H', 'status --short', 'diff --name-only', 'diff --cached --name-only')


class RoundCost(ReceiptCost):
    MAX_CALLS = 21


class AttemptCost:
    """Limit a single receipt to one reservation and associate usage with that exact call."""

    def __init__(self, budget):
        self.budget = budget
        self.reserved = self.observed = None
        self.lock = Lock()

    def reserve(self, request, *, image_size):
        with self.lock:
            if self.reserved is not None:
                return None
            self.reserved = self.budget.reserve(request, image_size=image_size)
            return self.reserved

    def observe(self, reserved, usage):
        prompt = getattr(usage, 'prompt_tokens', None)
        completion = getattr(usage, 'completion_tokens', None)
        if type(prompt) is int and type(completion) is int and min(prompt, completion) >= 0:
            with self.lock:
                self.budget.observe(reserved, usage)
                self.observed = (prompt, completion)

    def evidence(self):
        with self.lock:
            tokens = self.observed or self.reserved
            return dict(reserved_tokens=self.reserved, observed_tokens=self.observed,
                        estimated_cost_cny=str(self.budget.token_cost(*tokens)) if tokens else None)


def measure_one(case, owner, directory, accounting, *, probe=False):
    row = receipt_row(case)
    row['schema_valid'] = False
    try:
        image_path = directory / case['image']
        _, url, size = receipt_image(SimpleUploadedFile(image_path.name, image_path.read_bytes()))
        status, parsed = LLMClient().vision_once(user_receipt_prompt(owner), url, SCHEMA,
                                                  image_size=size, accounting=accounting)
        row.update(http_status=status, schema_valid=True)
        if status != 200:
            row['error_class'] = 'transport'
        elif not probe:
            card = normalize_receipt(owner, parsed)
            fields = card['fields']
            actual = dict(amount=fields['amount'], merchant=card['merchant'], date=fields['trade_time'][:10],
                          bill_type=fields['bill_type'], category_code=fields['category_code'])
            row['mismatches'] = [name for name, expected in row['expected'].items() if actual[name] != expected]
            row['passed'] = not row['mismatches']
    except LLMUnavailable as error:
        row.update(http_status=error.http_status, provider_code=error.provider_code,
                   error_class=error.error_class, permanent_http=error.permanent_http)
    except ValueError:
        row['error_class'] = 'schema'
    return row


def run_round(cases, owner, folder, budget, output, attempts):
    def attempt(case, *, probe=False):
        accounting = AttemptCost(budget)
        row = measure_one(case, owner, folder, accounting, probe=probe)
        attempts.append((row, accounting))
        return row

    probe = output['probe'] = attempt(cases[0], probe=True)
    if (budget.calls != 1 or probe['http_status'] != 200 or not probe['schema_valid']
            or probe['error_class'] or budget.snapshot()['refused']):
        output['halt_reason'] = '单张复验未通过；未开始固定集。'
        return
    for case in cases:
        if budget.snapshot()['refused']:
            output['halt_reason'] = '费用上限触发；已停止调用。'
            return
        row = attempt(case)
        output['rows'].append(row)
        print('synthetic receipt %02d: %s; sdk_calls=%d' %
              (case['id'], 'PASS' if row['passed'] else row['error_class'] or 'mismatch', budget.calls), flush=True)
        if row.get('permanent_http') or row['error_class'] == 'budget_refused' or budget.snapshot()['refused']:
            output['halt_reason'] = '固定集出现不可继续的 HTTP 或费用状态。'
            return


def git_state(path):
    state = {}
    with path.open('x', encoding='utf-8', newline='\n') as log:
        for command in GIT_COMMANDS:
            raw = subprocess.check_output(['git', *command.split()], cwd=ROOT).decode('utf-8')
            state[command] = raw
            log.write('$ git ' + command + '\n' + raw)
    if git('branch', '--show-current') != 'master' or state[GIT_COMMANDS[2]] or state[GIT_COMMANDS[3]]:
        raise RuntimeError('必须在已提交的 master 上测量。')
    return state


@contextmanager
def restored_db(output, prefix):
    real = connection.settings_dict['NAME']
    before = output['before'] = snapshot()
    if not real.startswith('managedb_fixture_') or before['counts'] != EXPECTED:
        raise RuntimeError('实库五元组与批准基线不符。')
    stamp = datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%S%fZ')
    isolated = 'managedb_t24d_' + uuid4().hex[:12]
    backup = ROOT / '.venv/backups' / (prefix + '_' + stamp + '.sql')
    backup.parent.mkdir(parents=True, exist_ok=True)
    config = settings.DATABASES['default']
    env = {**os.environ, 'MYSQL_PWD': config.get('PASSWORD', '')}
    args = ['--host=' + (config.get('HOST') or '127.0.0.1'), '--port=' + str(config.get('PORT') or 3306),
            '--user=' + config['USER'], '--default-character-set=utf8mb4']
    subprocess.run([str(MYSQL / 'mysqldump.exe'), *args, '--column-statistics=0', '--single-transaction',
                    '--result-file=' + str(backup), real], env=env, check=True, capture_output=True)
    output['backup'] = dict(file=backup.name, bytes=backup.stat().st_size,
                            sha256=hashlib.sha256(backup.read_bytes()).hexdigest())
    if not output['backup']['bytes']:
        raise RuntimeError('备份为空。')
    created = False
    try:
        with connection.cursor() as cursor:
            cursor.execute('CREATE DATABASE `' + isolated + '` CHARACTER SET utf8mb4')
        created = True
        with backup.open('rb') as dump:
            subprocess.run([str(MYSQL / 'mysql.exe'), *args, isolated], env=env, stdin=dump,
                           check=True, capture_output=True)
        connection.close()
        connection.settings_dict['NAME'] = isolated
        with connection.cursor() as cursor:
            cursor.execute('SELECT DATABASE()')
            if cursor.fetchone()[0] != isolated:
                raise RuntimeError('隔离库连接错误。')
        if snapshot() != before:
            raise RuntimeError('隔离恢复不一致。')
        output['restore_verified'] = True
        yield
    finally:
        connection.close()
        connection.settings_dict['NAME'] = real
        if created:
            with connection.cursor() as cursor:
                cursor.execute('DROP DATABASE `' + isolated + '`')
            output['isolation_dropped'] = True
        output['after'] = snapshot()
        output['real_unchanged'] = output['after'] == before


def approved_cases(manifest_path):
    manifest = json.loads(manifest_path.read_bytes())
    cases = manifest['cases']
    if (not manifest['synthetic_only'] or [case['id'] for case in cases] != list(range(1, 21))
            or cases[0]['image'] != 'receipt_01.png' or cases[0]['sha256'] != FIXTURE_SHA256):
        raise RuntimeError('合成固定集清单不符。')
    for case in cases:
        name = case['image']
        if (not case['synthetic'] or name != os.path.basename(name)
                or hashlib.sha256((manifest_path.parent / name).read_bytes()).hexdigest() != case['sha256']):
            raise RuntimeError('合成固定集图片校验失败。')
    return cases


def run_mock():
    evidence = {}
    if settings.LLM_API_KEY or git('branch', '--show-current') != 'master' or git('diff', 'HEAD', '--name-only'):
        raise RuntimeError('mock 门禁需要已提交的 master 且无 API Key。')
    with restored_db(evidence, 't24d_mock'):
        call_command('run_eval', mode='mock', report=str(ROOT / '.venv'), name='t24d_mock')
        result = json.loads((ROOT / '.venv/t24d_mock.json').read_text(encoding='utf-8'))
        if result['passed'] != 60 or result['total'] != 60 or result.get('halted'):
            raise RuntimeError('mock 固定集未达到 60/60。')
        evidence['passed'] = evidence['total'] = 60
    if not evidence['real_unchanged']:
        raise RuntimeError('实库前后核对不一致。')
    print(json.dumps(evidence, ensure_ascii=False))
    return 0


def report(output, stem):
    with stem.with_suffix('.json').open('x', encoding='utf-8') as handle:
        json.dump(output, handle, ensure_ascii=False, indent=2)
        handle.write('\n')
    accuracy = output['accuracy_pct']
    percentage = f'{accuracy:.1f}%' if accuracy is not None else '未完成固定集，不计准确率'
    probe = output.get('probe', {})
    cost = output['cost']
    lines = ['# T-24d 合成票据视觉复验与门禁', '',
             '**仅用 PIL 渲染的合成票据，不代表真实票据准确率。**', '',
             f"测量提交：`{output['code_commit']}`；模型：`{MODEL}`。",
             f"单张复验：HTTP {probe.get('http_status')}，schema {'通过' if probe.get('schema_valid') else '未通过'}，错误：{probe.get('error_class')} / {probe.get('provider_code')}。",
             f"固定集严格五字段全对：{output['passed']}/20；准确率：{percentage}；门禁：{'达到' if output['gate_met'] else '未达到'}。",
             f"SDK 调用：{cost['sdk_calls']}/21；观测 usage：{cost['observed_calls']} 次；入/出 token（观测值加无观测项预留）：{cost['input_tokens']} / {cost['output_tokens']}；估算 ¥{cost['estimated_cost']}（上限 ¥1，估算非账单、实际扣费未核实）。",
             f"[百炼模型价格]({PRICE_SOURCE})：北京 ≤32K，输入 ¥1 / 输出 ¥10 每百万 token。",
             f"备份：{output.get('backup', {})}；实库前后：{output.get('before', {}).get('counts')} / {output.get('after', {}).get('counts')}；实库账单摘要一致：{output.get('real_unchanged', False)}；隔离恢复核验：{output.get('restore_verified', False)}；隔离库已 DROP：{output.get('isolation_dropped', False)}。",
             f"测量前后 Git 证据相同：{output['git_unchanged']}；停止原因：{output.get('halt_reason', '无')}。", '',
             '|票据|结果|HTTP|错误分类/代码|不符字段|预留入/出|观测入/出|估算 ¥|', '|-|-|-|-|-|-|-|-|']
    for row in ([probe] if probe else []) + output['rows']:
        label = '复验' if row is probe else row['image']
        verdict = 'schema 通过' if row is probe and row.get('schema_valid') else ('通过' if row['passed'] else '未通过')
        lines.append(f"|{label}|{verdict}|{row['http_status'] or '-'}|{row['error_class'] or '-'} / {row['provider_code'] or '-'}|"
                     f"{', '.join(row['mismatches']) or '-'}|{row.get('reserved_tokens') or '-'}|"
                     f"{row.get('observed_tokens') or '-'}|{row.get('estimated_cost_cny') or '-'}|")
    with stem.with_suffix('.md').open('x', encoding='utf-8') as handle:
        handle.write('\n'.join(lines) + '\n')


def run_real():
    if (settings.LLM_VISION_MODEL != MODEL or settings.LLM_BASE_URL.rstrip('/') != ENDPOINT
            or not (settings.LLM_API_KEY or '').strip()):
        raise RuntimeError('批准的模型、端点或凭据未就绪。')
    manifest_path = ROOT / 'fixtures/receipts_t24/manifest.json'
    cases = approved_cases(manifest_path)
    stem = ROOT / 'eval_reports/t24d_receipt_synthetic'
    marker = ROOT / '.venv/t24d-vision.started'
    pre_log = ROOT / '.venv/t24d-git-before.log'
    post_log = ROOT / '.venv/t24d-git-after.log'
    if any(path.exists() for path in (marker, pre_log, post_log, stem.with_suffix('.md'), stem.with_suffix('.json'))):
        raise RuntimeError('本轮已开始或已归档；禁止再执行。')
    before_git = git_state(pre_log)
    commit = before_git[GIT_COMMANDS[0]].strip()
    output = dict(code_commit=commit, model=MODEL, synthetic_only=True, pricing_source=PRICE_SOURCE,
                  manifest_sha256=hashlib.sha256(manifest_path.read_bytes()).hexdigest(), rows=[])
    budget, attempts = RoundCost(), []
    stage = '隔离库准备或清理失败。'
    try:
        with restored_db(output, 't24d'):
            owner = get_user_model().objects.create_user('t24d-vision-synthetic')
            initialize_default_categories(owner)
            claim_attempt(marker, commit)
            stage = '复验或固定集执行中出现异常；禁止重跑。'
            run_round(cases, owner, manifest_path.parent, budget, output, attempts)
            if BillRecord.objects.filter(user=owner).exists():
                raise RuntimeError('测量路径写入账单。')
            output['no_synthetic_bills_written'] = True
            stage = '隔离库清理失败。'
    except Exception:
        output['halt_reason'] = stage
    finally:
        after_git = git_state(post_log)
        output['git_unchanged'] = before_git == after_git
        output['cost'] = cost = budget.snapshot()
        for row, accounting in attempts:
            row.update(accounting.evidence())
        for case in cases[len(output['rows']):]:
            output['rows'].append(dict(receipt_row(case), error_class='not_called', schema_valid=False))
        output['passed'] = sum(row['passed'] for row in output['rows'])
        output['gate_attempted'] = sum(row.get('reserved_tokens') is not None for row in output['rows'])
        output['accuracy_pct'] = output['passed'] * 5 if output['gate_attempted'] == 20 else None
        output['gate_met'] = bool(not output.get('halt_reason') and output['git_unchanged']
                                  and output.get('restore_verified') and output.get('isolation_dropped')
                                  and output.get('real_unchanged') and output.get('no_synthetic_bills_written')
                                  and output['gate_attempted'] == 20 and cost['sdk_calls'] == 21
                                  and not cost['refused'] and Decimal(cost['estimated_cost']) <= 1
                                  and output['passed'] >= 16)
        report(output, stem)
    print(json.dumps({key: output.get(key) for key in ('passed', 'accuracy_pct', 'gate_met', 'cost', 'halt_reason')},
                     ensure_ascii=False))
    return 0 if output['gate_met'] else 1


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('mode', choices=('mock', 'real'))
    try:
        raise SystemExit(run_mock() if parser.parse_args().mode == 'mock' else run_real())
    except Exception:
        raise SystemExit('halt: T-24d preflight or evidence failure; do not retry a claimed real run.') from None
