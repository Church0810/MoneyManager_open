from datetime import date
from django import template
from budget.models import Budget
from budget.services import budget_state

register = template.Library()


@register.inclusion_tag('budget/warnings.html')
def budget_warnings(user):
    if not user.is_authenticated: return {'states': []}
    today = date.today()
    return {'states': [budget_state(b, today) for b in Budget.objects.filter(
        user=user, is_active=True, start_date__lte=today, end_date__gte=today).select_related('category')]}


@register.inclusion_tag('budget/warnings.html')
def budget_warning(budget):
    return {'states': [budget_state(budget)]}


@register.simple_tag
def budget_display_state(budget):
    return budget_state(budget)
