from django import template
from django.urls import reverse

register = template.Library()


@register.simple_tag(takes_context=True)
def primary_navigation(context):
    request = context['request']
    match = request.resolver_match
    view = match.view_name if match else ''
    group = {
        'analytics:dashboard': 'dashboard',
        'analytics:overview': 'analysis',
        'analytics:financial_standard': 'analysis',
        'analytics:imported_bills': 'bills',
        'bills:manual_entry': 'manual',
        'bills:import_bill': 'bills',
        'ai_assistant:page': 'ai',
        'ai_assistant:feedback_samples': 'ai',
        'ai_assistant:records': 'ai',
        'ai_assistant:review': 'review',
        'ai_assistant:review_records': 'review',
        'admin_panel': 'admin',
        'profile': 'profile',
        'dashboard': 'dashboard',
    }.get(view, match.namespace if match else '')
    items = [
        ('bills', '账单', 'fa-list', 'analytics:imported_bills'),
        ('manual', '手工记账', 'fa-pen', 'bills:manual_entry'),
        ('ai', 'AI 记账', 'fa-robot', 'ai_assistant:page'),
        ('analysis', '分析', 'fa-chart-bar', 'analytics:overview'),
        ('budget', '预算', 'fa-wallet', 'budget:budget_list'),
        ('dashboard', '仪表盘', 'fa-th-large', 'analytics:dashboard'),
        ('review', '月度复盘', 'fa-calendar-check', 'ai_assistant:review'),
        ('notes', '小记', 'fa-comment-dots', 'notes:note_list'),
        ('smart_suggestions', '建议', 'fa-bell', 'smart_suggestions:suggestion_list'),
        ('profile', '个人中心', 'fa-user-circle', 'profile'),
    ]
    if request.user.is_staff or request.user.is_superuser:
        items.append(('admin', '管理后台', 'fa-user-shield', 'admin_panel'))
    return [
        {'label': label, 'icon': icon, 'url': reverse(route),
         'current': ('page' if route == view else 'location') if key == group else ''}
        for key, label, icon, route in items
    ]
