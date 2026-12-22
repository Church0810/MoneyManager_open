"""Server-calculated facts for the financial suggestions workspace."""
import re
from hashlib import sha256
from datetime import date, timedelta
from decimal import Decimal

from django.conf import settings
from django.db.models import Count, Sum

from ai_assistant.services import llm_client
from ai_assistant.services.extractor import local_today
from ai_assistant.services.query_tools import month_start
from bills.models import ExpenseCategory, IncomeCategory
from bills.selectors import confirmed_bills, expense_qs, income_qs
from budget.models import Budget

SNAPSHOT = 'suggestions_workspace_v1'
SCOPE = '仅统计本人已确认的收入和支出，排除中性、软删除和待复核账单。结余＝收入－支出。'
MAX_EXPENSE = 'max_expense'
RANKING = 'expense_ranking'
CATEGORY = 'expense_category_total'
COMPARISON = 'expense_comparison'
INCOME = 'income_total'
BALANCE = 'balance_total'
BUDGET_REMAINING = 'budget_remaining'
EXPENSE_ANSWERS = {RANKING, CATEGORY, COMPARISON}
TOTAL_ANSWERS = {INCOME, BALANCE}
EXPENSE_SCOPE = '仅统计本人已确认的支出，排除中性、软删除和待复核账单。'
PRESETS = {
    'checkup': ('财务体检', '帮我看看这段时间的收支和预算。'),
    BALANCE: ('本月收支', '本月收支各是多少？'),
    INCOME: ('本月收入', '这个月收入多少？'),
    BUDGET_REMAINING: ('预算还剩多少', '这个月还剩多少？'),
    'budget': ('预算诊断', '哪些预算快用完了？'),
    'anomaly': ('异常排查', '这段时间有没有异常支出？'),
    MAX_EXPENSE: ('本月最大单笔支出', '这个月支出最大金额是多少？'),
    RANKING: ('支出类目排行', '这段时间哪些类目花得最多？'),
    COMPARISON: ('支出对比', '这段时间支出比上期多吗？'),
}
QUESTION_RANGES = {'本月': 'this_month', '这个月': 'this_month', '上个月': 'last_month',
                   '上月': 'last_month', '本周': 'this_week', '这周': 'this_week',
                   '今天': 'today', '昨天': 'yesterday', '近三个月': 'recent_three', '这段时间': None}
RANGE_PREFIX = re.compile(r'^(' + '|'.join(QUESTION_RANGES) + r')(?:的)?[，,：:]?\s*')
INLINE_RANGE = re.compile('|'.join(key for key, value in QUESTION_RANGES.items() if value))
RANKING_QUESTION = re.compile(
    r'(?:(?:哪个|哪些|哪一类)(?:类目|分类)?(?:花得最多|支出最多)|(?:累计)?支出最多的(?:类目|分类)(?:是什么|是哪个)?|花钱最多的是哪[个一]类|支出(?:类目|分类)?排[行名])'
)
COMPARISON_QUESTION = re.compile(
    r'(?:支出(?:比|和|跟|较)(?:上期|上月|上个月)(?:多吗|少吗|多了多少|少了多少|相比如何|相比有什么变化|怎么样|有什么变化)|支出对比)'
)
CATEGORY_QUESTION = re.compile(
    r'(?P<category>[^，,。！？?]{1,60}?)(?:一共|总共)?(?:花了|花费了?|的?支出(?:是)?)(?:多少(?:钱)?|几笔)'
)
CATEGORY_ALIASES = {'餐饮': 'food', '交通': 'transport'}
MAX_EXPENSE_QUESTION = re.compile(
    r'(?:的|我)?'
    r'(?:支出(?:最大|最高)(?:的)?金额|(?:最大|最高)(?:的)?(?:一笔|单笔)?支出|(?:一笔|单笔)(?:最大|最高)(?:的)?支出|支出(?:最大|最高)(?:的)?(?:一笔|单笔)|花得最多的一笔)'
    r'(?:是多少|有多少|多少钱|多少|是哪一笔|是哪笔)?[?？。！!]*'
)
RANGES = {'this_month': '本月', 'last_month': '上月', 'today': '今天', 'yesterday': '昨天',
          'this_week': '本周', 'recent_three': '近三个月', 'custom': '自定义日期'}
FOCUS = {
    'balance': '先从金额较大的交易入手，确认哪些会在下个周期重复发生。',
    'budget': '先核对预算对应类目和周期，再决定是否调整接下来的开支。',
    'anomaly': '先核对是否有一次性支出，再判断这项变化是否会持续。',
}
ZERO = Decimal('0.00')
INCOME_QUESTION = re.compile(r'(?:我(?:的)?)?(?:一共|总共)?(?:收入|进账)(?:总额|一共|总共|是|有|了)*(?:多少(?:钱)?|几笔)')
BALANCE_QUESTION = re.compile(r'(?:我(?:的)?)?(?:收支(?:各|分别)?(?:是)?多少|结余(?:是)?多少)')
REMAINING_QUESTION = re.compile(r'(?P<label>[^，,。！？?]{0,60}?)(?:预算)?(?:还剩|剩余|还能花)(?:多少(?:钱)?)')
ISO_RANGE = re.compile(r'(\d{4}-\d{2}-\d{2})\s*(?:至|到|~|～)\s*(\d{4}-\d{2}-\d{2})')
CALENDAR_MONTH = re.compile(r'(\d{4})年(\d{1,2})月')
ISO_DAY = re.compile(r'\d{4}-\d{2}-\d{2}')
UNSUPPORTED = '当前不支持这个问题。可以问本人收支、最大单笔、类目排行、类目支出、两期对比或预算余额。'
UNCLEAR = '条件不清楚：'
ADDITIONAL_FILTER = re.compile(
    r'\d|(?:超过|低于|高于|大于|小于|不超过|不到|不含|排除|除了|以上|以下|备注含|商户为|交易对方为)'
    r'|[一二两三四五六七八九十百千万]+(?:块钱?|元)'
)


def money(amount):
    return f'¥{amount:,.2f}' if amount >= ZERO else f'−¥{-amount:,.2f}'


def period_for(selection, data, today):
    if selection == 'today':
        return today, today
    if selection == 'yesterday':
        return today - timedelta(days=1), today - timedelta(days=1)
    if selection == 'this_week':
        return today - timedelta(days=today.weekday()), today
    if selection == 'this_month':
        return month_start(today), today
    if selection == 'last_month':
        return month_start(today, -1), month_start(today) - timedelta(days=1)
    if selection == 'recent_three':
        return month_start(today, -2), today
    if selection == 'custom':
        try:
            start, end = (date.fromisoformat(data.get(key, '')) for key in ('start_date', 'end_date'))
        except (TypeError, ValueError):
            raise ValueError('请填写有效的开始和结束日期。') from None
        if not date(1900, 1, 1) <= start <= end <= today:
            raise ValueError('请确认开始日期不晚于结束日期，且结束日期不晚于今天。')
        return start, end
    raise ValueError('请选择有效的统计范围。')


def date_filter(qs, start, end):
    return qs.filter(trade_time__date__range=(start, end))


def categories(user):
    return (dict(IncomeCategory.objects.filter(user=user).order_by('id').values_list('code', 'name')),
            dict(ExpenseCategory.objects.filter(user=user).order_by('id').values_list('code', 'name')))


def question_range(question):
    question = re.sub(r'^(?:请问|帮我查一下)[，,：:\s]*', '', question.strip())
    # A comparison mentions its reference period too; keep that part of the question intact.
    query = re.split(r'(?:比|跟|较|和)(?=(?:上期|上月|上个月))', question, maxsplit=1)[0]
    for pattern in (ISO_RANGE, CALENDAR_MONTH, ISO_DAY):
        match = pattern.search(query)
        if not match:
            continue
        if pattern is ISO_RANGE:
            bounds = match.groups()
        elif pattern is CALENDAR_MONTH:
            try:
                start = date(int(match[1]), int(match[2]), 1)
                end = month_start(start, 1) - timedelta(days=1)
            except ValueError:
                raise ValueError(UNCLEAR + '请输入有效的年月。') from None
            bounds = start.isoformat(), end.isoformat()
        else:
            bounds = (match[0], match[0])
        return 'custom', (question[:match.start()] + question[match.end():]).strip(' 的，,：:'), bounds
    prefix = RANGE_PREFIX.match(query)
    match = prefix or INLINE_RANGE.search(query)
    if match:
        period = QUESTION_RANGES[prefix[1] if prefix else match[0]]
        after = question[match.end():].lstrip(' 的，,：:')
        return period, question[:match.start()] + after, None
    # Don't guess today for an explicitly stated date we cannot parse.
    if re.search(r'去年|今年|上周|前天|\d+月|\d{4}[/-]|近[一二两四五六七八九十0-9]+(?:天|周|个月)', query):
        raise ValueError(UNCLEAR + '无法确定问题中的日期，请改用筛选区或输入明确的起止日期。')
    return None, question, None


def question_parts(question):
    period, text, _ = question_range(question)
    return period, text.rstrip('？?。！!').strip()


def topic_for(question, selected):
    # Reuse the same safety rules as /ai/ask before sending any text to a model.
    from ai_assistant.services.intent import refusal
    if any(word in question for word in ('投资', '理财', '基金', '股票', '荐股', '炒股', '买股', '虚拟币')):
        raise ValueError('财务建议只分析你的记账和预算记录，不提供投资或理财建议。')
    if reason := refusal(question):
        raise ValueError(reason)
    if selected in PRESETS and question == PRESETS[selected][1]:
        return selected
    _, text = question_parts(question)
    if MAX_EXPENSE_QUESTION.fullmatch(text):
        return MAX_EXPENSE
    if RANKING_QUESTION.fullmatch(text):
        return RANKING
    if COMPARISON_QUESTION.fullmatch(text):
        return COMPARISON
    if INCOME_QUESTION.fullmatch(text):
        return INCOME
    if BALANCE_QUESTION.fullmatch(text):
        return BALANCE
    if REMAINING_QUESTION.fullmatch(text):
        return 'budget' if text in ('预算还剩多少', '预算还剩多少钱') else BUDGET_REMAINING
    category = CATEGORY_QUESTION.fullmatch(text)
    if category and category['category'].strip() not in ('我', '我的', '总', '总计', '累计', '一共', '总共', '全部'):
        return CATEGORY
    if re.search(r'异常支出|支出.{0,8}异常|异常排查|支出.{0,8}(?:反常|激增|突增)', text):
        return 'anomaly'
    if '预算' in text and any(word in text for word in ('诊断', '快用完', '超支', '预警', '使用情况')):
        return 'budget'
    if re.fullmatch(r'(?:我(?:的)?)?(?:支出(?:总额|一共|总共)?(?:是|有)?多少(?:钱)?|(?:一共|总共)?花了多少(?:钱)?)', text):
        return 'checkup'
    if re.search(r'收支|财务体检|财务简报', text):
        return 'checkup'
    if text in ('多少', '还剩', '看一下', '查一下', '') or re.fullmatch(r'(?:看|查)?(?:预算|收入|支出)', text):
        raise ValueError(UNCLEAR + '请说明要查询的指标，例如“本月收入多少？”。')
    return None


def selected_period(data, today, question=''):
    if data.get('_bounds'):
        return data.get('time_range', 'custom'), *data['_bounds']
    period, _, bounds = question_range(question)
    if bounds:
        data = dict(data, start_date=bounds[0], end_date=bounds[1])
    selection = period or data.get('time_range', 'this_month')
    return selection, *period_for(selection, data, today)


def category_code(names, label):
    labels = [label, label.removesuffix('类')]
    matches = [code for code, name in names.items() if name in labels]
    if not matches and CATEGORY_ALIASES.get(labels[-1]) in names:
        matches.append(CATEGORY_ALIASES[labels[-1]])
    if len(matches) != 1:
        raise ValueError(UNCLEAR + '未能确定一个支出类目，请使用筛选区中显示的完整类目名称。')
    return matches[0]


def largest_expense_report(user, data, today, question):
    selection, start, end = selected_period(data, today, question)
    bill = (date_filter(expense_qs(user), start, end)
            .order_by('-amount', '-trade_time', '-pk')
            .values('pk', 'amount', 'trade_time__date', 'category').first())
    findings, notes, bill_ids = [], [], []
    if bill:
        name = (ExpenseCategory.objects.filter(user=user, code=bill['category'])
                .values_list('name', flat=True).first())
        finding = dict(kind=MAX_EXPENSE, title=PRESETS[MAX_EXPENSE][0], amount=money(bill['amount']),
                       date=bill['trade_time__date'].isoformat(), category=name or '未分类')
        finding['evidence'] = '{amount} · {date} · {category}'.format(**finding)
        findings.append(finding)
        bill_ids.append(bill['pk'])
    else:
        notes.append('本月暂无支出记录。' if selection == 'this_month' else '所选范围暂无支出记录。')
    return dict(kind=SNAPSHOT, title=PRESETS[MAX_EXPENSE][0], topic=MAX_EXPENSE,
                scope=EXPENSE_SCOPE,
                start=start.isoformat(), end=end.isoformat(), count=len(bill_ids),
                filters=dict(time_range=selection, income_category='', expense_category='', budget_period=''),
                summary=(f'最大单笔支出为 {findings[0]["amount"]}。' if bill else ''),
                expense_label='全部支出类目', findings=findings, notes=notes), bill_ids


def prior_expense_period(selection, start, end):
    previous_end = start - timedelta(days=1)
    if selection in ('this_month', 'last_month'):
        previous_start = previous_end.replace(day=1)
        if end + timedelta(days=1) != month_start(start, 1):
            previous_end = min(previous_end, previous_start + (end - start))
        return previous_start, previous_end
    return previous_end - (end - start), previous_end


def expense_amounts(rows):
    summary = rows.aggregate(total=Sum('amount'), count=Count('pk'))
    return summary['total'] or ZERO, summary['count']


def expense_answer(user, data, today, question, topic):
    period, text = question_parts(question)
    if topic == COMPARISON and not data.get('_bounds') and any(word in text for word in ('上月', '上个月')):
        if period not in (None, 'this_month'):
            raise ValueError(UNCLEAR + '请用“本月支出比上月多吗”比较本月和上月，其他范围可问“这段时间支出比上期多吗”。')
        period = 'this_month'
    selection, start, end = selected_period(data, today, question)
    if topic == COMPARISON and period == 'this_month' and not data.get('_bounds'):
        selection = period
        start, end = period_for(selection, data, today)
    expenses = expense_qs(user)
    names = dict(ExpenseCategory.objects.filter(user=user).values_list('code', 'name'))
    code = ''
    if topic == CATEGORY:
        match = CATEGORY_QUESTION.fullmatch(text)
        code = data.get('_category_code') or category_code(names, match['category'].strip())
    elif topic == COMPARISON:
        code = data.get('expense_category', '')
    if code and code not in names and not data.get('_bounds'):
        raise ValueError(UNCLEAR + '请选择有效的支出类目。')
    if code:
        expenses = expenses.filter(category=code)
    label = names.get(code, data.get('_expense_label') or '原支出类目') if code else '全部支出类目'
    current = date_filter(expenses, start, end)
    amount, count = expense_amounts(current)
    bill_ids = list(current.order_by('pk').values_list('pk', flat=True))
    findings, notes = [], []
    title = '指定类目支出' if topic == CATEGORY else PRESETS[topic][0]
    result = dict(kind=SNAPSHOT, title=title, topic=topic, scope=EXPENSE_SCOPE,
                  start=start.isoformat(), end=end.isoformat(), expense_label=label,
                  filters=dict(time_range=selection, income_category='', expense_category=code, budget_period=''),
                  findings=findings, notes=notes, amount=money(amount), current_count=count)
    if topic == RANKING and count:
        rows = (current.values('category').annotate(total=Sum('amount'), count=Count('pk'))
                .order_by('-total', 'category'))
        for position, row in enumerate(rows, 1):
            name = names.get(row['category'], '未分类')
            total, size = money(row['total']), row['count']
            findings.append(dict(kind=topic, title=f'{position}. {name}', evidence=f'{total} · {size} 笔',
                                 code=row['category'], label=name, amount=total, count=size,
                                 share=f'{row["total"] / amount:.1%}' if amount else '—'))
            if position == 1:
                result.update(summary=f'本期花费最多的类目：{name}。', top=findings[0])
    elif topic == CATEGORY and count:
        result['summary'] = f'{label}本期共支出 {money(amount)}，共 {count} 笔。'
    elif topic == COMPARISON:
        prior_start, prior_end = data.get('_prior') or prior_expense_period(selection, start, end)
        prior = date_filter(expenses, prior_start, prior_end)
        prior_amount, prior_count = expense_amounts(prior)
        bill_ids.extend(prior.order_by('pk').values_list('pk', flat=True))
        change = amount - prior_amount
        if not (count or prior_count):
            summary = '本期与上期都没有符合口径的支出记录。'
        elif change == ZERO:
            summary = '两期支出金额相同。'
        else:
            direction = '多' if change > ZERO else '少'
            summary = f'本期比上期{direction}支出 {money(abs(change))}。'
        rate = f'{abs(change / prior_amount):.1%}' if prior_amount else ''
        result.update(prior_start=prior_start.isoformat(), prior_end=prior_end.isoformat(),
                      prior_amount=money(prior_amount), prior_count=prior_count, summary=summary, rate=rate)
        if not prior_amount and (count or prior_count):
            notes.append('上期支出为 ¥0.00，不计算变化百分比。')
    else:
        notes.append('所选范围没有符合口径的支出记录。')
    result['count'] = len(bill_ids)
    return result, bill_ids


def explained(report, ids, data):
    if data.get('_explanation') and report.get('summary'):
        report['explanation'] = data['_explanation']
    return report, ids


def _analyze(user, data, today):
    question = data.get('question', '').strip()
    if not question or len(question) > 300:
        raise ValueError('请输入 1 至 300 字的财务问题，或选择快捷主题。')
    if not data.get('_intent'):
        # A parsed date is valid; an extra value or condition must not silently become a total.
        _, text = question_parts(question)
        if ADDITIONAL_FILTER.search(text):
            raise ValueError(UNCLEAR + '暂不支持问题中的额外筛选条件。请按日期和类目查询。')
    topic = data.get('_intent') or topic_for(question, data.get('topic'))
    if topic is None:
        topic, data = interpret(user, question, data)
    if topic in EXPENSE_ANSWERS | {MAX_EXPENSE}:
        report, ids = (largest_expense_report(user, data, today, question) if topic == MAX_EXPENSE
                       else expense_answer(user, data, today, question, topic))
        return explained(report, ids, data)
    _, text = question_parts(question)
    if topic == BUDGET_REMAINING or (topic == 'budget' and REMAINING_QUESTION.fullmatch(text)):
        report, ids = budget_remaining(user, data, today, question)
        return explained(report, ids, data)
    time_range, start, end = selected_period(data, today, question)
    income_names, expense_names = categories(user)
    income_code, expense_code = data.get('income_category', ''), data.get('expense_category', '')
    budget_period = data.get('budget_period', '')
    if ((income_code and income_code not in income_names)
            or (expense_code and expense_code not in expense_names)
            or (budget_period and budget_period not in dict(Budget.PERIOD_CHOICES))):
        raise ValueError('请选择有效的分类或预算周期。')
    incomes = date_filter(income_qs(user), start, end)
    expenses = date_filter(expense_qs(user), start, end)
    if topic == INCOME:
        expense_code = ''
    if income_code:
        incomes = incomes.filter(category=income_code)
    if expense_code:
        expenses = expenses.filter(category=expense_code)
    income = incomes.aggregate(total=Sum('amount'), count=Count('pk'))
    expense = expenses.aggregate(total=Sum('amount'), count=Count('pk'))
    received, spent = income['total'] or ZERO, expense['total'] or ZERO
    count = income['count'] + (expense['count'] if topic != INCOME else 0)
    bill_ids = list(incomes.order_by('pk').values_list('pk', flat=True))
    if topic != INCOME:
        bill_ids += list(expenses.order_by('pk').values_list('pk', flat=True))
    result = dict(kind=SNAPSHOT, title=f'{start.month} 月{PRESETS[topic][0]}' if (start.year, start.month) == (end.year, end.month) else PRESETS[topic][0],
                  topic=topic, scope=SCOPE, start=start.isoformat(), end=end.isoformat(),
                  filters=dict(time_range=time_range, income_category=income_code, expense_category=expense_code, budget_period=budget_period),
                  income_label=income_names.get(income_code, '全部收入类目'),
                  expense_label=expense_names.get(expense_code, '全部支出类目'),
                  budget_label=dict(Budget.PERIOD_CHOICES).get(budget_period, '全部预算周期'),
                  count=count, income=money(received), expense=money(spent), balance=money(received - spent), deficit=spent > received,
                  findings=[], notes=[], income_count=income['count'], expense_count=expense['count'])
    if topic == INCOME:
        result.update(scope='仅统计本人已确认的收入，排除中性、软删除和待复核账单。', expense_label='',
                      summary=f'本期收入 {money(received)}，共 {count} 笔。' if count else '',
                      notes=[] if count else ['所选范围没有符合口径的收入记录。'])
        return explained(result, bill_ids, data)
    if count:
        result['summary'] = f'本期收入 {money(received)}，支出 {money(spent)}，结余 {money(received - spent)}。'
    if topic == BALANCE:
        if not count:
            result['notes'].append('所选范围没有符合口径的收支账单。')
        return explained(result, bill_ids, data)
    findings = result['findings']
    if not count:
        result['notes'].append('所选范围没有符合口径的收支账单，暂时无法给出建议。可以调整筛选或先记一笔。')
        return result, bill_ids

    if topic in {'checkup', 'budget'}:
        budget_rows, has_budget = budget_findings(user, start, end, expense_code, budget_period)
        findings.extend(budget_rows)
        if not has_budget:
            result['notes'].append('所选范围没有匹配的预算，暂时无法判断预算使用情况。')
        elif not budget_rows:
            result['notes'].append('匹配的预算使用率均未达到 80%。')
    if topic == 'anomaly':
        rows, note = anomaly_findings(user, expenses, start, end)
        findings.extend(rows)
        if note:
            result['notes'].append(note)
    if topic == 'checkup':
        balance = received - spent
        title = f'本期支出比收入多 {money(-balance)}' if balance < ZERO else f'本期结余 {money(balance)}'
        findings.append(dict(kind='balance', title=title, evidence=f'收入 {money(received)} − 支出 {money(spent)}',
                             advice='打开关联账单，核对金额较大的收支和可能重复发生的开销。'))
    apply_explanation(result)
    return result, bill_ids


def scoped_budgets(user, start, end, code, period):
    budgets = Budget.objects.filter(user=user, category__user=user, amount__gt=0,
                                    start_date__lte=end, end_date__gte=start).select_related('category')
    if code:
        budgets = budgets.filter(category__code=code)
    if period:
        budgets = budgets.filter(period=period)
    return budgets


def budget_findings(user, start, end, code, period):
    rows = []
    has_budget = False
    for budget in scoped_budgets(user, start, end, code, period):
        has_budget = True
        through = min(budget.end_date, end)
        used = date_filter(expense_qs(user).filter(category=budget.category.code), budget.start_date, through).aggregate(total=Sum('amount'))['total'] or ZERO
        if used * 100 < budget.amount * 80:
            continue
        percent = used * 100 / budget.amount
        remainder = budget.amount - used
        advice = (f'已超出 {money(-remainder)}，可先核对对应预算账单。' if remainder < ZERO
                  else f'还可使用 {money(remainder)}，可先核对对应预算账单。')
        row = dict(kind='budget', title=f'{budget.name}已用 {percent:.1f}%', budget_id=budget.pk,
                   bar=min(100, int(percent)), advice=advice, code=budget.category.code,
                   budget_amount=money(budget.amount), budget_end=budget.end_date.isoformat(),
                   start=budget.start_date.isoformat(), end=through.isoformat(),
                   evidence=f'支出 {money(used)} / 预算 {money(budget.amount)} · {budget.start_date:%Y-%m-%d} 至 {through:%Y-%m-%d}')
        rows.append((percent, budget.pk, row))
    rows.sort(key=lambda item: (-item[0], item[1]))
    return [row for _, _, row in rows[:3]], has_budget


def anomaly_findings(user, expenses, start, end):
    if start != month_start(start) or end != month_start(start, 1) - timedelta(days=1):
        return [], '异常排查按完整自然月比较；请选择「上月」或一个完整的历史月份。'
    history = date_filter(expense_qs(user), month_start(start, -3), start - timedelta(days=1))
    totals = {row['category']: row['total'] for row in history.order_by().values('category').annotate(total=Sum('amount'))}
    names = dict(ExpenseCategory.objects.filter(user=user).values_list('code', 'name'))
    threshold = Decimal(str(settings.AI_REVIEW_ANOMALY_MULTIPLIER))
    rows, missing = [], False
    for row in expenses.values('category').annotate(total=Sum('amount')).order_by('-total', 'category'):
        code, amount = row['category'], row['total']
        baseline = totals.get(code) or ZERO
        if baseline <= ZERO:
            missing = True
        elif amount * 3 >= baseline * threshold:
            rows.append(dict(kind='anomaly', code=code, title=f'{names.get(code, code) or "未分类"}支出偏高',
                             evidence=f'本期 {money(amount)} / 前 3 个月月均 {money(baseline / 3)} · {amount * 3 / baseline:.2f} 倍',
                             advice='查看本次报告关联账单，核对该类目是否包含一次性大额支出。'))
    note = '部分支出类目缺少可比较的历史数据，暂不判定这些类目是否异常。' if missing else ''
    if not rows and not note:
        note = '本期可比较的支出类目未发现异常。' if expenses.exists() else '所选范围没有支出账单，暂不判定异常。'
    return rows[:3], note


def apply_explanation(result):
    kinds = list(dict.fromkeys(row['kind'] for row in result['findings']))
    if not kinds:
        return
    if not settings.LLM_API_KEY:
        result['notes'].append('AI 解读暂不可用，建议依据账单和预算规则生成。')
        return
    schema = dict(type='object', required=['focus'], additionalProperties=False,
                  properties={'focus': {'enum': kinds}})
    # The model only chooses a focus. Questions, amounts and records never leave the workspace.
    try:
        with llm_client.action_deadline():
            answer = llm_client.chat_json('为记账报告选择一个优先关注点，仅返回 JSON。主题：'
                                          + result['topic'] + '；可选：' + '、'.join(kinds), schema, max_tokens=80)
        result['explanation'] = FOCUS[answer['focus']]
    except llm_client.LLMUnavailable:
        result['notes'].append('AI 解读暂不可用，建议依据账单和预算规则生成。')


# The model can select a supported query, never write query parameters such as SQL or amounts.
MODEL_TOPICS = [INCOME, BALANCE, MAX_EXPENSE, RANKING, CATEGORY, COMPARISON, BUDGET_REMAINING]


def interpret(user, question, data):
    if not settings.LLM_API_KEY or not re.search(r'账单|花|收入|进账|预算|支出|开销|消费|收支|结余', question):
        raise ValueError(UNSUPPORTED)
    _, text = question_parts(question)
    # Do not forward amounts, record content, names or other free text. Only extract
    # vocabulary that describes an operation, plus placeholders for known categories.
    names = categories(user)[1]
    labels = {name: code for code, name in names.items()}
    labels.update({name: code for name, code in CATEGORY_ALIASES.items() if code in names})
    candidates = {code for label, code in labels.items() if label and label in text}
    if len(candidates) > 1:
        raise ValueError(UNCLEAR + '请一次指定一个支出类目。')
    for label in sorted(labels, key=len, reverse=True):
        if label:
            text = text.replace(label, '【类目】')
    words = re.findall(r'【类目】|总共|一共|累计|单笔|一笔|最大|最高|最多|最贵|顶格|排行|排名|同期|上期|对比|预算|还剩|余额|支出|开销|消费|花费|花|收入|进账|收支|结余|多少|入账|赚|几笔', text)
    if not words:
        raise ValueError(UNSUPPORTED)
    explanations = {
        'scope': '这里按本次问题的时间范围查询，可以打开依据核对。',
        'compare': '两期金额分别按各自日期计算，可以切换查看账单。',
        'budget': '剩余额度按对应预算周期的支出计算，不同周期分开显示。',
    }
    schema = dict(type='object', additionalProperties=False, required=['intent'],
                  properties={'intent': {'enum': MODEL_TOPICS + ['unsupported']},
                              'explanation': {'enum': list(explanations)}})
    try:
        answer = llm_client.chat_json(
            '仅按以下意图词选择 JSON intent。收入 income_total，收支 balance_total，最大单笔 max_expense，'
            '类目排行 expense_ranking，指定类目 expense_category_total，两期比较 expense_comparison，'
            '预算余额 budget_remaining。信息不足返回 unsupported。可附中文解读模板编号 explanation：通用 scope、对比 compare、预算 budget。意图词：' + ' '.join(words),
            schema, max_tokens=80)
    except llm_client.LLMUnavailable:
        raise ValueError(UNSUPPORTED + ' 千问暂不可用，请试试快捷问题。') from None
    topic = answer['intent']
    if topic not in MODEL_TOPICS:
        raise ValueError(UNSUPPORTED)
    data = dict(data)
    if candidates and topic in (CATEGORY, COMPARISON, BUDGET_REMAINING):
        data['_category_code'] = data['expense_category'] = next(iter(candidates))
    if topic == CATEGORY and not data.get('_category_code'):
        raise ValueError(UNCLEAR + '请说明要查询的支出类目。')
    explanation = answer.get('explanation')
    if explanation == 'scope' or (topic, explanation) in ((COMPARISON, 'compare'), (BUDGET_REMAINING, 'budget')):
        data['_explanation'] = explanations[explanation]
    return topic, data


def budget_remaining(user, data, today, question):
    selection, start, end = selected_period(data, today, question)
    _, text = question_parts(question)
    match = REMAINING_QUESTION.fullmatch(text)
    label = match['label'].strip().removesuffix('的').strip() if match else ''
    label = label.removesuffix('预算').removesuffix('的').strip()
    names = categories(user)[1]
    code = data.get('_category_code') or (category_code(names, label) if label not in ('', '我', '我的', '全部', '一共') else data.get('expense_category', ''))
    period = data.get('budget_period', '')
    if (code and code not in names) or (period and period not in dict(Budget.PERIOD_CHOICES)):
        raise ValueError(UNCLEAR + '请选择有效的支出类目或预算周期。')
    rows, notes, ids = [], [], set()
    # A remaining balance uses the budget's own start date and the selected cutoff.
    for budget in scoped_budgets(user, start, end, code, period).order_by('start_date', 'pk'):
        through = min(budget.end_date, end)
        queryset = date_filter(expense_qs(user).filter(category=budget.category.code), budget.start_date, through)
        used, count = expense_amounts(queryset)
        remainder = budget.amount - used
        rows.append(dict(kind='budget', title=budget.name, budget_id=budget.pk, code=budget.category.code,
                         start=budget.start_date.isoformat(), end=through.isoformat(), count=count,
                         budget_amount=money(budget.amount), budget_end=budget.end_date.isoformat(),
                         amount=money(remainder), advice='',
                         bar=min(100, int(used * 100 / budget.amount)),
                         evidence=f'预算 {money(budget.amount)} − 支出 {money(used)} · {count} 笔 · {budget.start_date} 至 {through}'))
        ids.update(queryset.values_list('pk', flat=True))
    if not rows:
        notes.append('所选范围没有匹配的预算。')
    summary = ('预算剩余额度：' + rows[0]['amount'] + '。' if len(rows) == 1 else
               '找到多个预算，按各自周期展示剩余额度，不重复合计。' if rows else '')
    return dict(kind=SNAPSHOT, title='预算剩余额度', topic=BUDGET_REMAINING, scope=EXPENSE_SCOPE + ' 按预算自身周期累计至所选截止日。',
                start=start.isoformat(), end=end.isoformat(), filters=dict(time_range=selection, income_category='', expense_category=code, budget_period=period),
                expense_label=names.get(code, '全部支出类目'), findings=rows, notes=notes, summary=summary, count=len(ids)), sorted(ids)


def evidence_groups(report):
    def group(key, label, start=None, end=None, direction=None, code=None):
        item = dict(key=key, label=label, start=start or report['start'], end=end or report['end'], direction=direction)
        if code is not None:
            item['code'] = code
        return item

    topic, filters = report['topic'], report['filters']
    expense_code = filters.get('expense_category') or None
    income_code = filters.get('income_category') or None
    rows = report.get('findings', [])
    if topic == BUDGET_REMAINING:
        return [group(f'finding-{i}', row['title'], row['start'], row['end'], 'expense', row['code']) for i, row in enumerate(rows, 1)]
    if topic == COMPARISON:
        return [group('current', '本期', direction='expense', code=expense_code),
                group('previous', '上期', report['prior_start'], report['prior_end'], 'expense', expense_code),
                group('all', '两期全部', direction='expense', code=expense_code)]
    if topic == RANKING:
        return [group(f'finding-{i}', row.get('label', row['title']), direction='expense', code=row['code'])
                for i, row in enumerate(rows, 1) if 'code' in row] + [group('all', '全部支出', direction='expense')]
    if topic in (MAX_EXPENSE, CATEGORY):
        return [group('all', '关联支出', direction='expense', code=expense_code)]
    if topic == INCOME:
        return [group('income', '收入', direction='income', code=income_code)]
    groups = [group('all', '本期收支'), group('income', '收入', direction='income', code=income_code),
              group('expense', '支出', direction='expense', code=expense_code)]
    for i, row in enumerate(rows, 1):
        if row['kind'] == 'anomaly' and 'code' in row:
            groups.append(group(f'finding-{i}', row['title'], direction='expense', code=row['code']))
        if row['kind'] == 'budget' and 'start' in row:
            groups.append(group(f'finding-{i}', row['title'], row['start'], row['end'], 'expense', row['code']))
    return groups


def group_bills(user, report, group):
    scoped = confirmed_bills(user)
    if group['key'] == 'all' and report['topic'] == COMPARISON:
        return (date_filter(scoped, report['start'], report['end']) |
                date_filter(scoped, report['prior_start'], report['prior_end'])).filter(
                    bill_type='expense', **({'category': group['code']} if 'code' in group else {}))
    scoped = date_filter(scoped, group['start'], group['end'])
    if group['direction']:
        return scoped.filter(bill_type=group['direction'], **({'category': group['code']} if 'code' in group else {}))
    filters = report['filters']
    return (scoped.filter(bill_type='income', **({'category': filters['income_category']} if filters['income_category'] else {})) |
            scoped.filter(bill_type='expense', **({'category': filters['expense_category']} if filters['expense_category'] else {})))


def bill_signature(qs):
    digest = sha256()
    for value in qs.order_by('pk').values_list('pk', 'bill_type', 'category', 'amount', 'trade_time', 'updated_at', 'version').iterator():
        digest.update(repr(value).encode('utf-8'))
    return digest.hexdigest()


def analyze(user, data, today=None):
    today = today or local_today()
    with llm_client.action_deadline():
        report, ids = _analyze(user, data, today)
    # Per-finding IDs are needed when a budget started before the overall report.
    for group in evidence_groups(report):
        if group['key'].startswith('finding-') and (report['topic'] == BUDGET_REMAINING or
                 report['findings'][int(group['key'].split('-')[1]) - 1]['kind'] == 'budget'):
            row = report['findings'][int(group['key'].split('-')[1]) - 1]
            queryset = group_bills(user, report, group)
            row['bill_ids'] = list(queryset.order_by('pk').values_list('pk', flat=True))
            row['signature'] = bill_signature(queryset)
    report['followups'] = list(followup_actions(report).items())
    if data.get('_followup'):
        report['followup'] = True
    report['bill_signature'] = bill_signature(confirmed_bills(user).filter(pk__in=ids))
    return report, ids


def replay(item, action, today):
    report = item.query_snapshot
    topic = report['topic']
    data = dict(report['filters'], question=item.user_query, _intent=topic,
                start_date=report['start'], end_date=report['end'],
                _bounds=(date.fromisoformat(report['start']), date.fromisoformat(report['end'])),
                _category_code=report['filters'].get('expense_category', ''),
                _expense_label=report.get('expense_label'))
    if report.get('prior_start'):
        data['_prior'] = date.fromisoformat(report['prior_start']), date.fromisoformat(report['prior_end'])
    if action == 'refresh':
        return data
    data['_followup'] = True
    if action not in followup_actions(report):
        raise ValueError(UNCLEAR + '这份回答不支持该追问。')
    if action == 'last_month':
        data.pop('_prior', None)
        data.update(time_range='last_month', _bounds=period_for('last_month', {}, today), question='换成上月')
    elif action == 'food':
        if topic != COMPARISON:
            data.pop('_prior', None)
        data.update(_intent=COMPARISON if topic == COMPARISON else CATEGORY, expense_category='food',
                    _category_code='food', _expense_label='餐饮', question='只看餐饮')
    else:
        start, end = data['_bounds']
        # This shortcut explicitly compares matching day numbers of adjacent months.
        if start != month_start(start) or end >= month_start(start, 1):
            raise ValueError(UNCLEAR + '请先选择从月初开始的单月范围，再与上月同期比较。')
        prior_start = month_start(start, -1)
        data.update(_intent=COMPARISON, question='和上月同期比',
                    _prior=(prior_start, min(start - timedelta(days=1), prior_start + (end - start))))
    return data


def followup_actions(report):
    actions = {'last_month': '换成上月'}
    if report['topic'] in EXPENSE_ANSWERS | {BALANCE, MAX_EXPENSE, 'checkup'}:
        if not report['filters'].get('expense_category'):
            actions['food'] = '只看餐饮'
        start, end = map(date.fromisoformat, (report['start'], report['end']))
        if start == month_start(start) and end < month_start(start, 1):
            actions['compare'] = '和上月同期比'
    return actions
