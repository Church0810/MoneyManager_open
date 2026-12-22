import json
import re
import time

from django.contrib.auth.decorators import login_required
from django.http import Http404, JsonResponse
from django.shortcuts import get_list_or_404, get_object_or_404, redirect, render
from django.template.loader import render_to_string
from django.urls import reverse
from django.views.decorators.csrf import csrf_protect
from django.views.decorators.http import require_GET, require_http_methods, require_POST

from ai_assistant.services.extractor import extract
from ai_assistant.services.receipt import prepare_receipt_card
from ai_assistant.services.feedback_eval import convert_feedback, own_extraction_feedback
from smart_suggestions.models import FAILURE_REASON_CHOICES
from ai_assistant.services.llm_client import LLMUnavailable, action_deadline
from ai_assistant.services.confirmation import confirm, cancel, CardNotFound
from ai_assistant.services.intent import ask, provenance, ConversationNotFound, format_periods
from ai_assistant.services.query_tools import parse_period, period_qs
from ai_assistant.services.review import SCOPE as REVIEW_SCOPE, explain_review, monthly_review
from bills.models import BillRecord
from bills.selectors import expense_qs
from bills.services.default_categories import CATEGORY_MODELS


def category_choices(user):
    return {kind: dict(model.objects.filter(user=user).order_by('name').values_list('code', 'name'))
            for kind, model in CATEGORY_MODELS.items()}


def card_display(cards, categories):
    directions = dict(BillRecord.BILL_TYPE_CHOICES)
    for card in cards:
        fields = card['fields']
        direction, code = fields.get('bill_type'), fields.get('category_code')
        card['direction_label'] = directions.get(direction, '待补充')
        card['category_label'] = categories.get(direction, {}).get(code, '待补充')


def json_body(request):
    try:
        body = json.loads(request.body)
        if not isinstance(body, dict): raise ValueError
        return body
    except (ValueError, UnicodeDecodeError):
        raise ValueError('请求必须为 JSON 对象。') from None


@login_required
@csrf_protect
@require_POST
def extract_view(request):
    try:
        data = json_body(request)
        followup = data.get('followup', False)
        if not isinstance(followup, bool):
            raise ValueError('补充标记必须为布尔值。')
        result = extract(request.user, data.get('text'), request.session, followup=followup)
        card_display(result['cards'], category_choices(request.user))
        result['cards_html'] = render_to_string('ai_assistant/cards.html', result, request=request)
        return JsonResponse(result)
    except LLMUnavailable:
        return JsonResponse({'code': 'LLM_UNAVAILABLE', 'message': 'AI 服务暂不可用，请稍后重试。'}, status=503)
    except ValueError as error:
        return JsonResponse({'field_errors': {'text': str(error)}}, status=422)


@login_required
@csrf_protect
@require_POST
def receipt_view(request):
    uploads = request.FILES.getlist('receipt')
    if len(uploads) != 1 or len(request.FILES) != 1:
        return JsonResponse({'message': '请上传单张 JPG 或 PNG 票据图片。'}, status=422)
    try:
        result = prepare_receipt_card(request.user, uploads[0], request.session)
        if not result['duplicate']:
            card_display(result['cards'], category_choices(request.user))
            result['cards_html'] = render_to_string('ai_assistant/cards.html', result, request=request)
        return JsonResponse(result)
    except LLMUnavailable:
        return JsonResponse({'message': '票据识别服务暂不可用，请稍后重试。'}, status=503)
    except ValueError as error:
        return JsonResponse({'message': str(error)}, status=422)


@login_required
def assistant_page(request):
    return render(request, 'ai_assistant/confirmation.html', {
        'category_choices': category_choices(request.user),
        'direction_choices': dict(BillRecord.BILL_TYPE_CHOICES),
    })


@login_required
@csrf_protect
@require_POST
def confirm_view(request):
    try:
        data = json_body(request)
        return JsonResponse(confirm(request.user, request.session, data.get('card_id'),
                                    data.get('client_token'), data.get('modifications', {})))
    except CardNotFound as error:
        return JsonResponse({'message': str(error)}, status=404)
    except ValueError as error:
        return JsonResponse({'field_errors': {'confirmation': str(error)}}, status=422)


@login_required
@csrf_protect
@require_POST
def cancel_view(request):
    try:
        data = json_body(request)
        return JsonResponse(cancel(request.user, request.session, data.get('card_id')))
    except CardNotFound as error:
        return JsonResponse({'message': str(error)}, status=404)
    except ValueError as error:
        return JsonResponse({'field_errors': {'card': str(error)}}, status=422)


@login_required
@csrf_protect
@require_POST
def ask_view(request):
    started = time.monotonic()
    try:
        with action_deadline():
            data = json_body(request)
            result = ask(request.user, data.get('question'), data.get('conversation_id'))
        result['elapsed_ms'] = round((time.monotonic() - started) * 1000, 3)
        if result.get('suggestion_id'):
            result['records_page_url'] = reverse('ai_assistant:records', args=[result['suggestion_id']]) + '?format=html'
        result['answer_html'] = render_to_string('ai_assistant/answer.html', {
            **result, 'question': data['question'], 'failure_reasons': FAILURE_REASON_CHOICES,
        }, request=request)
        response = JsonResponse(result)
    except LLMUnavailable:
        response = JsonResponse({'code': 'LLM_UNAVAILABLE', 'message': 'AI 服务暂不可用，请稍后重试。'}, status=503)
    except ConversationNotFound as error:
        response = JsonResponse({'message': str(error)}, status=404)
    except ValueError as error:
        response = JsonResponse({'field_errors': {'question': str(error)}}, status=422)
    response['Server-Timing'] = 'ask;dur=%.3f' % ((time.monotonic() - started) * 1000)
    return response


@login_required
@require_GET
def feedback_samples_view(request):
    samples = own_extraction_feedback(request.user).select_related('eval_sample').order_by('-pk')
    return render(request, 'ai_assistant/feedback_samples.html', {'samples': samples})


@login_required
@csrf_protect
@require_POST
def feedback_convert_view(request, sample_id):
    sample = get_object_or_404(own_extraction_feedback(request.user), pk=sample_id)
    convert_feedback(sample)
    return redirect('ai_assistant:feedback_samples')


@login_required
def records_view(request, suggestion_id):
    try:
        result = provenance(request.user, suggestion_id)
        if request.GET.get('format') == 'html':
            snapshot = result['query_snapshot']
            result['period_text'] = format_periods(snapshot.get('periods', {}))
            result['scope'] = snapshot.get('scope', '')
            return render(request, 'ai_assistant/records.html', result)
        return JsonResponse(result)
    except ConversationNotFound as error:
        return JsonResponse({'message': str(error)}, status=404)
    except ValueError as error:
        return JsonResponse({'message': str(error)}, status=422)


@login_required
@csrf_protect
@require_http_methods(['GET', 'POST'])
def review_view(request):
    review = monthly_review(request.user)
    if request.method == 'POST':
        review.update(explain_review(review))
    return render(request, 'ai_assistant/review.html', review)


@login_required
@require_GET
def review_records_view(request, month, category):
    if not re.fullmatch(r'[0-9]{4}-[0-9]{2}', month):
        raise Http404
    try:
        bounds = parse_period(month)
    except ValueError:
        raise Http404 from None
    records = get_list_or_404(period_qs(expense_qs(request.user), bounds).filter(category=category))
    names = category_choices(request.user)['expense']
    return render(request, 'ai_assistant/review_records.html',
                  dict(records=records, month=bounds[0], category_name=names.get(category, category),
                       scope=REVIEW_SCOPE))
