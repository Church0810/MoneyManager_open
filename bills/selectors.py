"""User-scoped bill query entry points shared by lists and reporting."""

from .models import BillRecord


def visible_bills(user):
    """Return the current user's bills that have not been soft-deleted."""
    return BillRecord.objects.filter(user=user, is_deleted=False)


def confirmed_bills(user):
    return visible_bills(user).filter(need_review=False)


def expense_qs(user):
    return confirmed_bills(user).filter(bill_type='expense')


def income_qs(user):
    return confirmed_bills(user).filter(bill_type='income')
