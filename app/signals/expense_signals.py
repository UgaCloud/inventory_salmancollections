from django.db.models.signals import post_delete, post_save
from django.dispatch import receiver

from app.models.expense import Expense
from app.services import cash_flows


@receiver(post_save, sender=Expense)
def expense_cash_flow(sender, instance, raw=False, **kwargs):
    if not raw:
        cash_flows.sync_expense(instance)


@receiver(post_delete, sender=Expense)
def expense_cash_flow_deleted(sender, instance, **kwargs):
    cash_flows.remove('expense', instance.pk)
