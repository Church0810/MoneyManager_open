from decimal import Decimal

from django.conf import settings
from django.db.models import Sum
from django.db.models.functions import TruncMonth

from ai_assistant.services import llm_client
from ai_assistant.services.batch_cost import BatchCost
from ai_assistant.services.extractor import local_today
from ai_assistant.services.query_tools import month_start, period_qs
from ai_assistant.services.review import monthly_review
from bills.selectors import expense_qs


ZERO = Decimal('0.00')
SCOPE = '仅统计本人已确认的支出，排除中性、已删除及待复核账单。当月不纳入预测。'
EXPLANATIONS = {
    'normal': [
        '预测按历史月份的支出加权计算，可结合历史区间参考预算。',
        '预测依据卡片所列月份的实际支出，区间是历史最低和最高支出。',
    ],
    'insufficient': [
        '历史数据不足，当前没有下月支出预测或预算建议。',
        '记账历史未覆盖所需月份，可积累更多记录后再查看预测。',
    ],
    'anomaly': [
        '本月复盘发现异常支出。本月不在预测基线内，可先查看复盘核对相关账单。',
        '预测仍以完整历史月份为依据。可在复盘中核对本月达到异常阈值的支出。',
    ],
}


def spending_forecast(user, today=None):
    today = today or local_today()
    current_month = month_start(today)
    months = [month_start(today, offset) for offset in (-1, -2, -3)]
    expenses = expense_qs(user)
    covered = period_qs(expenses, (months[-1], current_month))
    # C-20 includes all times on the first day of the oldest baseline month.
    first = expenses.order_by('trade_time').values_list('trade_time', flat=True).first()
    result = dict(today=today, target_month=month_start(today, 1), scope=SCOPE,
                  months=[dict(month=month) for month in months], sufficient=False)
    if first is None or first.date() > months[-1]:
        return result

    monthly = dict(covered.order_by().annotate(month=TruncMonth('trade_time')).values('month')
                  .annotate(amount=Sum('amount')).values_list('month', 'amount'))
    amounts = {month.date(): amount for month, amount in monthly.items()}
    recent, middle, oldest = (Decimal(str(weight)) for weight in settings.AI_FORECAST_WEIGHTS)
    weights = (recent, middle, oldest)
    factor = Decimal(str(settings.AI_FORECAST_BUDGET_FACTOR))
    rows = [dict(month=month, amount=amounts.get(month, ZERO), weight=weight)
            for month, weight in zip(months, weights)]
    totals = [row['amount'] for row in rows]
    predicted = sum((row['amount'] * row['weight'] for row in rows), ZERO)
    return dict(result, sufficient=True, months=rows, forecast=predicted, low=min(totals),
                high=max(totals), budget=predicted * factor)


def interpretation_status(user, forecast):
    if not forecast['sufficient']:
        return 'insufficient'
    return 'anomaly' if monthly_review(user, today=forecast['today'])['anomalies'] else 'normal'


def explain_forecast(status, *, accounting=None):
    # As in monthly review, only a backend-derived state is sent. The model
    # chooses a vetted sentence and cannot return amounts, links or advice.
    schema = dict(type='object', required=['explanation'], additionalProperties=False,
                  properties={'explanation': {'enum': EXPLANATIONS[status]}})
    prompt = ('你是支出预测解说员。根据后端给定状态，从 JSON Schema 允许的句子中选择一条原样返回。'
              '不得估算金额、推测账单、添加链接或给出投资和理财建议。'
              '\n预测状态：' + status)
    try:
        with llm_client.action_deadline():
            return llm_client.chat_json(prompt, schema, accounting=accounting or BatchCost(), max_tokens=128)
    except llm_client.LLMUnavailable as error:
        return {'unavailable': True, 'error_class': error.error_class}
