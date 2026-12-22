"""Track user corrections and publish exact, private preferences on approval."""
import hashlib
import unicodedata

from django.contrib.auth import get_user_model
from django.db import transaction

from ai_assistant.models import CategoryPreference, KnowledgeDoc
from bills.selectors import visible_bills
from bills.services.default_categories import CATEGORY_MODELS


def merchant_key(merchant):
    normalized = ' '.join(unicodedata.normalize('NFKC', merchant or '').split()).casefold()
    return hashlib.sha256(normalized.encode()).hexdigest() if normalized else ''


def preference_title(key, bill_type):
    return f'交易对方偏好:{bill_type}:{key}'


def approved_category(documents, bill, categories):
    key = merchant_key(bill.counterparty)
    if not key:
        return None
    code = documents.get(preference_title(key, bill.bill_type))
    return code if code in categories else None


def approved_preferences(user):
    return dict(KnowledgeDoc.objects.filter(user=user, doc_type='preference_rule',
                title__startswith='交易对方偏好:').order_by('pk').values_list('title', 'category_code'))


def record_correction(user, bill):
    """Caller holds the user's row lock across the bill edit and this update."""
    key = merchant_key(bill.counterparty)
    if not key:
        return
    preference, _ = CategoryPreference.objects.get_or_create(user=user, merchant_key=key, defaults={
        'merchant': bill.counterparty, 'bill_type': bill.bill_type, 'category_code': bill.category,
    })
    if (preference.bill_type, preference.category_code) != (bill.bill_type, bill.category):
        preference.recent_bill_ids = []
    preference.merchant = bill.counterparty
    preference.bill_type, preference.category_code = bill.bill_type, bill.category
    if bill.pk not in preference.recent_bill_ids:
        preference.recent_bill_ids = (preference.recent_bill_ids + [bill.pk])[-3:]
    title = preference_title(key, bill.bill_type)
    preference.pending = len(preference.recent_bill_ids) >= 3 and not KnowledgeDoc.objects.filter(
        user=user, doc_type='preference_rule', title=title, category_code=bill.category,
    ).exists()
    preference.save()


@transaction.atomic
def approve_preference(user, preference_id):
    get_user_model().objects.select_for_update().get(pk=user.pk)
    candidate = CategoryPreference.objects.filter(pk=preference_id, user=user, pending=True).first()
    if candidate is None:
        return False
    category = CATEGORY_MODELS[candidate.bill_type].objects.filter(user=user, code=candidate.category_code).first()
    supporting_bills = visible_bills(user).filter(pk__in=candidate.recent_bill_ids,
                                                bill_type=candidate.bill_type, category=candidate.category_code)
    if category is None or sum(merchant_key(bill.counterparty) == candidate.merchant_key
                               for bill in supporting_bills) != 3:
        return False
    title = preference_title(candidate.merchant_key, candidate.bill_type)
    KnowledgeDoc.objects.update_or_create(user=user, doc_type='preference_rule', title=title,
        defaults={'category_code': category.code, 'content': f'用户确认的交易对方类目偏好：{category.code}。'})
    candidate.pending = False
    candidate.save(update_fields=['pending'])
    return True
