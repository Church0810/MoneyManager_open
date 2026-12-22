"""Synchronous rules and durable per-bill results for asynchronous cleanup."""
import json
import logging
from decimal import Decimal
from pathlib import Path
from threading import Thread
from time import monotonic

from django.db import close_old_connections, connections, transaction

from ai_assistant.hooks import budget_recalculation_requested
from ai_assistant.models import ClassificationItem, ClassificationJob
from ai_assistant.services.batch_cost import BatchCost
from ai_assistant.services.category_preferences import approved_category, approved_preferences
from ai_assistant.services.classifier import REPAYMENT_TERMS, classification_text, keyword_matches, needs_review
from ai_assistant.services.llm_client import LLMUnavailable, chat_json
from ai_assistant.services.rag import retrieve
from bills.models import BillRecord
from bills.selectors import visible_bills
from bills.services.default_categories import CATEGORY_MODELS


FALLBACK = {'expense': 'other', 'income': 'other_income', 'neutral': 'other_neutral'}
OTHER_CODES = tuple(FALLBACK.values())
BATCH_SIZE = 8  # Keep structured output within the per-call wall-clock budget.
PROMPT = Path(__file__).resolve().parents[1] / 'prompts' / 'classify_batch.txt'
logger = logging.getLogger(__name__)


def category_catalog(user):
    return {kind: dict(model.objects.filter(user=user).order_by('code').values_list('code', 'name'))
            for kind, model in CATEGORY_MODELS.items()}


def job_status(job):
    items = job.items.filter(bill__user=job.user, bill__is_deleted=False)
    total = items.count()
    other = items.filter(bill__category__in=OTHER_CODES).count()
    return {'status': job.status, 'total': total, 'other_count': other,
            'other_percentage': format(Decimal(other) * 100 / max(1, total), '.2f'),
            'failure_count': items.filter(status='failed').count(),
            'rule_ms': str(job.rule_ms)}


def apply_rules(user, bills):
    started = monotonic()
    catalog = category_catalog(user)
    preferences = approved_preferences(user)
    job = ClassificationJob.objects.create(user=user)
    items = []
    for bill in bills:
        categories = catalog[bill.bill_type]
        matches = keyword_matches(bill)
        preferred = approved_category(preferences, bill, categories)
        code = preferred or (next(iter(matches)) if len(matches) == 1 and matches <= categories.keys() else None)
        if code and code not in OTHER_CODES:
            bill.category = code
            status, reason = ('preference', '已确认的交易对方偏好') if preferred else ('rule', '关键词命中')
        elif preferred:
            status, reason = 'preference', '已确认的交易对方偏好'
            bill.category = preferred
        else:
            status, reason = 'queued', ''
            bill.need_review = True
        items.append(ClassificationItem(job=job, bill=bill, bill_version=bill.updated_at,
                                        status=status, reason=reason))
    BillRecord.objects.bulk_update(bills, ['category', 'need_review'], batch_size=100)
    ClassificationItem.objects.bulk_create(items, batch_size=100)
    job.rule_ms = Decimal(str((monotonic() - started) * 1000)).quantize(Decimal('.001'))
    if all(item.status != 'queued' for item in items):
        job.status = 'completed'
    job.save(update_fields=['rule_ms', 'status'])
    return job


def recommendations(user, bills, catalog, accounting):
    rows = []
    properties = {}
    definitions = {}
    category_context = {}
    for number, bill in enumerate(bills, start=1):
        row_key = str(number)
        categories = catalog[bill.bill_type]
        if bill.bill_type not in category_context:
            category_context[bill.bill_type] = {code: classification_text(user, name, 50)
                                                for code, name in categories.items()}
        description = classification_text(user, bill.product_desc, limit=120)
        knowledge = retrieve(user, description, top_k=2)['documents']
        rows.append({'id': row_key, 'description': description, 'bill_type': bill.bill_type,
                     'keyword_candidates': sorted(keyword_matches(bill) & categories.keys()),
                     'knowledge': [{'category_code': doc.category_code,
                                    'content': classification_text(user, doc.content, 90)}
                                   for doc in knowledge if doc.category_code in categories]})
        definitions[bill.bill_type] = {'type': 'object', 'additionalProperties': False,
            'required': ['category_code', 'confidence', 'reason'], 'properties': {
                'category_code': {'enum': list(categories)},
                'confidence': {'type': 'number', 'minimum': 0, 'maximum': 1},
                'reason': {'type': 'string', 'minLength': 1, 'maxLength': 60, 'pattern': r'\S'},
            }}
        properties[row_key] = {'$ref': '#/$defs/' + bill.bill_type}
    schema = {'type': 'object', 'additionalProperties': False, 'required': list(properties),
              'properties': properties, '$defs': definitions}
    prompt = PROMPT.read_text(encoding='utf-8') + '\n' + json.dumps({
        'categories': category_context, 'bills': rows,
    }, ensure_ascii=False)
    result = chat_json(prompt, schema, accounting=accounting, max_tokens=90 * len(rows),
                       temperature=0.1, extra_body={'enable_thinking': False})
    return [result[str(number)] for number in range(1, len(bills) + 1)]


def save_item(user, item, result=None, failure=''):
    with transaction.atomic():
        bill = visible_bills(user).select_for_update().filter(pk=item.bill_id).first()
        if bill is None or bill.updated_at != item.bill_version or bill.ai_category_confirmed:
            item.status, item.reason = 'skipped', '账单已修改或删除'
        elif result is None:
            item.status, item.reason = 'failed', failure
        elif not CATEGORY_MODELS[bill.bill_type].objects.filter(user=user, code=result['category_code']).exists():
            item.status, item.reason = 'failed', '推荐类目已失效，请手动选择'
        else:
            ambiguous_repayment = (bill.bill_type == 'neutral' and (bill.product_desc or '').strip() == '还款'
                                   and REPAYMENT_TERMS.keys() <= keyword_matches(bill))
            bill.category = FALLBACK['neutral'] if ambiguous_repayment else result['category_code']
            bill.ai_confidence = result['confidence']
            bill.need_review = ambiguous_repayment or needs_review(result['confidence'])
            bill.version += 1
            bill.save(update_fields=['category', 'ai_confidence', 'need_review', 'version', 'updated_at'])
            reason = '还款方式不明确，请手动选择' if ambiguous_repayment else classification_text(user, result['reason'], 60)
            item.status, item.reason = 'llm', reason
        item.save(update_fields=['status', 'reason'])


def run_job(job_id, user):
    jobs = ClassificationJob.objects.filter(pk=job_id, user=user)
    if not jobs.filter(status='queued').update(status='running'):
        return
    job = jobs.get()
    pending = job.items.filter(status='queued', bill__user=user)
    accounting = BatchCost()
    try:
        catalog = category_catalog(user)
        while True:
            items = list(pending.order_by('pk')[:BATCH_SIZE])
            if not items:
                break
            if accounting.refused:
                pending.update(status='failed', reason='已停止：模型或费用不符合本批门禁')
                break
            bills = visible_bills(user).in_bulk([item.bill_id for item in items])
            ready = []
            for item in items:
                bill = bills.get(item.bill_id)
                if bill is None or bill.updated_at != item.bill_version or bill.ai_category_confirmed:
                    save_item(user, item, failure='账单已修改或删除')
                elif not catalog[bill.bill_type]:
                    save_item(user, item, failure='没有可用类目，请手动选择')
                else:
                    ready.append(item)
            if not ready:
                continue
            try:
                results = recommendations(user, [bills[item.bill_id] for item in ready], catalog, accounting)
            except LLMUnavailable:
                message = '已停止：模型或费用不符合本批门禁' if accounting.refused else '模型调用失败，请手动选择'
                for item in ready:
                    save_item(user, item, failure=message)
            else:
                for item, result in zip(ready, results):
                    save_item(user, item, result)
            jobs.update(**accounting.snapshot())
    except Exception:
        logger.error('批量分类作业执行失败')
        pending.update(status='failed', reason='分类作业失败，请手动选择')
    items = job.items.filter(bill__user=user, bill__is_deleted=False)
    status = 'halted' if accounting.refused else 'completed_errors' if items.filter(status='failed').exists() else 'completed'
    jobs.update(status=status, **accounting.snapshot())
    if items.filter(status='llm').exists():
        budget_recalculation_requested.send(sender=run_job, user_id=user.pk, bill_id=None)


def start_job(job_id, user):
    def worker():
        close_old_connections()
        try:
            run_job(job_id, user)
        finally:
            connections.close_all()

    try:
        Thread(target=worker, daemon=True, name=f'classification-{job_id}').start()
    except RuntimeError:
        logger.error('批量分类暂未启动，作业仍在排队')
