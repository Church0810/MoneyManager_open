from django.shortcuts import render, get_object_or_404, redirect
from django.core.paginator import Paginator
from django.db import transaction
from django.urls import reverse
from django.contrib.auth.decorators import login_required
from django.http import Http404, JsonResponse
from .services.suggestion_engine import SuggestionEngine
from .models import FAILURE_REASON_CHOICES, Suggestion, SuggestionFeedback, Conversation
from datetime import datetime
from django.views.decorators.cache import never_cache
from django.views.decorators.csrf import csrf_exempt, csrf_protect, ensure_csrf_cookie
from django.views.decorators.http import require_GET, require_POST, require_http_methods
import json
import logging

from ai_assistant.services.extractor import local_today
from bills.selectors import confirmed_bills
from budget.models import Budget
from .services import workspace

# 配置日志
logger = logging.getLogger(__name__)
logger.setLevel(logging.INFO)


def _conversation_url(conversation):
    return f"{reverse('smart_suggestions:suggestion_list')}?conv_id={conversation.pk}#suggestion-report"


def _user_conversation(user, identifier):
    if not (identifier.isascii() and identifier.isdecimal() and len(identifier) <= 19
            and 0 < int(identifier) <= 2**63 - 1):
        raise Http404
    return get_object_or_404(Conversation, user=user, pk=identifier)


@login_required
@csrf_protect
@require_http_methods(['GET', 'POST'])
@ensure_csrf_cookie
def suggestion_list(request):
    conversations = Conversation.objects.filter(user=request.user).order_by('-updated_at', '-pk')
    identifier = request.GET.get('conv_id')
    if identifier is not None:
        conversation = _user_conversation(request.user, identifier)
    else:
        today_start = datetime.combine(local_today(), datetime.min.time())
        conversation = conversations.filter(created_at__gte=today_start).order_by('-created_at', '-pk').first()
    error = ''
    form = {'topic': 'checkup', 'question': workspace.PRESETS['checkup'][1], 'time_range': 'this_month'}
    if request.method == 'POST':
        form.update({key: request.POST.get(key, '') for key in (
            'topic', 'question', 'time_range', 'income_category', 'expense_category',
            'budget_period', 'start_date', 'end_date')})
        try:
            action = request.POST.get('report_action')
            previous = None
            if action:
                identifier = request.POST.get('report_id', '')
                if not (identifier.isascii() and identifier.isdecimal() and 0 < len(identifier) <= 19
                        and 0 < int(identifier) <= 2**63 - 1):
                    raise Http404
                previous = get_object_or_404(Suggestion, pk=identifier, user=request.user, source='workspace')
                if not isinstance(previous.query_snapshot, dict) or previous.query_snapshot.get('kind') != workspace.SNAPSHOT:
                    raise Http404
                conversation = previous.conversation
                form = workspace.replay(previous, action, local_today())
            result, bill_ids = workspace.analyze(request.user, form)
        except ValueError as exc:
            error = str(exc)
        else:
            filters = result['filters']
            content = [result['summary']] if result.get('summary') else []
            content.extend(row['title'] + '：' + row['evidence'] for row in result['findings'])
            content.extend(result['notes'])
            with transaction.atomic():
                if action and action != 'refresh' and previous.conversation_id:
                    conversation = get_object_or_404(Conversation.objects.select_for_update(),
                                                     user=request.user, pk=previous.conversation_id)
                    conversation.save(update_fields=['updated_at'])
                else:
                    conversation = Conversation.objects.create(user=request.user, title=result['title'])
                Suggestion.objects.create(
                    user=request.user, conversation=conversation, content='\n'.join(content),
                    user_query=form['question'], source='workspace', suggestion_type={
                        'checkup': 'other', 'budget': 'budget', 'anomaly': 'expense',
                        workspace.MAX_EXPENSE: 'expense',
                        **dict.fromkeys(workspace.EXPENSE_ANSWERS, 'expense'),
                        workspace.BUDGET_REMAINING: 'budget', workspace.INCOME: 'income', workspace.BALANCE: 'other',
                    }[result['topic']],
                    time_range=filters['time_range'], start_date=result['start'], end_date=result['end'],
                    income_types=[filters['income_category']] if filters['income_category'] else [],
                    expense_categories=[filters['expense_category']] if filters['expense_category'] else [],
                    budget_periods=[filters['budget_period']] if filters['budget_period'] else [],
                    related_bill_ids=bill_ids, query_snapshot=result,
                )
            return redirect(_conversation_url(conversation))
    reports = []
    if conversation:
        for item in conversation.suggestions.filter(user=request.user).order_by('created_at', 'pk'):
            snapshot = item.query_snapshot
            report = snapshot if isinstance(snapshot, dict) and snapshot.get('kind') == workspace.SNAPSHOT else None
            reports.append((item, report))
    income, expense = workspace.categories(request.user)
    budget_ids = {row['budget_id'] for _, report in reports if report
                  for row in report['findings'] if row['kind'] == 'budget'}
    return render(request, 'smart_suggestions/suggestion_list.html', {
        'reports': reports, 'selected_conversation': conversation, 'form': form, 'error': error,
        'range_choices': workspace.RANGES.items(), 'income_choices': income.items(), 'expense_choices': expense.items(),
        'budget_choices': Budget.PERIOD_CHOICES, 'feedback_reasons': FAILURE_REASON_CHOICES,
        'history_conversations': conversations[:6], 'today': local_today(),
        'valid_budgets': set(Budget.objects.filter(user=request.user, pk__in=budget_ids).values_list('pk', flat=True)),
        'presets': workspace.PRESETS.items(),
    }, status=400 if error else 200)


@login_required
@require_GET
@never_cache
def workspace_records(request, suggestion_id):
    suggestion = get_object_or_404(Suggestion, pk=suggestion_id, user=request.user)
    snapshot = suggestion.query_snapshot
    if not isinstance(snapshot, dict) or snapshot.get('kind') != workspace.SNAPSHOT:
        return render(request, 'smart_suggestions/workspace_records.html', {'legacy': True}, status=404)
    groups = workspace.evidence_groups(snapshot)
    key = request.GET.get('scope')
    group = next((entry for entry in groups if entry['key'] == key), None) if key is not None else (
        next((entry for entry in groups if entry['key'] == 'all'), None) or next(iter(groups), None))
    if group is None:
        raise Http404
    ids = suggestion.related_bill_ids
    signature = snapshot.get('bill_signature')
    finding = None
    if group['key'].startswith('finding-'):
        finding = snapshot['findings'][int(group['key'].split('-')[1]) - 1]
        if 'bill_ids' in finding:
            ids, signature = finding['bill_ids'], finding['signature']
    full_scope = workspace.group_bills(request.user, snapshot, group)
    records = full_scope.filter(pk__in=ids).order_by('-trade_time', '-pk')
    if finding and 'bill_ids' in finding:
        changed = signature != workspace.bill_signature(full_scope)
    elif signature:
        overall_groups = [entry for entry in groups if entry['key'] == 'all']
        base = overall_groups[0] if overall_groups else groups[0]
        current = workspace.group_bills(request.user, snapshot, base)
        if snapshot['topic'] == workspace.MAX_EXPENSE:
            latest_pk = current.order_by('-amount', '-trade_time', '-pk').values_list('pk', flat=True).first()
            current = current.filter(pk=latest_pk)
        changed = signature != workspace.bill_signature(
            confirmed_bills(request.user).filter(pk__in=ids) if snapshot['topic'] == workspace.BUDGET_REMAINING else current)
    else:
        changed = key is None and records.count() != snapshot['count']
    budget_id = finding.get('budget_id') if finding else None
    if budget_id:
        current_budget = Budget.objects.filter(pk=budget_id, user=request.user, category__user=request.user).first()
        changed |= not current_budget or ('budget_amount' in finding and
            (workspace.money(current_budget.amount) != finding['budget_amount'] or
             current_budget.start_date.isoformat() != finding['start'] or
             current_budget.end_date.isoformat() != finding.get('budget_end')))
    page = Paginator(records.only('id', 'bill_type', 'trade_time', 'category', 'amount', 'counterparty'), 20).get_page(request.GET.get('page'))
    income, expense = workspace.categories(request.user)
    template = ('smart_suggestions/_workspace_evidence.html' if request.GET.get('panel') == '1'
                else 'smart_suggestions/workspace_records.html')
    return render(request, template, {
        'snapshot': snapshot, 'report_url': _conversation_url(suggestion.conversation) if suggestion.conversation else '',
        'page': page, 'changed': changed, 'group': group, 'groups': groups, 'suggestion': suggestion,
        'show_original_count': key is None and snapshot['topic'] != workspace.BUDGET_REMAINING,
        'records': [(entry, (income if entry.bill_type == 'income' else expense).get(entry.category, '未分类'))
                    for entry in page.object_list],
    })


@login_required
@csrf_exempt
def generate_suggestions(request):
    """生成智能建议并存入会话"""
    if request.method == 'POST':
        try:
            # 解析请求数据
            data = json.loads(request.body)
            指令 = data.get('指令', '生成智能建议')
            force_update = data.get('force_update', False)
            
            # 解析日期范围
            start_date_str = data.get('start_date')
            end_date_str = data.get('end_date')
            
            start_date = None
            end_date = None
            
            try:
                if start_date_str:
                    start_date_str = start_date_str.replace('Z', '+00:00')
                    start_date = datetime.fromisoformat(start_date_str)
                if end_date_str:
                    end_date_str = end_date_str.replace('Z', '+00:00')
                    end_date = datetime.fromisoformat(end_date_str)
            except Exception:
                try:
                    if start_date_str:
                        start_date = datetime.strptime(start_date_str, '%Y/%m/%d')
                    if end_date_str:
                        end_date = datetime.strptime(end_date_str, '%Y/%m/%d')
                except Exception:
                    pass
            
            income_types = data.get('income_types', [])
            expense_categories = data.get('expense_categories', [])
            budget_types = data.get('budget_types', [])
            budget_periods = data.get('budget_periods', [])
            savings_periods = data.get('savings_periods', [])
            time_range = data.get('time_range', None)

            # --- 缓存检查逻辑 (针对本月简报) ---
            if not force_update and time_range == 'this_month' and not income_types and not expense_categories:
                today_start = datetime.now().replace(hour=0, minute=0, second=0, microsecond=0)
                cached_conv = Conversation.objects.filter(
                    user=request.user,
                    title='本月财务简报',
                    created_at__gte=today_start
                ).first()
                
                if cached_conv:
                    cached_suggestions = cached_conv.suggestions.all()
                    return JsonResponse({
                        'success': True,
                        'is_cached': True,
                        'conversation_id': cached_conv.id,
                        'suggestions': [{
                            'id': s.id,
                            'type': s.suggestion_type,
                            'title': '今日已为您生成的智能建议',
                            'content': s.content,
                            'source': s.source,
                            'created_at': s.created_at.isoformat(),
                            'is_read': s.is_read
                        } for s in cached_suggestions]
                    })
            # ----------------------
            
            # 调用建议引擎
            engine = SuggestionEngine(request.user)
            suggestions = engine.generate_suggestions(
                指令,
                start_date=start_date,
                end_date=end_date,
                income_types=income_types,
                expense_categories=expense_categories,
                budget_types=budget_types,
                budget_periods=budget_periods,
                savings_periods=savings_periods,
                time_range=time_range
            )
            
            if not isinstance(suggestions, list):
                suggestions = [suggestions]
            
            # 创建新会话
            conv_title = 指令 if 指令 and 指令 != '生成智能建议' else '智能财务建议'
            # 只有在没有显式指令且是默认本月简报时才使用“本月财务简报”
            if not 指令 or 指令 == '生成智能建议':
                if time_range == 'this_month' and not income_types and not expense_categories:
                    conv_title = '本月财务简报'
            
            conversation = Conversation.objects.create(
                user=request.user,
                title=conv_title
            )

            # 保存建议并关联会话
            saved_suggestions = []
            for suggestion in suggestions:
                saved_suggestion = Suggestion.objects.create(
                    user=request.user,
                    conversation=conversation,
                    user_query=指令,
                    suggestion_type=suggestion.get('type', 'other'),
                    content=suggestion.get('content', '暂无建议内容'),
                    source=suggestion.get('source', 'internal'),
                    time_range=time_range,
                    start_date=start_date.date() if start_date else None,
                    end_date=end_date.date() if end_date else None,
                    income_types=income_types,
                    expense_categories=expense_categories,
                    budget_types=budget_types,
                    budget_periods=budget_periods,
                    savings_periods=savings_periods
                )
                saved_suggestions.append({
                    'id': saved_suggestion.id,
                    'user_query': saved_suggestion.user_query,
                    'type': saved_suggestion.suggestion_type,
                    'title': suggestion.get('title', '智能财务建议'),
                    'content': saved_suggestion.content,
                    'source': saved_suggestion.source,
                    'created_at': saved_suggestion.created_at.isoformat(),
                    'is_read': saved_suggestion.is_read
                })
            
            return JsonResponse({
                'success': True,
                'conversation_id': conversation.id,
                'conversation_title': conversation.title,
                'suggestions': saved_suggestions
            })
        except Exception as e:
            logger.error(f"生成建议错误：{e}")
            return JsonResponse({'success': False, 'error': str(e)})

    return JsonResponse({'success': False, 'error': 'Method not allowed'}, status=405)


@login_required
def get_suggestions(request):
    """获取会话列表或建议详情/列表"""
    conversation_id = request.GET.get('conversation_id')
    
    if conversation_id:
        conversation = get_object_or_404(Conversation, id=conversation_id, user=request.user)
        suggestions = conversation.suggestions.all().order_by('created_at')
        
        suggestion_list = []
        for suggestion in suggestions:
            suggestion_list.append({
                'id': suggestion.id,
                'user_query': suggestion.user_query,
                'type': suggestion.suggestion_type,
                'type_display': suggestion.get_suggestion_type_display(),
                'content': suggestion.content,
                'source': suggestion.source,
                'created_at': suggestion.created_at.isoformat(),
                'is_read': suggestion.is_read,
            })
        
        return JsonResponse({
            'success': True,
            'conversation_id': conversation.id,
            'conversation_title': conversation.title,
            'suggestions': suggestion_list
        })
    
    # 如果没有 conversation_id，则返回分页的会话列表（供历史档案页使用）
    try:
        page = int(request.GET.get('page', 1))
        sort = request.GET.get('sort', 'newest')
        
        conversations_query = Conversation.objects.filter(user=request.user)
            
        # 排序
        if sort == 'oldest':
            conversations_query = conversations_query.order_by('created_at')
        else:
            conversations_query = conversations_query.order_by('-updated_at')
            
        # 分页
        page_size = 10
        total = conversations_query.count()
        start = (page - 1) * page_size
        end = start + page_size
        conversations = conversations_query[start:end]
        
        conv_list = []
        for c in conversations:
            # 获取该会话下的建议数量和类型预览
            suggestions = c.suggestions.all()
            types = list(set([s.get_suggestion_type_display() for s in suggestions]))
            
            conv_list.append({
                'id': c.id,
                'title': c.title,
                'created_at': c.created_at.isoformat(),
                'updated_at': c.updated_at.isoformat(),
                'suggestion_count': suggestions.count(),
                'types': types[:3], # 最多显示3个类型
                'preview': suggestions.first().content[:100] if suggestions.exists() else ""
            })
            
        return JsonResponse({
            'success': True,
            'conversations': conv_list,
            'total': total,
            'page': page
        })
    except Exception as e:
        logger.error(f"获取会话列表错误：{e}")
        return JsonResponse({'success': False, 'error': str(e)})


@login_required
@csrf_protect
@require_POST
def conversation_manage(request, conversation_id):
    """Rename or remove only the current user's report."""
    conversation = get_object_or_404(Conversation, id=conversation_id, user=request.user)
    try:
        data = json.loads(request.body)
        if not isinstance(data, dict):
            raise ValueError
    except (ValueError, UnicodeDecodeError):
        return JsonResponse({'success': False, 'error': '请求格式不正确。'}, status=400)
    if data.get('action') == 'edit':
        title = data.get('title')
        if not isinstance(title, str) or not 1 <= len(title.strip()) <= 200:
            return JsonResponse({'success': False, 'error': '标题须为 1 至 200 字。'}, status=400)
        conversation.title = title.strip()
        conversation.save(update_fields=['title', 'updated_at'])
        return JsonResponse({'success': True, 'title': conversation.title})
    if data.get('action') == 'delete':
        conversation.delete()
        return JsonResponse({'success': True})
    return JsonResponse({'success': False, 'error': '不支持此操作。'}, status=400)


@login_required
def mark_as_read(request, suggestion_id):
    """标记建议为已读"""
    try:
        suggestion = Suggestion.objects.get(id=suggestion_id, user=request.user)
        suggestion.is_read = True
        suggestion.save()
        return JsonResponse({'success': True})
    except Suggestion.DoesNotExist:
        return JsonResponse({'success': False, 'error': '建议不存在'}, status=404)
    except Exception as e:
        return JsonResponse({'success': False, 'error': str(e)}, status=500)


@login_required
@csrf_protect
@require_POST
def submit_feedback(request):
    try:
        data = json.loads(request.body)
        if not isinstance(data, dict):
            raise ValueError
        suggestion_id = data.get('suggestion_id')
        if type(suggestion_id) is not int or not 0 < suggestion_id <= 2**63 - 1:
            raise ValueError
        feedback_type = data.get('feedback_type')
        reason = data.get('failure_reason', '')
        comment = data.get('comment', '')
        if not all(isinstance(value, str) for value in (feedback_type, reason, comment)):
            raise ValueError
        feedback_type = {'helpful': 'useful', 'not_helpful': 'not_useful'}.get(feedback_type, feedback_type)
        if feedback_type not in dict(SuggestionFeedback.FEEDBACK_TYPE_CHOICES):
            raise ValueError
        if reason and reason not in dict(FAILURE_REASON_CHOICES):
            return JsonResponse({'error': '请选择有效的失败归因。'}, status=400)
    except (ValueError, UnicodeDecodeError):
        return JsonResponse({'error': '反馈参数无效。'}, status=400)
    suggestion = Suggestion.objects.filter(pk=suggestion_id, user=request.user).first()
    if suggestion is None:
        return JsonResponse({'error': '建议不存在。'}, status=404)
    comment = comment.strip()
    if suggestion.source == 'ai_assistant' and feedback_type == 'not_useful' and not comment:
        return JsonResponse({'error': '请选择「没用」并填写说明。'}, status=400)
    feedback = SuggestionFeedback.objects.create(
        suggestion=suggestion, user=request.user, feedback_type=feedback_type,
        comment=comment, failure_reason=reason,
    )
    return JsonResponse({'success': True, 'feedback_id': feedback.pk})


@login_required
def chat_view(request):
    """聊天式智能建议"""
    if request.method == 'POST':
        try:
            # 解析请求数据
            data = json.loads(request.body)
            message = data.get('message', '')
            
            # 调用建议引擎生成建议
            engine = SuggestionEngine(request.user)
            # 使用用户消息作为指令生成建议
            suggestions = engine.generate_suggestions(message)
            
            # 如果有生成的建议，使用第一个建议的内容作为回复
            if suggestions:
                # 如果suggestions是列表，取第一个建议的内容
                if isinstance(suggestions, list) and suggestions:
                    # 格式化建议，使其更友好易读
                    response_content = ""
                    for i, suggestion in enumerate(suggestions):
                        title = suggestion.get('title', f'建议{i+1}')
                        content = suggestion.get('content', '')
                        response_content += f"**{title}**\n{content}\n\n"
                else:
                    response_content = str(suggestions)
                
                # 保存建议到数据库（只保存第一条）
                first_suggestion = suggestions[0] if isinstance(suggestions, list) and suggestions else suggestions
                Suggestion.objects.create(
                    user=request.user,
                    user_query=message,
                    suggestion_type=first_suggestion.get('type', 'other'),
                    content=response_content,
                    source=first_suggestion.get('source', 'tongyi')
                )
            else:
                response_content = "抱歉，暂时无法为您生成相关建议。"
            
            return JsonResponse({
                'success': True,
                'response': response_content
            })
        except Exception as e:
            # 记录详细错误日志，包括堆栈信息
            import traceback
            error_msg = f"聊天式智能建议错误：{e}\n{traceback.format_exc()}"
            print(error_msg)
            return JsonResponse({
                'success': True,
                'response': "抱歉，生成建议时出错了，将为您提供基础建议。"
            })
    
    return JsonResponse({
        'success': False,
        'error': 'Method not allowed'
    }, status=405)


@login_required
def history_list(request):
    """历史建议列表页"""
    oldest = request.GET.get('sort') == 'oldest'
    conversations = Conversation.objects.filter(user=request.user).order_by(
        *('created_at', 'pk') if oldest else ('-updated_at', '-pk'))
    page = Paginator(conversations, 10).get_page(request.GET.get('page'))
    return render(request, 'smart_suggestions/history_list.html', {'page': page, 'oldest': oldest})


@login_required
def history_detail(request, suggestion_id):
    """历史建议详情页"""
    try:
        suggestion = Suggestion.objects.get(id=suggestion_id, user=request.user)
        
        if suggestion.source == 'workspace' and suggestion.conversation_id:
            conversation = get_object_or_404(Conversation, pk=suggestion.conversation_id, user=request.user)
            return redirect(_conversation_url(conversation))

        # 如果建议未读，标记为已读
        if not suggestion.is_read:
            suggestion.is_read = True
            suggestion.save()
            
        return render(request, 'smart_suggestions/history_detail.html', {
            'suggestion': suggestion
        })
    except Suggestion.DoesNotExist:
        # 不存在或不属于当前用户时明确拒绝。
        return render(request, 'smart_suggestions/history_list.html', {
            'error': '建议不存在'
        }, status=404)
