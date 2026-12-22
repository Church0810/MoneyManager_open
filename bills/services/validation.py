from datetime import datetime
from decimal import Decimal, InvalidOperation
from django.utils import timezone
from django.db import transaction
from bills.services.default_categories import CATEGORY_MODELS
from ai_assistant.hooks import budget_recalculation_requested


def validate_bill(user, amount, trade_time, bill_type, category):
    try:
        amount = Decimal(str(amount))
        if not amount.is_finite() or amount <= 0 or amount >= Decimal('10000000000') or amount != amount.quantize(Decimal('.01')):
            raise ValueError
    except (ValueError, TypeError, InvalidOperation): raise ValueError('请输入有效金额。') from None
    try:
        when = trade_time if isinstance(trade_time, datetime) else datetime.fromisoformat(str(trade_time))
        if when.tzinfo is not None: raise ValueError
    except (ValueError, TypeError): raise ValueError('请输入有效交易日期。') from None
    if when.date() > timezone.now().date(): raise ValueError('只允许当天及历史日期。')
    model = CATEGORY_MODELS.get(bill_type)
    if model is None or not model.objects.filter(user=user,code=category).exists():
        raise ValueError('收支类型与类目不匹配，请重新选择本人对应类目。')
    return amount, when


def soft_delete(queryset, user):
    with transaction.atomic():
        count = queryset.filter(user=user,is_deleted=False).update(is_deleted=True,updated_at=timezone.now())
        if count:
            transaction.on_commit(lambda: budget_recalculation_requested.send(sender=soft_delete,user_id=user.pk,bill_id=None))
    return count
