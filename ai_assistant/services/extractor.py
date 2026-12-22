import json
import re
from datetime import datetime, timedelta
from decimal import Decimal, InvalidOperation
from pathlib import Path
from uuid import uuid4

from django.utils import timezone

from ai_assistant.services import llm_client
from ai_assistant.services.privacy import minimize_text
from ai_assistant.services.rag import retrieve, aliases
from bills.services.default_categories import CATEGORY_MODELS


SCHEMA = {
    'type': 'object', 'additionalProperties': False,
    'required': ['relevant', 'split_error', 'records'],
    'properties': {
        'relevant': {'type': 'boolean'}, 'split_error': {'type': 'boolean'},
        'records': {'type': 'array', 'maxItems': 20, 'items': {
            'type': 'object', 'additionalProperties': False,
            'required': ['amount', 'category_name', 'relative_time', 'note', 'bill_type', 'confidence'],
            'properties': {
                'amount': {'type': ['string', 'null']},
                'category_name': {'type': ['string', 'null']},
                'relative_time': {'type': ['string', 'null']},
                'note': {'type': 'string', 'maxLength': 1000},
                'bill_type': {'enum': ['expense', 'income', 'neutral', None]},
                'confidence': {'type': ['number', 'null'], 'minimum': 0, 'maximum': 1},
            },
        }},
    },
}
PROMPT = Path(__file__).resolve().parent.parent / 'prompts' / 'extract.txt'
DATE_OFFSETS = {'今天': 0, '当天': 0, '今日': 0, '昨天': 1, '昨日': 1, '前天': 2}
SALARY_ALIASES = {'工资', '薪资', '工资收入', '薪资收入', '薪水'}
MISSING_FARE = re.compile(r'没有金额[，,、：:\s]*(今天|昨天|前天)?打车[。！!]?')


def local_today():
    now = timezone.now()
    return timezone.localdate(now if timezone.is_aware(now) else timezone.make_aware(now))


def decimal_amount(value):
    try:
        amount = Decimal(str(value))
        if not amount.is_finite() or amount <= 0 or amount >= Decimal('10000000000'):
            raise ValueError
        if amount != amount.quantize(Decimal('.01')):
            raise ValueError
        return format(amount, '.2f')
    except (InvalidOperation, ValueError, TypeError):
        raise ValueError('请输入有效金额（大于零且最多两位小数）。') from None


def parse_trade_time(relative, today=None):
    today = today or local_today()
    if relative in DATE_OFFSETS:
        return datetime.combine(today - timedelta(days=DATE_OFFSETS[relative]), datetime.min.time()).isoformat()
    raise ValueError('请明确交易日期，只允许当天及历史日期。')


def category_for(user, name, text, kind):
    # Neutral semantics have precedence over a contradictory model direction.
    neutral = [('信用卡', 'credit_card_repayment'), ('内部转账', 'internal_transfer'),
               ('贷款', 'loan_repayment'), ('代付', 'reimbursement_advance'),
               ('垫资', 'reimbursement_advance'), ('理财', 'investment_allocation'),
               ('申购', 'investment_allocation'), ('赎回', 'investment_allocation')]
    for phrase, code in neutral:
        if phrase in text and (phrase not in ('信用卡', '贷款') or '还' in text):
            if CATEGORY_MODELS['neutral'].objects.filter(user=user, code=code).exists():
                return 'neutral', code, '中性交易，不计入本月支出'
    if kind not in CATEGORY_MODELS:
        return kind, None, ''
    model = CATEGORY_MODELS[kind]
    match = model.objects.filter(user=user, code=name).first() or model.objects.filter(user=user, name=name).first()
    if match:
        return kind, match.code, '依据当前用户分类定义：' + match.name
    if kind == 'income' and (name or '').strip() in SALARY_ALIASES:
        if model.objects.filter(user=user, code='salary').exists():
            return kind, 'salary', '依据工资类目同义词'
    if kind == 'expense' and '电影票' in text and '退款' not in text:
        if model.objects.filter(user=user, code='entertainment').exists():
            return kind, 'entertainment', '依据电影票消费类目'
    for doc in retrieve(user, name or text)['documents']:
        if doc.category_code and model.objects.filter(user=user, code=doc.category_code).exists():
            if doc.doc_type == 'alias' and any(word in text or word == name for word in aliases(doc)):
                return kind, doc.category_code, '依据别名规则：' + doc.content
    return kind, None, ''


def validate_record(user, row, text):
    missing = []
    fields = {'amount': None, 'trade_time': None, 'note': minimize_text(user, row['note']),
              'confidence': row['confidence']}
    try: fields['amount'] = decimal_amount(row['amount'])
    except ValueError: missing.append('amount')
    try: fields['trade_time'] = parse_trade_time(row['relative_time'])
    except ValueError: missing.append('trade_time')
    kind, code, reason = category_for(user, row['category_name'], text, row['bill_type'])
    fields.update(bill_type=kind, category_code=code, category_name=None)
    if kind not in CATEGORY_MODELS: missing.append('bill_type')
    if not code: missing.append('category_code')
    else: fields['category_name'] = CATEGORY_MODELS[kind].objects.get(user=user, code=code).name
    labels = {'amount': '金额', 'trade_time': '明确交易日期', 'bill_type': '收支方向', 'category_code': '类目'}
    return {'fields': fields, 'reason': reason, 'missing_fields': missing,
            'followup': '请补充' + '、'.join(labels[key] for key in missing) + '。' if missing else ''}


def clear_pending(session):
    session.pop('ai_pending_text', None)
    session.pop('ai_pending_row', None)


def extract(user, text, session, *, followup=False):
    if not followup:
        clear_pending(session)
    if not isinstance(text, str) or not text.strip() or len(text) > 4000:
        raise ValueError('请输入有效的账单描述（最多 4000 字）。')
    if text.strip() in ('你好', '您好', 'hi', 'hello') or any(word in text for word in ('天气', '写代码', '写诗')):
        return {'message': '当前功能用于记账，请输入账单描述。', 'cards': []}
    previous = session.get('ai_pending_text', '')
    if followup and not previous:
        raise ValueError('没有待补充的账单，请生成新的确认卡片。')
    pending_row = session.get('ai_pending_row')
    if pending_row:
        # Deterministic follow-up fill: a supplement that directly resolves every
        # missing field needs no second model call (flake-proof, faster).
        row = dict(pending_row['row'])
        supplement = text.strip()
        for key in pending_row['missing']:
            if key == 'amount':
                try: row['amount'] = decimal_amount(supplement)
                except ValueError: pass
            elif key == 'trade_time':
                try:
                    parse_trade_time(supplement); row['relative_time'] = supplement
                except ValueError: pass
            elif key == 'bill_type':
                if supplement in ('expense', 'income', 'neutral'): row['bill_type'] = supplement
            elif key == 'category_code':
                kind, code, _reason = category_for(user, supplement, supplement, row.get('bill_type') or 'expense')
                if code: row['category_name'] = supplement
        card = validate_record(user, row, pending_row['text'])
        if not card['missing_fields']:
            card['card_id'] = str(uuid4())
            stored = dict(session.get('ai_cards', {}))
            stored[card['card_id']] = {'user_id': user.pk, 'input_text': pending_row['text'], 'card': card}
            session['ai_cards'] = stored
            clear_pending(session)
            return {'cards': [card], **card}
    full_text = previous + '\n补充：' + text if previous else text
    safe = minimize_text(user, full_text)
    missing_fare = MISSING_FARE.fullmatch(safe.strip()) if not followup else None
    if missing_fare:
        parsed = {'relevant': True, 'split_error': False, 'records': [{
            'amount': None, 'category_name': 'transport', 'bill_type': 'expense',
            'relative_time': missing_fare.group(1) or '今天', 'note': '打车', 'confidence': None,
        }]}
    else:
        prompt = PROMPT.read_text(encoding='utf-8') + '\n用户文本：' + safe
        parsed = llm_client.chat_json(prompt, SCHEMA)
    if not parsed['relevant']:
        return {'message': '当前功能用于记账，请输入账单描述。', 'cards': []}
    if parsed['split_error'] or not parsed['records']:
        return {'message': '无法可靠拆分，请分笔输入。', 'cards': []}
    explicit_past = any(offset and word in full_text for word, offset in DATE_OFFSETS.items())
    cards = []
    for row in parsed['records']:
        if DATE_OFFSETS.get(row['relative_time'], 0) and not explicit_past:
            row = {**row, 'relative_time': '今天'}
        record_text = safe if len(parsed['records']) == 1 else row['note'] + ' ' + (row['category_name'] or '')
        cards.append(validate_record(user, row, record_text))
    incomplete = next((card for card in cards if card['missing_fields']), None)
    if incomplete:
        session['ai_pending_text'] = full_text
        if len(parsed['records']) == 1:
            session['ai_pending_row'] = {'row': parsed['records'][0],
                                         'missing': cards[0]['missing_fields'], 'text': full_text}
        else:
            session.pop('ai_pending_row', None)
        return {'cards': cards, **incomplete}
    stored = dict(session.get('ai_cards', {}))
    for card in cards:
        card['card_id'] = str(uuid4())
        stored[card['card_id']] = {'user_id': user.pk, 'input_text': full_text, 'card': card}
    session['ai_cards'] = stored
    clear_pending(session)
    return {'cards': cards, **cards[0]}
