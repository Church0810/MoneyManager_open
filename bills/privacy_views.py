"""User-scoped export and the explicitly confirmed C-19 deletion exception."""
import csv
import json
import time
import uuid
from functools import partial

from django.contrib.auth import get_user_model
from django.contrib.auth.decorators import login_required
from django.core.serializers.json import DjangoJSONEncoder
from django.db import transaction
from django.db.transaction import on_commit
from django.http import HttpResponse, JsonResponse
from django.views.decorators.cache import never_cache
from django.views.decorators.csrf import csrf_protect
from django.views.decorators.http import require_GET, require_POST

from ai_assistant.models import CategoryPreference, FeedbackSample, KnowledgeDoc, QaEvalSample
from notes.models import Note, NoteImage
from smart_suggestions.models import SuggestionFeedback
from .models import BillRecord, PrivacyDeletionAudit
from .selectors import visible_bills


CONFIRMATION_SESSION = 'privacy_delete_confirmation'
CONFIRMATION_SECONDS = 300
AI_SESSION_KEYS = ('ai_cards', 'ai_confirmations', 'ai_pending_row', 'ai_pending_text')


def export_records(user):
    for bill in visible_bills(user).order_by('pk'):
        yield '账单', dict(日期=bill.trade_time, 金额=bill.amount, 方向=bill.get_bill_type_display(),
                         类目=bill.category, 交易对方=bill.counterparty, 商品=bill.product_desc,
                         备注=bill.description, 来源=bill.get_record_type_display())
    for note in Note.objects.filter(user=user).order_by('pk'):
        yield '笔记', dict(日期=note.date, 标题=note.title, 内容=note.content, 类目=note.category)
    for preference in CategoryPreference.objects.filter(user=user).order_by('pk'):
        yield '分类偏好', dict(交易对方=preference.merchant, 类目=preference.category_code,
                           方向=preference.bill_type, 待确认=preference.pending)
    for doc in KnowledgeDoc.objects.filter(user=user, doc_type='preference_rule').order_by('pk'):
        yield '偏好文档', dict(标题=doc.title, 内容=doc.content, 类目=doc.category_code)
    for sample in FeedbackSample.objects.filter(user=user).order_by('pk'):
        yield '抽取反馈', dict(日期=sample.created_at, 原始输入=sample.input_text, 抽取结果=sample.extracted_result,
                           最终结果=sample.final_result, 归因=sample.failure_reason)
    for feedback in SuggestionFeedback.objects.filter(user=user).order_by('pk'):
        yield '问答反馈', dict(日期=feedback.created_at, 反馈=feedback.get_feedback_type_display(),
                           说明=feedback.comment, 归因=feedback.get_failure_reason_display())


def csv_cell(value):
    # Spreadsheet programs may evaluate a cell whose first non-space byte is '='.
    if isinstance(value, (dict, list)):
        return json.dumps(value, ensure_ascii=False, cls=DjangoJSONEncoder)
    if isinstance(value, str) and value.lstrip().startswith(('=', '+', '-', '@')):
        return "'" + value
    return value


@login_required
@require_GET
@never_cache
def export_data(request):
    export_format = request.GET.get('format', 'json')
    if export_format == 'json':
        response = JsonResponse({'数据': [dict(数据类型=kind, **record)
                                        for kind, record in export_records(request.user)]},
                                json_dumps_params={'ensure_ascii': False})
    elif export_format == 'csv':
        response = HttpResponse('\ufeff', content_type='text/csv; charset=utf-8')
        columns = ('数据类型', '日期', '金额', '方向', '类目', '交易对方', '商品', '备注', '来源', '标题', '内容',
                   '待确认', '原始输入', '抽取结果', '最终结果', '归因', '反馈', '说明')
        writer = csv.DictWriter(response, fieldnames=columns)
        writer.writeheader()
        for kind, record in export_records(request.user):
            writer.writerow(dict(数据类型=kind, **{key: csv_cell(value) for key, value in record.items()}))
    else:
        return JsonResponse({'message': '请选择 JSON 或 CSV 导出格式。'}, status=400)
    response['Content-Disposition'] = f'attachment; filename="money-manager.{export_format}"'
    return response


def remove_unreferenced_images(images):
    for image in images:
        if not NoteImage.objects.filter(image=image.name).exists():
            image.storage.delete(image.name)


@transaction.atomic
def erase_user_data(user, confirmation_id):
    get_user_model().objects.select_for_update().only('pk').get(pk=user.pk)
    if PrivacyDeletionAudit.objects.filter(confirmation_id=confirmation_id, actor_id=user.pk).exists():
        return None
    notes = Note.objects.filter(user=user)
    images = [attachment.image for attachment in NoteImage.objects.filter(note__user=user).exclude(image='')]
    # This is the C-19 exception. Include the current user's soft-deleted bills.
    owned = {
        '账单': BillRecord.objects.filter(user=user),
        '笔记': notes,
        '分类偏好': CategoryPreference.objects.filter(user=user),
        '偏好文档': KnowledgeDoc.objects.filter(user=user, doc_type='preference_rule'),
        '抽取反馈': FeedbackSample.objects.filter(user=user),
        '问答反馈': SuggestionFeedback.objects.filter(user=user),
    }
    # Fixed evaluation fixtures survive even if an old row has a feedback link.
    QaEvalSample.objects.filter(pk__range=QaEvalSample.FIXED_IDS,
                                source_feedback__user=user).update(source_feedback=None)
    counts = {}
    for label, records in owned.items():
        _, deleted = records.delete()
        counts[label] = deleted.get(records.model._meta.label, 0)
    receipt = PrivacyDeletionAudit.objects.create(confirmation_id=confirmation_id, actor_id=user.pk,
                                                  deleted_counts=counts)
    on_commit(partial(remove_unreferenced_images, images))
    return receipt


@login_required
@require_POST
@csrf_protect
@never_cache
def delete_data(request):
    action = request.POST.get('action')
    if action == 'prepare':
        confirmation_id = uuid.uuid4().hex
        request.session[CONFIRMATION_SESSION] = dict(token=confirmation_id, actor=request.user.pk,
                                                     expires=time.time() + CONFIRMATION_SECONDS)
        return JsonResponse({'confirmation_token': confirmation_id,
                             'message': '请再次确认彻底删除本人的账单、笔记、偏好和反馈。删除后无法恢复。'})
    pending = request.session.get(CONFIRMATION_SESSION, {})
    if (action != 'confirm' or request.POST.get('confirm') != '彻底删除'
            or pending.get('actor') != request.user.pk
            or pending.get('expires', 0) <= time.time()
            or pending['token'] != request.POST.get('confirmation_token')):
        return JsonResponse({'message': '二次确认缺失、失效或不匹配，请重新发起删除。'}, status=400)
    receipt = erase_user_data(request.user, uuid.UUID(pending['token']))
    request.session.pop(CONFIRMATION_SESSION, None)
    if receipt is None:
        return JsonResponse({'message': '这次删除已执行。'}, status=409)
    for key in AI_SESSION_KEYS:
        request.session.pop(key, None)
    return JsonResponse({'message': '本人业务数据已彻底删除。', 'audit_id': receipt.pk,
                         'deleted_counts': receipt.deleted_counts})
