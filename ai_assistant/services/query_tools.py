"""Six read-only, user-scoped ORM tools. Model output never becomes SQL."""
import calendar
import re
from datetime import date, datetime, timedelta
from decimal import Decimal

from django.db.models import Sum
from django.db.models.functions import TruncMonth
from jsonschema import Draft7Validator

from ai_assistant.services.extractor import local_today
from bills.selectors import visible_bills, expense_qs, income_qs
from bills.services.default_categories import CATEGORY_MODELS
from budget.models import Budget, SavingsGoal


SCOPE = '仅本人记录；不含中性交易与已删除记录；结余=收入−支出。'


def month_start(day, offset=0):
    ordinal = day.year * 12 + day.month - 1 + offset
    year, month = divmod(ordinal, 12)
    return date(year, month + 1, 1)


PERIOD_SYNONYMS = {'last_month': '上月', 'previous_month': '上月', 'this_month': '本月',
                   'current_month': '本月', 'next_month': '下月', 'last_week': '上周',
                   'this_week': '本周', 'current_week': '本周', 'today': '今天',
                   'yesterday': '昨天', 'this_year': '今年'}


def parse_period(period, today=None):
    today = today or local_today()
    start = end = None
    if isinstance(period, dict):
        if set(period) != {'start', 'end'}:
            raise ValueError('周期只能包含 start/end 日期。')
        try:
            start, last = date.fromisoformat(period['start']), date.fromisoformat(period['end'])
            end = last + timedelta(days=1)
        except (ValueError, TypeError, OverflowError):
            raise ValueError('请输入有效日期范围。') from None
    elif isinstance(period, str):
        period = PERIOD_SYNONYMS.get(period.strip(), period.strip())
        if period not in ('本月', '这月', '这个月', '上月', '上个月', '下月', '下个月', '本周', '这周', '上周',
                          '今天', '昨天', '前天', '明天', '今年') and not re.fullmatch(r'\d{4}-\d{2}', period):
            # Allow prose around a single period without truncating calendar dates.
            # SQL metacharacters stay hard-rejected (EC-04/NFR-05).
            if re.search(r"['\";\\]|--|/\*", period):
                raise ValueError('请输入有效周期。')
            if re.search(r'\d{4}-\d{2}-\d{2}', period):
                raise ValueError('具体日期请使用 start/end 日期范围。')
            matches = re.findall(
                r'(?<![\d-])\d{4}-\d{2}(?![\d-])|本月|这月|这个月|上月|上个月|下月|下个月|本周|这周|上周|今天|昨天|前天|明天|今年',
                period,
            )
            if len(matches) != 1:
                raise ValueError('请输入一个明确周期。')
            period = matches[0]
        if period in ('本月', '这月', '这个月', '上月', '上个月', '下月', '下个月'):
            offset = -1 if period.startswith('上') else 1 if period.startswith('下') else 0
            start, end = month_start(today, offset), month_start(today, offset + 1)
        elif period in ('本周', '这周', '上周'):
            start = today - timedelta(days=today.weekday() + (7 if period == '上周' else 0))
            end = start + timedelta(days=7)
        elif period in ('今天', '昨天', '前天', '明天'):
            start = today + timedelta(days={'今天': 0, '昨天': -1, '前天': -2, '明天': 1}[period])
            end = start + timedelta(days=1)
        elif period == '今年':
            start, end = date(today.year, 1, 1), date(today.year + 1, 1, 1)
        elif re.fullmatch(r'\d{4}-\d{2}', period):
            try:
                start = date.fromisoformat(period + '-01'); end = month_start(start, 1)
            except ValueError: raise ValueError('无效月份。') from None
    if start is None or end is None or start >= end:
        raise ValueError('请输入有效周期。')
    return start, end


def period_qs(queryset, bounds):
    return queryset.filter(trade_time__gte=datetime.combine(bounds[0], datetime.min.time()),
                           trade_time__lt=datetime.combine(bounds[1], datetime.min.time()))


def total(queryset):
    return queryset.aggregate(total=Sum('amount'))['total'] or Decimal('0.00')


def category_query(user, code):
    if not isinstance(code, str) or not re.fullmatch('[a-z_]{1,50}', code):
        raise ValueError('无效类目 code。')
    for kind, selector in (('expense', expense_qs), ('income', income_qs)):
        if CATEGORY_MODELS[kind].objects.filter(user=user, code=code).exists():
            return selector(user).filter(category=code)
    raise ValueError('请选择当前用户的收入或支出类目（中性不进入收支统计）。')


def pack(user, tool, params, facts, bills, periods=None):
    ids = sorted(set(bills))
    return {'facts': facts, 'bill_ids': ids, 'query_snapshot': {
        'tool': tool, 'params': params, 'user_id': user.pk, 'is_deleted': False,
        'excluded_bill_types': ['neutral'], 'scope': SCOPE,
        'periods': periods or {}, 'bill_ids': ids,
    }}


def bounds_json(bounds):
    return {'start': bounds[0].isoformat(), 'end_exclusive': bounds[1].isoformat()}


def sum_by_category(user, period, category_code):
    bounds = parse_period(period)
    qs = period_qs(category_query(user, category_code), bounds)
    return pack(user, 'sum_by_category', {'period': period, 'category_code': category_code},
                {'total': total(qs)}, qs.values_list('pk', flat=True), {'period': bounds_json(bounds)})


def income_expense_summary(user, period):
    bounds = parse_period(period)
    income = period_qs(income_qs(user), bounds); expense = period_qs(expense_qs(user), bounds)
    a, b = total(income), total(expense)
    ids = list(income.values_list('pk', flat=True)) + list(expense.values_list('pk', flat=True))
    return pack(user, 'income_expense_summary', {'period': period},
                {'income': a, 'expense': b, 'balance': a - b}, ids, {'period': bounds_json(bounds)})


def category_compare(user, category_code, period_a, period_b):
    bounds_a, bounds_b = parse_period(period_a), parse_period(period_b)
    qs = category_query(user, category_code)
    qa, qb = period_qs(qs, bounds_a), period_qs(qs, bounds_b)
    a, b = total(qa), total(qb)
    return pack(user, 'category_compare', {'category_code': category_code, 'period_a': period_a, 'period_b': period_b},
                {'a': a, 'b': b, 'diff': a - b}, list(qa.values_list('pk', flat=True)) + list(qb.values_list('pk', flat=True)),
                {'period_a': bounds_json(bounds_a), 'period_b': bounds_json(bounds_b)})


def trend(user, months, bill_type):
    if type(months) is not int or not 1 <= months <= 36 or bill_type not in ('expense', 'income'):
        raise ValueError('趋势月份为1~36，方向仅收入/支出。')
    today = local_today()
    bounds = month_start(today, 1 - months), month_start(today, 1)
    qs = period_qs(expense_qs(user) if bill_type == 'expense' else income_qs(user), bounds)
    grouped = {row['month'].strftime('%Y-%m'): row['total'] for row in
               qs.annotate(month=TruncMonth('trade_time')).values('month').annotate(total=Sum('amount')).order_by()}
    series = [{'month': month_start(today, offset).strftime('%Y-%m'),
               'total': grouped.get(month_start(today, offset).strftime('%Y-%m'), Decimal('0.00'))}
              for offset in range(1 - months, 1)]
    return pack(user, 'trend', {'months': months, 'bill_type': bill_type}, {'series': series},
                qs.values_list('pk', flat=True), {'period': bounds_json(bounds)})


def budget_check(user, period):
    bounds = parse_period(period)
    items = []; ids = []
    for budget in Budget.objects.filter(user=user, is_active=True, start_date__lt=bounds[1],
                                        end_date__gte=bounds[0]).select_related('category').order_by('pk'):
        if not budget.category or budget.category.user_id != user.pk:
            continue
        qs = period_qs(expense_qs(user).filter(category=budget.category.code),
                       (budget.start_date, budget.end_date + timedelta(days=1)))
        actual = total(qs)
        usage = actual / budget.amount * 100 if budget.amount > 0 else Decimal('0')
        items.append({'budget_id': budget.pk, 'category': budget.category.code, 'budget': budget.amount,
            'actual': actual, 'diff': budget.amount - actual, 'usage': usage,
            'start': budget.start_date.isoformat(), 'end': budget.end_date.isoformat()})
        ids.extend(qs.values_list('pk', flat=True))
    return pack(user, 'budget_check', {'period': period}, {'items': items}, ids,
                {'selection_period': bounds_json(bounds), 'actual_scope': '各预算自身完整起止周期'})


def savings_progress(user, goal_id=None):
    if goal_id is None:
        # C-13: single-goal users may omit goal_id; ambiguous cases ask back.
        goals = list(SavingsGoal.objects.filter(user=user).values_list('pk', flat=True))
        if len(goals) != 1: raise ValueError('请指定储蓄目标。')
        goal_id = goals[0]
    if type(goal_id) is not int or goal_id <= 0:
        raise ValueError('无效储蓄目标编号。')
    goal = SavingsGoal.objects.filter(user=user, pk=goal_id).first()
    if not goal: raise ValueError('储蓄目标不存在。')
    pct = goal.current_amount / goal.target_amount * 100 if goal.target_amount > 0 else Decimal('0')
    today = local_today()
    elapsed = max(1, (today - goal.start_date).days + 1)
    remaining = max(0, (goal.end_date - today).days)
    forecast = (goal.current_amount + goal.current_amount / elapsed * remaining).quantize(Decimal('.01'))
    return pack(user, 'savings_progress', {'goal_id': goal_id}, {
        'target': goal.target_amount, 'current': goal.current_amount, 'pct': pct, 'forecast': forecast}, [])


TOOLS = {fn.__name__: fn for fn in (sum_by_category, income_expense_summary, category_compare,
                                    trend, budget_check, savings_progress)}
PERIOD_SCHEMA = {'anyOf': [{'type': 'string', 'minLength': 1, 'maxLength': 100}, {
    'type': 'object', 'required': ['start', 'end'], 'additionalProperties': False,
    'properties': {key: {'type': 'string', 'pattern': r'^\d{4}-\d{2}-\d{2}$'} for key in ('start', 'end')},
}]}
CATEGORY_SCHEMA = {'type': 'string', 'pattern': r'^[a-z_]{1,50}$'}
PARAM_SPECS = {
    'sum_by_category': {'period': PERIOD_SCHEMA, 'category_code': CATEGORY_SCHEMA},
    'income_expense_summary': {'period': PERIOD_SCHEMA},
    'category_compare': {'category_code': CATEGORY_SCHEMA, 'period_a': PERIOD_SCHEMA, 'period_b': PERIOD_SCHEMA},
    'trend': {'months': {'type': 'integer', 'minimum': 1, 'maximum': 36},
              'bill_type': {'enum': ['expense', 'income']}},
    'budget_check': {'period': PERIOD_SCHEMA},
    'savings_progress': {'goal_id': {'type': 'integer', 'minimum': 1}},
}
PARAM_VALIDATORS = {name: Draft7Validator({
    'type': 'object', 'properties': properties, 'additionalProperties': False,
    'required': [] if name == 'savings_progress' else list(properties),
}) for name, properties in PARAM_SPECS.items()}
UNSAFE_PARAMETER = re.compile(r'[\x22\x27;\x5c]|--|/\*')


def unsafe_parameter(value):
    if isinstance(value, dict):
        return any(unsafe_parameter(key) or unsafe_parameter(item) for key, item in value.items())
    if isinstance(value, list):
        return any(unsafe_parameter(item) for item in value)
    return isinstance(value, str) and bool(UNSAFE_PARAMETER.search(value))


def run_tool(user, name, params):
    if not user.is_authenticated:
        raise ValueError('请先登录。')
    validator = PARAM_VALIDATORS.get(name)
    if validator is None or unsafe_parameter(params) or not validator.is_valid(params):
        raise ValueError('无法识别查询参数，请明确日期范围、类目或查询目标。')
    return TOOLS[name](user, **params)
