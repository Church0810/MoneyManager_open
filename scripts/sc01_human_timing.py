"""C-16 人工双侧计时。仅监听页面，记录合成账单及参与者问卷。"""

import argparse
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from hashlib import sha256
from importlib.metadata import version
import json
import os
from pathlib import Path
import secrets
import subprocess
from time import monotonic
from urllib.error import URLError
from urllib.request import urlopen

if __package__:
    from . import sc01_browser_timing as common
else:
    import sc01_browser_timing as common

from django.conf import settings
from django.contrib.auth import get_user_model
from django.db import connections


ROOT = common.ROOT
LOCAL = ROOT / '.venv'
OVERLAY = Path(__file__).with_name('sc01_human_overlay.js')
DUMP_EXE = Path(os.environ.get('MYSQL_BIN_DIR', '.')) / 'mysqldump.exe'
SURVEY = {'ease': '整个记账流程是否易用？', 'trust': '你信任确认卡上的信息吗？',
          'reuse': '你愿意继续使用这个功能吗？'}
OPERATION_TIMEOUT = 15 * 60 * 1000


def backup(proof_path, refresh):
    if not proof_path.resolve().is_relative_to(LOCAL.resolve()):
        raise common.StopRun('备份凭证必须留在 .venv 中。')
    if not proof_path.exists() or refresh:
        cfg = settings.DATABASES['default']
        directory = LOCAL / 'backups'
        directory.mkdir(exist_ok=True)
        target = directory / f"managedb_before_sc01_human_{datetime.now():%Y%m%d_%H%M%S_%f}.sql"
        env = {**os.environ, 'MYSQL_PWD': cfg['PASSWORD']}
        args = [str(DUMP_EXE), '--host=' + cfg['HOST'], '--port=' + str(cfg['PORT']),
                '--user=' + cfg['USER'], '--single-transaction', '--routines', '--triggers',
                '--events', '--column-statistics=0', '--no-tablespaces', '--set-gtid-purged=OFF',
                '--default-character-set=utf8mb4', '--result-file=' + str(target), cfg['NAME']]
        result = subprocess.run(args, env=env, capture_output=True, timeout=60)
        if result.returncode:
            raise common.StopRun(f'备份失败，mysqldump 退出码 {result.returncode}。')
        data = target.read_bytes()
        if b'CREATE TABLE' not in data or b'Dump completed' not in data:
            raise common.StopRun('mysqldump 文件缺少表结构或结束标记。')
        proof = {'path': str(target.relative_to(ROOT)), 'bytes': len(data),
                 'sha256': sha256(data).hexdigest()}
        pending = proof_path.with_suffix('.pending')
        common.dump_json(pending, proof, mode='x')
        pending.replace(proof_path)
    proof = common.verify_backup(proof_path)
    print(f"备份已核对：{proof['filename']}，{proof['bytes']} 字节，SHA256 {proof['sha256']}", flush=True)
    return proof


def preflight(backup_path, refresh):
    if not all(os.environ.get(key, '').strip() for key in ('LLM_API_KEY', 'LLM_BASE_URL', 'LLM_MODEL')):
        raise common.StopRun('进程缺少模型配置，请用验收启动器载入用户级环境变量。')
    try:
        with urlopen(common.BASE_URL + '/login/', timeout=6) as response:
            if response.status != 200:
                raise common.StopRun('本地登录页未就绪。')
    except (URLError, TimeoutError):
        raise common.StopRun('本地服务未就绪，请先启动 8903 服务。') from None
    counts = common.db_counts()
    if counts != common.EXPECTED_DB or get_user_model().objects.filter(username=common.USERNAME).exists():
        raise common.StopRun('实库前置状态不是 1 个用户、11 笔账单、42 个文档，或合成账号已存在。')
    return backup(backup_path, refresh), counts, common.original_bill_digest()


def open_chrome(playwright):
    return playwright.chromium.launch(channel='chrome', headless=False)


def restore_and_check(report, user_id, before_digest):
    try:
        if user_id is not None:
            common.remove_synthetic(user_id)
        report['after'] = common.db_counts()
        report['original_bills_unchanged'] = common.original_bill_digest() == before_digest
        report['synthetic_removed'] = not get_user_model().objects.filter(username=common.USERNAME).exists()
        if (report['after'] != report['before'] or not report['original_bills_unchanged']
                or not report['synthetic_removed']):
            raise common.StopRun('清理后库状态或原有账单内容不一致。')
    finally:
        connections.close_all()


def reconcile_case(row, entries, today, clock, allowed_codes):
    bills = row['bills']
    bill_pks = {bill['pk'] for bill in bills}
    if len(bill_pks) != len(bills) or any(not isinstance(pk, int) or pk <= 0 for pk in bill_pks):
        raise common.StopRun('新增账单主键无效或重复。')
    if any(not bill['created_at'] or (bill['bill_type'], bill['category']) not in allowed_codes
           for bill in bills):
        raise common.StopRun('新增账单缺少入库时间或不属于当前用户的有效类目。')
    if row['side'] == 'ai':
        displayed = row['displayed_pks']
        displayed_set = set(displayed)
        stored_order = [bill['pk'] for bill in bills if bill['pk'] in displayed_set]
        if displayed != stored_order:
            raise common.StopRun(f"AI 第 {row['case']} 句：页面编号与 DB 主键不一致")

    if (row['observed_success_count'] != len(bills)
            or (row['ok'] and len(bills) != len(entries))):
        row.update(ok=False, elapsed_ms=None, failure='成功提示数量与新增账单数量不一致，疑似重复提交或提示漏捕。')
        return
    try:
        common.verify_operation(row, entries, today, clock)
    except common.StopRun as error:
        # Case content and timing errors invalidate the sample, while the ledger stays reconciled.
        row.update(ok=False, elapsed_ms=None, failure=str(error))


def measure_case(page, read_db, user_id, side, index, text, entries, today, checkpoint):
    from playwright.sync_api import Error as BrowserError, TimeoutError as BrowserTimeout

    before = read_db(common.bill_pks, user_id)
    row = {'side': side, 'case': index, 'input': text, 'ok': False,
           'elapsed_ms': None, 'bills': [], 'failure': None}
    clock = None
    pending = set()

    def request_started(request):
        if request.method == 'POST':
            pending.add(request)

    def request_ended(request):
        pending.discard(request)

    page.on('request', request_started)
    page.on('requestfinished', request_ended)
    page.on('requestfailed', request_ended)
    try:
        page.evaluate('state => window.sc01Human.setCase(state)', {
            'id': f'{side}-{index}', 'side': side, 'index': index, 'text': text,
            'today': today.isoformat(), 'expected': len(entries),
            'start': None, 'stops': [], 'failure': None,
        })
        path = '/bills/manual-entry/' if side == 'manual' else '/ai/'
        page.goto(common.BASE_URL + path, wait_until='domcontentloaded')
        try:
            page.wait_for_function('''() => {
              const clock = window.sc01Human?.read();
              return clock && (clock.failure || clock.stops.length === clock.expected);
            }''', timeout=OPERATION_TIMEOUT)
            # Let the participant see the success or failure before navigating to the next case.
            # This pause is after the captured stop and does not count toward the operation.
            page.wait_for_timeout(850)
        except BrowserTimeout:
            row['failure'] = '等待超时，未获得全部成功提示。'
        deadline = monotonic() + 20
        while pending and monotonic() < deadline:
            page.wait_for_timeout(50)
        if pending:
            raise common.StopRun('写入请求未结束，无法对账。')
        clock = page.evaluate('window.sc01Human.read()')
        row['failure'] = row['failure'] or clock['failure']
        row['ok'] = not row['failure']
    except common.StopRun as error:
        row['failure'] = str(error)
        raise
    except (BrowserError, KeyboardInterrupt) as error:
        row['failure'] = '浏览器会话中断或等待超时'
        raise common.StopRun(row['failure']) from error
    finally:
        for name, listener in (('request', request_started), ('requestfinished', request_ended),
                               ('requestfailed', request_ended)):
            page.remove_listener(name, listener)
        try:
            row['bills'] = read_db(common.new_receipts, user_id, before)
            row['observed_success_count'] = len(clock['stops']) if clock else 0
            if side == 'ai':
                row['displayed_pks'] = [stop['pk'] for stop in clock['stops']] if clock else []
            allowed_codes = read_db(common.category_names, user_id)
            reconcile_case(row, entries, today, clock, allowed_codes)
        except common.StopRun as error:
            row.update(ok=False, elapsed_ms=None, failure=str(error))
            raise
        finally:
            checkpoint(row)


def results(rows, halt, survey):
    summary = common.summarize(rows, halt)
    summary['gate_met'] = bool(summary['gate_met'] and survey)
    return summary


def measure(browser, check, local_output):
    from playwright.sync_api import Error as BrowserError

    proof, counts, digest = check
    today = common.local_today()
    report = {'protocol': 'C-16', 'business_date': today.isoformat(), 'playwright': version('playwright'),
              'chrome': browser.version, 'backup': proof, 'before': counts, 'after': None,
              'rows': [], 'halt': None, 'usability': None}
    common.dump_json(local_output, report, mode='x')
    user_id = None
    context = None

    def checkpoint(row):
        report['rows'].append(row)
        common.dump_json(local_output, report)

    def setup_account():
        password = secrets.token_urlsafe(24)
        return common.create_synthetic(password), password

    with ThreadPoolExecutor(max_workers=1) as worker:
        def read_db(function, *args):
            return worker.submit(function, *args).result()

        try:
            user_id, password = read_db(setup_account)
            context = browser.new_context(viewport={'width': 1366, 'height': 768})
            context.route('**/*', lambda route: route.continue_()
                          if route.request.url.startswith(common.BASE_URL + '/') else route.abort())
            context.add_init_script(path=OVERLAY)
            page = context.new_page()
            common.login(page, password)
            for side in ('manual', 'ai'):
                for index, (text, entries) in enumerate(common.CASES, 1):
                    measure_case(page, read_db, user_id, side, index, text, entries, today, checkpoint)
            page.evaluate('items => window.sc01Human.questionnaire(items)', SURVEY)
            answer = page.wait_for_function('window.sc01Survey', timeout=OPERATION_TIMEOUT).json_value()
            report['usability'] = {key: int(answer[key]) for key in SURVEY}
        except common.StopRun as error:
            report['halt'] = str(error)
        except (Exception, KeyboardInterrupt) as error:
            report['halt'] = f'会话中断（{type(error).__name__}）。'
        finally:
            try:
                if context:
                    context.close()
            except BrowserError:
                pass
            try:
                if user_id is not None:
                    recorded = {bill['pk'] for row in report['rows'] for bill in row['bills']}
                    report['ledger_reconciled'] = read_db(common.bill_pks, user_id) == recorded
                    if not report['ledger_reconciled']:
                        report['halt'] = '合成账号存在未能逐句勾稽的账单。'
            except Exception as error:
                report['halt'] = f'逐句勾稽核验失败（{type(error).__name__}）。'
            try:
                read_db(restore_and_check, report, user_id, digest)
            except (Exception, KeyboardInterrupt) as error:
                report['halt'] = f"{report['halt'] or ''} 库复原核验失败（{type(error).__name__}）。".strip()
            report['summary'] = results(report['rows'], report['halt'], report['usability'])
            common.dump_json(local_output, report)
    return report


def write_report(target, report):
    summary = report['summary']
    proof = report['backup']
    lines = ['# SC-01 人工双侧计时（C-16）', '',
             f"业务日期 {report['business_date']}；Chrome {report['chrome']}（有界面），Playwright {report['playwright']}。", '',
             '手工从首个表单字段聚焦或输入开始，AI 从首个账单描述粘贴或输入开始。'
             '到最后一笔成功提示为止，使用页面 performance.now() 的同一时间轴，包含期间人工阅读、选择、核对和修正。'
             '第 10 句每侧录两笔但计一次。登录、进入页面、成功提示后的核对和问卷在计时外。失败保留并排除出均值，未重试。', '',
             f"写入前备份 `{proof['filename']}`，{proof['bytes']} 字节，SHA256 `{proof['sha256']}`。", '']
    for side, label in (('manual', '手工'), ('ai', 'AI')):
        stat = summary[side]
        average = '无有效测量' if stat['mean_ms'] is None else f"{stat['mean_ms']} ms"
        lines.append(f"- {label}成功 {stat['successful']}/{stat['attempted']} 次，均值 {average}。")
    delta = summary['reduction_pct']
    lines += ['', f"降幅 `1 − AI 均值 / 手工均值` 为 {f'{delta}%' if delta is not None else '未计算'}。"
              f"SC-01 门禁{'达到' if summary['gate_met'] else '未达到'}。", '']
    if report['halt']:
        lines += [f"停止原因：{report['halt']}", '']
    lines += ['|方式|序号|合成输入|成功|耗时 ms|新增 PK @ created_at|失败原因|', '|-|-|-|-|-|-|-|']
    for row in report['rows']:
        label = '手工' if row['side'] == 'manual' else 'AI'
        receipts = '<br>'.join(f"{bill['pk']} @ {bill['created_at']}" for bill in row['bills']) or '—'
        elapsed = row['elapsed_ms'] if row['elapsed_ms'] is not None else '—'
        lines.append(f"|{label}|{row['case']}|{row['input']}|{'是' if row['ok'] else '否'}|"
                     f"{elapsed}|{receipts}|{row['failure'] or '—'}|")
    lines += ['', f"库状态 `{report['before']}` → `{report['after']}`。"
              f"原账单一致：{report.get('original_bills_unchanged', '待核对')}；"
              f"合成账号已清理：{report.get('synthetic_removed', '待核对')}；"
              f"逐句勾稽完整：{report.get('ledger_reconciled', '待核对')}。", '', '## SC-10 人工评分', '']
    survey = report['usability'] or {}
    lines += [f'- {question} {survey.get(key, "未填写")}' for key, question in SURVEY.items()]
    common.dump_json(target.with_suffix('.json'), report, mode='x')
    with target.with_suffix('.md').open('x', encoding='utf-8') as output:
        output.write('\n'.join(lines) + '\n')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--backup-proof', required=True, type=Path, help='位于 .venv 的备份凭证 JSON')
    parser.add_argument('--refresh-backup-proof', action='store_true', help='创建新备份并替换本地凭证')
    parser.add_argument('--preflight', action='store_true', help='只检查服务、备份、实库和 Chrome')
    options = parser.parse_args()

    from playwright.sync_api import Error as BrowserError, sync_playwright
    target = ROOT / 'eval_reports' / 't16_sc01_human'
    checkpoint = LOCAL / 't16_sc01_human_checkpoint.json'
    try:
        if checkpoint.exists() or any(target.with_suffix(ext).exists() for ext in ('.md', '.json')):
            raise common.StopRun('已有计时报告或检查点，禁止覆盖。')
        check = preflight(options.backup_proof, options.refresh_backup_proof)
        with sync_playwright() as playwright:
            browser = open_chrome(playwright)
            if options.preflight:
                page = browser.new_page()
                page.goto(common.BASE_URL + '/login/', wait_until='domcontentloaded')
                page.locator('#username').wait_for(state='visible', timeout=5000)
                page.evaluate(OVERLAY.read_text(encoding='utf-8'))
                if not page.evaluate('typeof window.sc01Human?.read === "function"'):
                    raise common.StopRun('Chrome 无法加载人工计时引导。')
                print(f'预检通过：有界面 Chrome {browser.version}，Playwright {version("playwright")}，库状态 1/11/42。')
                browser.close()
                return 0
            try:
                report = measure(browser, check, checkpoint)
            finally:
                try:
                    browser.close()
                except BrowserError:
                    pass
        write_report(target, report)
        print('已保存人工计时和清理结果。' if not report['halt'] else f"计时停止：{report['halt']}")
        return 2 if report['halt'] else 0
    except common.StopRun as error:
        parser.exit(2, f'【拒跑】{error}\n')
    except (BrowserError, OSError, ValueError, KeyError, subprocess.SubprocessError) as error:
        parser.exit(2, f'【拒跑】备份凭证或运行环境无法验证（{type(error).__name__}）。\n')


if __name__ == '__main__':
    raise SystemExit(main())
