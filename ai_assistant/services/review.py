from collections import defaultdict
from decimal import Decimal
from pathlib import Path

from django.conf import settings
from django.db.models import Count, Sum
from django.db.models.functions import TruncMonth

from ai_assistant.services import llm_client
from ai_assistant.services.extractor import local_today
from ai_assistant.services.query_tools import month_start, period_qs
from bills.selectors import expense_qs, income_qs
from bills.services.default_categories import CATEGORY_MODELS


ZERO = Decimal('0.00')
SCOPE = '仅统计本人已确认的收入和支出，排除中性、已删除及待复核账单。'
EXPLANATIONS = {
    'anomaly': [
        '部分支出类目达到异常阈值，可以查看账单核对支出变化。',
        '建议先查看达到阈值的类目，核对本月与历史支出的差异。',
    ],
    'normal': [
        '可比较的支出类目均低于异常阈值。',
        '可以结合类目占比与上月对比，回顾本月的收支结构。',
    ],
    'insufficient': [
        '缺少可比较的历史支出，积累更多账单后可再比较。',
        '当前账单可以用来回顾收支结构，历史基线仍需更多记录。',
    ],
}
PROMPT = Path(__file__).resolve().parent.parent / 'prompts' / 'review.txt'


def percent(value, base):
    return value * 100 / base if base > ZERO else None


def category_rows(user, kind, queryset, months, threshold):
    names = dict(CATEGORY_MODELS[kind].objects.filter(user=user).values_list('code', 'name'))
    monthly = defaultdict(dict)
    rows = (period_qs(queryset, (months[-3], months[1])).order_by()
            .annotate(month=TruncMonth('trade_time')).values('month', 'category')
            .annotate(amount=Sum('amount'), count=Count('pk')))
    for row in rows:
        monthly[row['month'].date()][row['category']] = (row['amount'], row['count'])
    current, previous = monthly[months[0]], monthly[months[-1]]
    current_total = sum((amount for amount, _ in current.values()), ZERO)
    previous_total = sum((amount for amount, _ in previous.values()), ZERO)
    categories = []
    for code in current.keys() | previous.keys():
        amount, count = current.get(code, (ZERO, 0))
        prior = previous.get(code, (ZERO, 0))[0]
        row = dict(code=code, name=names.get(code, code), amount=amount, count=count,
                   share=percent(amount, current_total), previous=prior,
                   change=amount - prior, mom=percent(amount - prior, prior))
        if kind == 'expense' and count:
            history = sum((monthly[months[offset]].get(code, (ZERO, 0))[0]
                           for offset in (-3, -2, -1)), ZERO)
            row.update(average=history / 3, multiple=amount * 3 / history if history > ZERO else None,
                       anomaly=history > ZERO and amount * 3 >= history * threshold)
        categories.append(row)
    categories.sort(key=lambda row: (-row['amount'], row['code']))
    return dict(current=current_total, previous=previous_total, change=current_total - previous_total,
                mom=percent(current_total - previous_total, previous_total), categories=categories,
                has_history=any(monthly[months[offset]] for offset in (-3, -2, -1)))


def monthly_review(user, today=None):
    today = today or local_today()
    months = {offset: month_start(today, offset) for offset in range(-3, 2)}
    threshold = Decimal(str(settings.AI_REVIEW_ANOMALY_MULTIPLIER))
    income = category_rows(user, 'income', income_qs(user), months, threshold)
    expense = category_rows(user, 'expense', expense_qs(user), months, threshold)
    anomalies = [row for row in expense['categories'] if row.get('anomaly')]
    insufficient = [row for row in expense['categories'] if row['count'] and row['multiple'] is None]
    comparable = any(row.get('multiple') is not None for row in expense['categories'])
    if anomalies:
        status = 'anomaly'
    elif comparable or (not insufficient and expense['has_history']):
        status = 'normal'
    else:
        status = 'insufficient'
    return dict(month=months[0], income=income, expense=expense,
                balance=income['current'] - expense['current'], threshold=threshold,
                anomalies=anomalies, insufficient=insufficient, comparable=comparable,
                status=status, scope=SCOPE, can_explain=bool(income['current'] or expense['current']))


def explain_review(review, *, accounting=None):
    if not review['can_explain']:
        return {}
    status = review['status']
    schema = dict(type='object', required=['explanation'], additionalProperties=False,
                  properties={'explanation': {'enum': EXPLANATIONS[status]}})
    # Only the derived status leaves the application. The schema restricts the
    # model to explanations that cannot add facts, amounts, or investment advice.
    prompt = PROMPT.read_text(encoding='utf-8') + '\n复盘状态：' + status
    try:
        with llm_client.action_deadline():
            return llm_client.chat_json(prompt, schema, accounting=accounting, max_tokens=128)
    except llm_client.LLMUnavailable:
        return {'explanation_unavailable': True}
