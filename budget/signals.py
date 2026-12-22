from django.db import transaction
from django.db.models.signals import post_save, post_delete
from django.dispatch import receiver
from bills.models import BillRecord
from ai_assistant.hooks import budget_recalculation_requested
from budget.services import recalculate_user


@receiver(budget_recalculation_requested, dispatch_uid='budget.recalculate')
def recalculate(sender, user_id, **kwargs):
    return recalculate_user(user_id)


@receiver(post_save, sender=BillRecord, dispatch_uid='budget.bill_saved')
@receiver(post_delete, sender=BillRecord, dispatch_uid='budget.bill_deleted')
def bill_changed(sender, instance, raw=False, created=False, **kwargs):
    if raw or created and instance.record_type == 'ai': return
    user_id, bill_id = instance.user_id, instance.pk
    transaction.on_commit(lambda: budget_recalculation_requested.send(
        sender=bill_changed, user_id=user_id, bill_id=bill_id))
