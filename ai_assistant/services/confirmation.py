import hashlib
from datetime import datetime
from decimal import Decimal

from django.contrib.auth import get_user_model
from django.db import transaction

from ai_assistant.hooks import budget_recalculation_requested
from ai_assistant.models import FeedbackSample
from ai_assistant.services.extractor import clear_pending, decimal_amount, local_today
from ai_assistant.services.receipt import matching_bill
from bills.models import BillRecord
from bills.selectors import visible_bills
from bills.services.default_categories import CATEGORY_MODELS


class CardNotFound(Exception):
    pass


def get_card(user, session, card_id):
    if not isinstance(card_id, str):
        raise CardNotFound('确认卡片不存在，请重新输入。')
    stored = session.get('ai_cards', {}).get(card_id)
    if not stored or stored['user_id'] != user.pk:
        raise CardNotFound('确认卡片不存在，请重新输入。')
    return stored


def confirmed_fields(user, original, modifications):
    if not isinstance(modifications, dict) or set(modifications) - {
            'amount', 'trade_time', 'bill_type', 'category_code', 'note'}:
        raise ValueError('修改字段无效。')
    result = {**original, **modifications}
    result['amount'] = decimal_amount(result['amount'])
    kind = result['bill_type']
    if kind not in CATEGORY_MODELS:
        raise ValueError('请选择有效收支方向。')
    code = result.get('category_code')
    if not isinstance(code, str) or not code.strip():
        raise ValueError('缺少类目，请先补充类目并生成确认卡片。')
    category = CATEGORY_MODELS[kind].objects.filter(user=user, code=code).first()
    if not category:
        raise ValueError('请选择当前用户对应收支方向的类目。')
    result['category_name'] = category.name
    try:
        trade_time = datetime.fromisoformat(result['trade_time'])
        if trade_time.tzinfo is not None or trade_time.date() > local_today():
            raise ValueError
    except (ValueError, TypeError):
        raise ValueError('只允许当天及历史交易日期。') from None
    result['trade_time'] = trade_time.isoformat()
    if not isinstance(result['note'], str) or len(result['note']) > 1000:
        raise ValueError('备注最多 1000 字。')
    return result


def confirm(user, session, card_id, token, modifications):
    if not isinstance(card_id, str) or not card_id.strip():
        raise ValueError('请提供有效的确认卡片编号。')
    if not isinstance(token, str) or not (1 <= len(token) <= 128):
        raise ValueError('请提供有效卡片与 client_token。')
    stored = get_card(user, session, card_id)
    receipt = stored.get('receipt')
    digest = (receipt['digest'] if receipt else
              hashlib.sha256(('ai-confirm:%s:%s' % (user.pk, token)).encode()).hexdigest())
    receipts = dict(session.get('ai_confirmations', {}))
    if token in receipts and receipts[token]['card_id'] != card_id:
        raise ValueError('client_token 已用于另一张卡片。')
    if stored.get('cancelled'):
        raise CardNotFound('卡片已取消，请重新输入。')
    duplicate = False
    with transaction.atomic():
        get_user_model().objects.select_for_update().get(pk=user.pk)
        existing = visible_bills(user).filter(data_hash=digest).first()
        if existing:
            bill = existing
            duplicate = bool(receipt and not stored.get('bill_id'))
        else:
            if BillRecord.objects.filter(user=user, data_hash=digest, is_deleted=True).exists():
                raise ValueError('该确认记录已删除，不可重复创建。')
            if stored.get('bill_id'):
                bill = visible_bills(user).filter(pk=stored['bill_id']).first()
                if not bill: raise CardNotFound('该确认记录已删除。')
            else:
                card = stored.get('card', {})
                original = card.get('fields', {})
                if not original.get('category_code') or 'category_code' in card.get('missing_fields', []):
                    raise ValueError('缺少类目，请先补充类目并生成确认卡片。')
                final = confirmed_fields(user, original, modifications)
                confidence = original.get('confidence')
                merchant = receipt['merchant'] if receipt else ''
                bill = matching_bill(user, final, merchant) if receipt else None
                duplicate = bill is not None
                if not duplicate:
                    bill = BillRecord.objects.create(user=user, record_type='ai', source_platform='manual',
                        trade_time=datetime.fromisoformat(final['trade_time']), bill_type=final['bill_type'],
                        category=final['category_code'], amount=Decimal(final['amount']), description=final['note'],
                        counterparty=merchant, ai_category_confirmed=True,
                        ai_confidence=Decimal(str(confidence)).quantize(Decimal('.01'))
                        if confidence is not None else None, data_hash=digest)
                    if final != original and not receipt:
                        FeedbackSample.objects.create(user=user, bill=bill, input_text=stored['input_text'],
                            extracted_result=original, final_result=final, sample_type='抽取', failure_reason='抽取错误')
                    transaction.on_commit(lambda: budget_recalculation_requested.send(
                        sender=confirm, user_id=user.pk, bill_id=bill.pk))
    stored = {**stored, 'bill_id': bill.pk}
    cards = dict(session.get('ai_cards', {})); cards[card_id] = stored
    receipts[token] = {'card_id': card_id, 'bill_id': bill.pk}
    session['ai_cards'] = cards
    session['ai_confirmations'] = receipts
    clear_pending(session)
    return {'bill_id': bill.pk, 'duplicate': duplicate} if receipt else {'bill_id': bill.pk}


def cancel(user, session, card_id):
    if card_id is None:
        clear_pending(session)
        return {'ok': True}
    stored = get_card(user, session, card_id)
    if stored.get('bill_id'):
        raise ValueError('已确认记录无法取消，请使用账单管理。')
    cards = dict(session.get('ai_cards', {}))
    cards[card_id] = {**stored, 'cancelled': True}
    session['ai_cards'] = cards
    clear_pending(session)
    return {'ok': True}
