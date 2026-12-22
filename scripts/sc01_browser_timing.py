"""C-14 browser operation timing against a backed-up disposable database."""

import argparse
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from decimal import Decimal
from hashlib import sha256
from importlib.metadata import version
import json
import os
from pathlib import Path
import re
import secrets
from statistics import mean
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
os.environ.setdefault('DJANGO_SETTINGS_MODULE', 'MoneyManager.settings')

import django

django.setup()

from django.contrib.auth import get_user_model
from django.contrib.sessions.models import Session
from django.db import connections, transaction
from ai_assistant.models import KnowledgeDoc
from ai_assistant.services.extractor import local_today
from bills.models import BillRecord
from bills.services.default_categories import CATEGORY_MODELS, initialize_default_categories

BASE_URL = f"http://127.0.0.1:{int(os.environ.get('SC01_PORT', '8903'))}"
USERNAME = 'sc01_tester'
EXPECTED_DB = json.loads(os.environ.get('SC01_EXPECTED_DB', 'null'))


def expense(amount, category, days_ago=0):
    return amount, 'expense', category, days_ago


def salary(amount):
    return amount, 'income', 'salary', 0


CASES = (
    ('午饭38', (expense('38', 'food'),)),
    ('奶茶15', (expense('15', 'food'),)),
    ('昨天打车26', (expense('26', 'transport', 1),)),
    ('工资5000', (salary('5000'),)),
    ('购物52', (expense('52', 'shopping'),)),
    ('还信用卡1500', (('1500', 'neutral', 'credit_card_repayment', 0),)),
    ('前天咖啡18', (expense('18', 'food', 2),)),
    ('缴电费50', (expense('50', 'utilities'),)),
    ('前天花了三十八块五', (expense('38.50', 'other', 2),)),
    ('工资5000吃饭38', (salary('5000'), expense('38', 'food'))),
    ('奶茶38', (expense('38', 'food'),)),
    ('今天午饭32', (expense('32', 'food'),)),
    ('昨天超市156.5', (expense('156.50', 'shopping', 1),)),
    ('今天话费50', (expense('50', 'utilities'),)),
    ('昨天电影票45', (expense('45', 'entertainment', 1),)),
    ('今天工资8000', (salary('8000'),)),
    ('前天水果23.8', (expense('23.80', 'food', 2),)),
    ('今天地铁6', (expense('6', 'transport'),)),
    ('昨天请客吃饭268', (expense('268', 'food', 1),)),
    ('今天买书89', (expense('89', 'shopping'),)),
)

# sessionStorage survives the manual form's POST/redirect. Each document has its
# own performance.now() origin, so store origin + offset on both sides.
BROWSER_CLOCK = r"""
(() => {
    const key = 'sc01-clock';
    const now = () => performance.timeOrigin + performance.now();
    const state = () => JSON.parse(sessionStorage.getItem(key) || 'null');
    const write = value => sessionStorage.setItem(key, JSON.stringify(value));
    const manual = location.pathname === '/bills/manual-entry/';
    const ai = location.pathname === '/ai/';
    const seen = new WeakSet();
    const start = side => {
        const clock = state();
        if (clock?.side === side && clock.start === null) {
            clock.start = now();
            write(clock);
        }
    };
    document.addEventListener('focusin', event => {
        if (manual && event.target.matches('.entry-form input[name="amount"]')) start('manual');
    }, true);
    document.addEventListener('paste', event => {
        if (ai && event.target.id === 'text') start('ai');
    }, true);
    new MutationObserver(() => {
        const clock = state();
        if (!clock || clock.start === null || clock.stops.length >= clock.expected) return;
        if (manual && clock.side === 'manual') {
            const toast = [...document.querySelectorAll('.qtoast.success.show .qtoast-content')]
                .find(node => !seen.has(node) && node.textContent.trim() === '记账成功！');
            if (!toast) return;
            seen.add(toast);
            clock.stops.push({time: now()});
        } else if (ai && clock.side === 'ai') {
            const receipt = document.getElementById('message')?.textContent.match(/^已入账，记录编号 (\d+)$/);
            if (!receipt || clock.stops.some(stop => stop.pk === Number(receipt[1]))) return;
            clock.stops.push({time: now(), pk: Number(receipt[1])});
        } else {
            return;
        }
        write(clock);
    }).observe(document, {subtree: true, childList: true, characterData: true, attributes: true});
})();
"""


class StopRun(Exception):
    """C-14 stop condition that needs a recorded partial result."""


class OperationFailed(Exception):
    """A browser operation ended without all of its success prompts."""


def verify_backup(path):
    proof = json.loads(path.read_text(encoding='utf-8-sig'))
    dump = (ROOT / proof['path']).resolve()
    if not dump.is_relative_to(ROOT / '.venv' / 'backups'):
        raise StopRun('备份路径超出 .venv/backups')
    content = dump.read_bytes()
    if len(content) != proof['bytes'] or sha256(content).hexdigest().lower() != proof['sha256'].lower():
        raise StopRun('备份字节数或 SHA256 不一致')
    return {'filename': dump.name, 'bytes': len(content), 'sha256': proof['sha256']}


def db_counts():
    return {'users': get_user_model().objects.count(), 'bills': BillRecord.objects.count(),
            'docs': KnowledgeDoc.objects.count()}


def original_bill_digest():
    rows = BillRecord.objects.exclude(user__username=USERNAME).order_by('pk').values()
    serialized = json.dumps(list(rows), ensure_ascii=False, sort_keys=True, default=str)
    return sha256(serialized.encode('utf-8')).hexdigest()


def create_synthetic(password):
    with transaction.atomic():
        model = get_user_model()
        if model.objects.filter(username=USERNAME).exists():
            raise StopRun('合成账号已存在')
        user = model.objects.create_user(username=USERNAME, password=password)
        initialize_default_categories(user)
        for kind, count in {'expense': 12, 'income': 7, 'neutral': 6}.items():
            if CATEGORY_MODELS[kind].objects.filter(user=user).count() != count:
                raise StopRun('合成账号默认分类不完整')
        return user.pk


def remove_synthetic(user_id):
    with transaction.atomic():
        user = get_user_model().objects.get(pk=user_id, username=USERNAME)
        for session in Session.objects.all().iterator():
            if session.get_decoded().get('_auth_user_id') == str(user_id):
                session.delete()
        user.delete()


def login(page, password):
    page.goto(BASE_URL + '/login/', wait_until='domcontentloaded')
    page.locator('#username').fill(USERNAME)
    page.locator('#password').fill(password)
    page.locator('button[type="submit"]').click()
    page.wait_for_url(lambda url: '/login/' not in url, wait_until='domcontentloaded')


def arm(page, side, count):
    page.evaluate("""([side, expected]) => sessionStorage.setItem('sc01-clock', JSON.stringify({
        side, expected, start: null, stops: []
    }))""", [side, count])


def read_clock(page):
    return page.evaluate("JSON.parse(sessionStorage.getItem('sc01-clock') || 'null')")


def wait_for_receipt(page, count, timeout):
    page.wait_for_function(
        "count => JSON.parse(sessionStorage.getItem('sc01-clock'))?.stops.length >= count",
        arg=count, timeout=timeout,
    )


def record_manually(page, date, entries, product_desc=''):
    from playwright.sync_api import TimeoutError as BrowserTimeout

    form = page.locator('.entry-form')
    for index, (amount, kind, category, days_ago) in enumerate(entries, 1):
        day = date - timedelta(days=days_ago)
        form.locator('[name=amount]').fill(amount)
        form.locator(f'.toggle-btn[data-type="{kind}"]').click()
        form.locator('[name=category]').select_option(category)
        form.locator('[name=trade_time]').fill(f'{day}T00:00')
        form.locator('[name=counterparty]').fill('合成交易')
        form.locator('[name=payment_method]').select_option('other')
        if product_desc:
            form.locator('[name=product_desc]').fill(product_desc)
        form.locator('button[type="submit"]').click()
        try:
            wait_for_receipt(page, index, 10000)
        except BrowserTimeout:
            if page.locator('.qtoast.error').count():
                raise OperationFailed('手工表单显示记账失败') from None
            raise OperationFailed('等待手工表单成功提示超时') from None


def paste_and_extract(page, text):
    page.evaluate('text => navigator.clipboard.writeText(text)', text)
    text_box = page.locator('#text')
    text_box.focus()
    text_box.press('Control+a')
    text_box.press('Control+v')
    if text_box.input_value() != text:
        raise OperationFailed('浏览器粘贴内容未送入输入框')
    page.locator('#extract-form button[type="submit"]').click()


def wait_for_cards(page):
    from playwright.sync_api import TimeoutError as BrowserTimeout

    try:
        page.wait_for_function("""() => document.querySelector('#cards article') ||
          /暂不可用|超时|当前功能用于记账|无法/.test(document.getElementById('message').textContent)""",
                               timeout=18000)
    except BrowserTimeout:
        raise OperationFailed('等待抽取卡片超时') from None
    if not page.locator('#cards article').count():
        raise OperationFailed('抽取未生成确认卡片')


def record_with_ai(page, text, entries, category_names):
    from playwright.sync_api import TimeoutError as BrowserTimeout

    paste_and_extract(page, text)
    wait_for_cards(page)
    if len(entries) == 1 and page.locator('#cards article p').filter(has_text='请补充类目。').count():
        _, kind, category, _ = entries[0]
        page.locator('#cards article').first.wait_for(state='visible')
        # The old card is still shown during the follow-up request.
        old_card = page.locator('#cards article').first.element_handle()
        paste_and_extract(page, category_names[kind, category])
        try:
            old_card.wait_for_element_state('hidden', timeout=18000)
        except BrowserTimeout:
            raise OperationFailed('补充类目后没有生成新卡片') from None
        wait_for_cards(page)
    confirm = page.get_by_role('button', name='确认入账', exact=True)
    if confirm.count() != len(entries):
        raise OperationFailed('待确认卡片数与场景笔数不符或仍需补充字段')
    for index in range(1, len(entries) + 1):
        confirm.first.click()
        try:
            wait_for_receipt(page, index, 10000)
        except BrowserTimeout:
            raise OperationFailed('确认后未见已入账提示') from None


def receipt_rows(queryset):
    return [{'pk': bill.pk, 'created_at': bill.created_at.isoformat(), 'record_type': bill.record_type,
             'amount': str(bill.amount), 'bill_type': bill.bill_type, 'category': bill.category,
             'trade_date': bill.trade_time.date().isoformat()}
            for bill in queryset.order_by('pk')]


def verify_operation(row, entries, today, clock):
    receipts = clock['stops'] if clock else []
    bills = row['bills']
    side = row['side']
    if len(receipts) != len(bills) or (row['ok'] and len(bills) != len(entries)):
        raise StopRun(f"{side} 第 {row['case']} 句：成功提示数量与新增账单数量不一致")
    if side == 'ai' and [item['pk'] for item in receipts] != [bill['pk'] for bill in bills]:
        raise StopRun(f"AI 第 {row['case']} 句：页面编号与 DB 主键不一致")
    expected = {(Decimal(amount), kind, (today - timedelta(days=days_ago)).isoformat()): category
                for amount, kind, category, days_ago in entries}
    for bill in bills:
        key = (Decimal(bill['amount']), bill['bill_type'], bill['trade_date'])
        if key not in expected or bill['record_type'] != side:
            raise StopRun(f"{side} 第 {row['case']} 句：新增账单的金额、方向、日期或来源无法对应原句")
        bill['expected_category'] = expected.pop(key)
        if side == 'manual' and bill['category'] != bill['expected_category']:
            raise StopRun(f"手工第 {row['case']} 句：保存的类目与表单选择不一致")
    if row['ok']:
        if clock['start'] is None or not receipts or receipts[-1]['time'] <= clock['start']:
            raise StopRun(f"{side} 第 {row['case']} 句：缺少可对应的浏览器起止点")
        row['elapsed_ms'] = round(receipts[-1]['time'] - clock['start'], 3)


def bill_pks(user_id):
    return set(BillRecord.objects.filter(user_id=user_id).values_list('pk', flat=True))


def new_receipts(user_id, before):
    return receipt_rows(BillRecord.objects.filter(user_id=user_id).exclude(pk__in=before))


def category_names(user_id):
    return {(kind, code): name for kind, model in CATEGORY_MODELS.items()
            for code, name in model.objects.filter(user_id=user_id).values_list('code', 'name')}


def measure_operation(context, db_thread, user_id, side, case, text, entries, today,
                      names, rows, checkpoint, manual_product_desc=False):
    from playwright.sync_api import TimeoutError as BrowserTimeout

    before = db_thread.submit(bill_pks, user_id).result()
    page = context.new_page()
    row = {'side': side, 'case': case, 'input': text, 'ok': False, 'elapsed_ms': None,
           'bills': [], 'failure': None}
    clock = None
    try:
        path = '/bills/manual-entry/' if side == 'manual' else '/ai/'
        page.goto(BASE_URL + path, wait_until='domcontentloaded')
        arm(page, side, len(entries))
        if side == 'manual':
            record_manually(page, today, entries, product_desc=text if manual_product_desc else '')
        else:
            record_with_ai(page, text, entries, names)
        row['ok'] = True
    except OperationFailed as error:
        row['failure'] = str(error)
    except BrowserTimeout:
        row['failure'] = '浏览器操作超时，未获得全部成功提示'
    finally:
        try:
            # Query immediately after this operation, before the next browser action.
            row['bills'] = db_thread.submit(new_receipts, user_id, before).result()
            clock = read_clock(page)
            row['observed_success_count'] = len(clock['stops']) if clock else 0
            if side == 'ai':
                row['displayed_pks'] = [item['pk'] for item in clock['stops']] if clock else []
            verify_operation(row, entries, today, clock)
        except StopRun as error:
            row['ok'] = False
            row['failure'] = str(error)
            raise
        finally:
            rows.append(row)
            checkpoint()
            page.close()
    title = '手工' if side == 'manual' else 'AI'
    outcome = '成功' if row['ok'] else '失败'
    print(f"{title}第 {case:02d} 句：{outcome}，新增 {len(row['bills'])} 笔", flush=True)


def summarize(rows, halt):
    by_side = defaultdict(list)
    for row in rows:
        by_side[row['side']].append(row)
    result = {}
    for side in ('manual', 'ai'):
        current = by_side[side]
        timings = [row['elapsed_ms'] for row in current if row['ok'] and row['elapsed_ms'] is not None]
        result[side] = {'attempted': len(current), 'successful': len(timings),
                        'written': sum(len(row['bills']) for row in current),
                        'mean_ms': round(mean(timings), 3) if timings else None}
    manual, ai = result['manual'], result['ai']
    result['reduction_pct'] = (
        round(100 * (1 - ai['mean_ms'] / manual['mean_ms']), 3)
        if not halt and manual['mean_ms'] and ai['mean_ms'] is not None else None
    )
    reduction = result['reduction_pct']
    result['gate_met'] = (
        not halt
        and manual['attempted'] >= len(CASES)
        and ai['attempted'] >= len(CASES)
        and reduction is not None
        and reduction >= 50
    )
    return result


def dump_json(path, data, mode='w'):
    with path.open(mode, encoding='utf-8') as output:
        output.write(json.dumps(data, ensure_ascii=False, indent=2) + '\n')


def write_markdown(path, report):
    summary = report['summary']
    output = [
        '# SC-01 同口径浏览器操作计时（C-14）', '',
        f"运行日（账单业务时区）：{report['business_date']}。Playwright {report['playwright']}，"
        f"Chrome / Chromium {report.get('chromium', '未启动')}（headless，1366×768）。", '',
        '手工从首次聚焦金额字段计时至“记账成功”提示；AI 从首次粘贴计时至最后一张卡片的“已入账”提示。'
        '使用各页面的 `performance.timeOrigin + performance.now()`，跨手工表单跳转沿用同一时间轴。'
        '第 10 句两侧各保存两笔、各计一次。登录和进入表单在计时外。页面仅加载本地资源，真实模型由后端调用。'
        '手工必填的交易对象和支付方式用统一合成值；类目缺失时使用上述场景对应的默认类目。'
        '失败操作保留在表中，从均值排除，未重试。', '',
        '计时不含人类阅读、判断和核对，结论限于浏览器自动化流程操作时长。'
        '只在用户、浏览器、模型和本地环境一致时解读本次比较。', '',
        f"写入前备份 `{report['backup']['filename']}`，{report['backup']['bytes']} 字节，"
        f"SHA256 `{report['backup']['sha256']}`。", '',
    ]
    if report.get('manual_product_desc'):
        output.extend(['手工表单填写每句原文作为商品或业务说明，该字段的输入计入操作时长。', ''])
    if report.get('tag'):
        output.extend(['本报告是 C-15 自动化补充证据，SC-01 正式门禁需人工双侧同协议计时。', ''])
    for side, title in [('manual', '手工'), ('ai', 'AI')]:
        stat = summary[side]
        output.extend([
            f"{title}：成功 {stat['successful']}/{stat['attempted']} 次，新增 {stat['written']} 笔，"
            f"均值 {stat['mean_ms']} ms。", '',
        ])
    reduction = summary['reduction_pct']
    if reduction is not None:
        threshold = '自动化对照线 ≥50%' if report.get('tag') else '≥50% 门禁'
        output.extend([f"降幅 `1 − AI 均值 / 手工均值` = **{reduction}%**。"
                       f"{threshold}：**{'达到' if summary['gate_met'] else '未达到'}**。", ''])
    if report['halt']:
        output.extend([f"**停批**：{report['halt']}。", ''])
    output.extend(['|方式|序号|合成输入|ok|耗时 ms|新增 PK @ created_at|失败归因|',
                   '|-|-|-|-|-|-|-|'])
    for row in report['rows']:
        receipts = '<br>'.join(f"{bill['pk']} @ {bill['created_at']}" for bill in row['bills']) or '—'
        elapsed = row['elapsed_ms'] if row['elapsed_ms'] is not None else '—'
        output.append(f"|{row['side']}|{row['case']}|{row['input']}|{str(row['ok']).lower()}|"
                      f"{elapsed}|{receipts}|{row['failure'] or '—'}|")
    output.extend(['', f"库状态：`{report['before']}` → `{report['after']}`。"
                   f"原有 11 笔账单逐字段校验：{'一致' if report.get('original_bills_unchanged') else '待核对'}。"
                   f"合成用户已清理：{report.get('synthetic_removed')}。", '',
                   '账单编号仅指向本次已清理的合成记录；`created_at` 保留 Django 读取的原始值。'
                   '复核脚本 `scripts/sc01_browser_timing.py`。', ''])
    with path.open('x', encoding='utf-8') as report_file:
        report_file.write('\n'.join(output))


def measure(backup_path, local_output, browser_executable, *, tag=None, manual_product_desc=False):
    from playwright.sync_api import sync_playwright

    if not os.environ.get('LLM_API_KEY', '').strip():
        raise StopRun('进程缺少真实模型配置')
    proof = verify_backup(backup_path)
    baseline = db_counts()
    if baseline != EXPECTED_DB or get_user_model().objects.filter(username=USERNAME).exists():
        raise StopRun('数据库前置库状态与 C-14 协议不一致')
    before_digest = original_bill_digest()
    today = local_today()
    report = {'business_date': today.isoformat(), 'playwright': version('playwright'),
              'backup': proof, 'before': baseline, 'rows': [], 'halt': None,
              'scope': '浏览器自动化流程操作时长，不含人类阅读、判断和核对'}
    if tag:
        report['tag'] = tag
    if manual_product_desc:
        report['manual_product_desc'] = True
    user_id = None
    password = secrets.token_urlsafe(24)

    def checkpoint():
        dump_json(local_output, report)

    dump_json(local_output, report, mode='x')
    try:
        # Playwright's sync API owns an event loop on this thread.
        with ThreadPoolExecutor(max_workers=1) as db_thread, sync_playwright() as playwright:
            browser = playwright.chromium.launch(headless=True, executable_path=browser_executable)
            report['chromium'] = browser.version
            context = browser.new_context(viewport={'width': 1366, 'height': 768},
                                          permissions=['clipboard-read', 'clipboard-write'])
            context.route('**/*', lambda route: route.continue_()
                          if route.request.url.startswith(BASE_URL + '/') else route.abort())
            context.add_init_script(BROWSER_CLOCK)
            user_id = db_thread.submit(create_synthetic, password).result()
            report['default_categories'] = {'expense': 12, 'income': 7, 'neutral': 6}
            names = db_thread.submit(category_names, user_id).result()
            page = context.new_page()
            login(page, password)
            page.close()
            for side in ('manual', 'ai'):
                for index, (text, entries) in enumerate(CASES, 1):
                    if local_today() != today:
                        raise StopRun('计时跨越业务日期，日期无法统一勾稽')
                    measure_operation(context, db_thread, user_id, side, index, text, entries,
                                      today, names, report['rows'], checkpoint, manual_product_desc)
            db_thread.submit(connections.close_all).result()
            context.close()
            browser.close()
    except StopRun as error:
        report['halt'] = str(error)
    except Exception as error:
        # Keep exception details out of reports and stdout.
        report['halt'] = '测量基础设施异常：' + type(error).__name__
    finally:
        try:
            if user_id is not None:
                remove_synthetic(user_id)
            report['after'] = db_counts()
            report['synthetic_removed'] = not get_user_model().objects.filter(username=USERNAME).exists()
            report['original_bills_unchanged'] = original_bill_digest() == before_digest
            if report['after'] != baseline or not report['synthetic_removed'] or not report['original_bills_unchanged']:
                report['halt'] = '实库复原勾稽失败'
        except Exception as error:
            report['halt'] = '实库复原异常：' + type(error).__name__
        report.setdefault('after', None)
        report['summary'] = summarize(report['rows'], report['halt'])
        checkpoint()
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--backup-proof', required=True, type=Path)
    parser.add_argument('--chromium-executable', type=Path)
    parser.add_argument('--tag', help='报告标签，仅允许字母、数字、下划线和横线，默认 codex')
    parser.add_argument('--manual-product-desc', action='store_true', help='手工侧填写句子对应的商品或业务说明')
    options = parser.parse_args()
    if options.tag is not None and not re.fullmatch(r'[A-Za-z0-9_-]{1,40}', options.tag):
        parser.error('--tag 须为 1 至 40 个字母、数字、下划线或横线')
    stem = 't16_sc01_' + (options.tag or 'codex')
    local = ROOT / '.venv' / f'{stem}_checkpoint.json'
    target = ROOT / 'eval_reports' / stem
    if local.exists() or any(target.with_suffix(ext).exists() for ext in ('.md', '.json')):
        parser.error('计时报告或本地现场已存在，不覆盖已有测量')
    try:
        report = measure(options.backup_proof, local, options.chromium_executable,
                         tag=options.tag, manual_product_desc=options.manual_product_desc)
        dump_json(target.with_suffix('.json'), report, mode='x')
        write_markdown(target.with_suffix('.md'), report)
    except StopRun as error:
        parser.exit(2, f'{error}\n')
    except FileExistsError:
        parser.exit(2, '计时报告或本地现场已存在，不覆盖已有测量\n')
    print(json.dumps({'summary': report['summary'], 'after': report['after'],
                      'halt': report['halt']}, ensure_ascii=False), flush=True)
    return 2 if report['halt'] else 0


if __name__ == '__main__':
    raise SystemExit(main())
