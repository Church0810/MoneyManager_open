from datetime import date
from decimal import Decimal, InvalidOperation
from django.db import transaction
from budget.models import Budget, BudgetAdjustment


def positive_amount(value):
    try:
        amount = Decimal(str(value))
        if not amount.is_finite() or amount <= 0 or amount > Decimal('99999999.99') or amount != amount.quantize(Decimal('.01')):
            raise ValueError
        return amount
    except (InvalidOperation, ValueError, TypeError):
        raise ValueError('请输入有效金额（大于0、最多两位小数）。') from None


def validate_budget(user, category, amount, period, start, end, exclude=None):
    amount = positive_amount(amount)
    start, end = date.fromisoformat(str(start)), date.fromisoformat(str(end))
    if category.user_id != user.pk or period not in dict(Budget.PERIOD_CHOICES) or start > end:
        raise ValueError('请选择有效类目、周期及起止日期。')
    overlap = Budget.objects.filter(user=user, category=category, period=period,
        start_date__lte=end, end_date__gte=start, is_active=True)
    if exclude: overlap = overlap.exclude(pk=exclude)
    if overlap.exists(): raise ValueError('同类目同周期预算时间重叠，请调整日期。')
    return amount, start, end


def adjust_budget(budget, amount, reason, user):
    reason = (reason or '').strip()
    if not reason or len(reason) > 200: raise ValueError('请填写调整原因（最多200字）。')
    try:
        delta = Decimal(str(amount))
        if not delta.is_finite() or delta == 0 or abs(delta) != abs(delta).quantize(Decimal('.01')):
            raise ValueError
    except (InvalidOperation, ValueError): raise ValueError('请输入有效调整金额。') from None
    with transaction.atomic():
        locked = Budget.objects.select_for_update().get(user=user, pk=budget.pk)
        locked.amount = positive_amount(locked.amount + delta)
        locked.save(update_fields=['amount', 'updated_at'])
        BudgetAdjustment.objects.create(budget=locked, adjust_amount=abs(delta),
            adjust_type='increase' if delta > 0 else 'decrease', reason=reason, adjusted_by=user)
    return locked


def budget_state(budget, today=None):
    today = today or date.today()
    actual = budget.actual_amount
    expired = budget.end_date < today
    active = budget.is_active and budget.start_date <= today <= budget.end_date
    usage = actual / budget.amount * 100 if budget.amount > 0 else Decimal('0')
    cycle_label = ('已结束' if expired else '未开始' if budget.start_date > today
                   else '进行中' if active else '已停用')
    if usage > 100:
        limit_label = '已超支'
    elif usage == 100:
        limit_label = '已达预算上限'
    elif usage >= 80:
        limit_label = '接近预算上限'
    else:
        limit_label = '额度充足'
    return {'budget': budget, 'actual': actual, 'usage': usage,
            'cycle_label': cycle_label, 'limit_label': limit_label,
            'remaining': budget.amount - actual, 'over': max(Decimal('0'), actual - budget.amount),
            'color': budget.status_color, 'expired': expired,
            'warning': active and usage >= 80,
            'label': ('过期-' if expired else '') + ('超支' if actual > budget.amount else '正常'),
            'category_missing': not budget.category or budget.category.user_id != budget.user_id}


def recalculate_user(user_id):
    # Fresh instances; returned snapshots are informational and never persisted.
    return [budget_state(b) for b in Budget.objects.filter(user_id=user_id).select_related('category')]
