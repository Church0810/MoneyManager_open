"""Recommend a category for one existing bill without changing its facts."""
import json
import re
from decimal import Decimal
from pathlib import Path

from django.conf import settings

from ai_assistant.services.category_preferences import approved_category, approved_preferences
from ai_assistant.services.llm_client import chat_json
from ai_assistant.services.privacy import minimize_text
from ai_assistant.services.rag import retrieve
from bills.models import BillRecord
from bills.services.default_categories import CATEGORY_MODELS


PROMPT = Path(__file__).resolve().parents[1] / 'prompts' / 'classify.txt'
REPAYMENT_TERMS = {
    'credit_card_repayment': ('信用卡还款', '账单分期', '还信用卡'),
    'loan_repayment': ('贷款还款', '还贷款'),
    'transfer_repayment': ('转账还款',),
}


def keyword_matches(bill):
    text = ' '.join(value or '' for value in (
        bill.product_desc, bill.counterparty, bill.description,
    )).lower()
    matches = {
        code for code, keywords in BillRecord.KEYWORD_GROUPS.items()
        if code != 'credit_card_repayment' and any(keyword in text for keyword in keywords)
    }
    for code, terms in REPAYMENT_TERMS.items():
        for term in terms:
            if term in text:
                matches.add(code)
                text = text.replace(term, ' ')
    if '还款' in text:
        matches.update(REPAYMENT_TERMS)
    return matches


def classification_text(user, text, limit=240):
    safe = minimize_text(user, text or '')
    return re.sub(r'\d+(?:[.,]\d+)*', '[数字]', safe)[:limit].strip()


def recommend_category(user, bill):
    category_model = CATEGORY_MODELS.get(bill.bill_type)
    if not user.is_authenticated or bill.user_id != user.pk or bill.is_deleted:
        raise ValueError('未找到该记录。')
    if category_model is None:
        raise ValueError('请选择有效的收支类型。')
    categories = dict(category_model.objects.filter(user=user).order_by('code').values_list('code', 'name'))
    if not categories:
        raise ValueError('请先设置该收支类型的类目，再手动选择。')

    preferred = approved_category(approved_preferences(user), bill, categories)
    if preferred:
        return {'category_code': preferred, 'reason': '已确认的交易对方偏好', 'confidence': 1}

    matches = keyword_matches(bill)
    if len(matches) == 1 and matches <= categories.keys():
        return {'category_code': next(iter(matches)), 'reason': '关键词命中', 'confidence': 1}

    # Merchant/account information and structured bill facts stay on the server.
    description = classification_text(user, bill.product_desc)
    knowledge = retrieve(user, description)
    context = {
        'description': description,
        'bill_type': bill.bill_type,
        'categories': {code: classification_text(user, name, 50) for code, name in categories.items()},
        'keyword_candidates': sorted(matches & categories.keys()),
        'knowledge': [
            {'category_code': doc.category_code, 'content': classification_text(user, doc.content)}
            for doc in knowledge['documents'] if doc.category_code in categories or not doc.category_code
        ],
    }
    schema = {
        'type': 'object', 'additionalProperties': False,
        'required': ['category_code', 'confidence', 'reason'],
        'properties': {
            'category_code': {'enum': list(categories)},
            'confidence': {'type': 'number', 'minimum': 0, 'maximum': 1},
            'reason': {'type': 'string', 'minLength': 1, 'maxLength': 120, 'pattern': r'\S'},
        },
    }
    return chat_json(PROMPT.read_text(encoding='utf-8') + '\n' + json.dumps(context, ensure_ascii=False), schema)


def needs_review(confidence):
    return Decimal(str(confidence)) < Decimal(str(settings.AI_CATEGORY_REVIEW_THRESHOLD))
