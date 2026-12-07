from django.db.models.signals import post_delete, post_save
from django.dispatch import receiver

from app.models.finance import BankTransaction
from app.services import cash_flows


@receiver(post_save, sender=BankTransaction)
def bank_cash_flow(sender, instance, raw=False, **kwargs):
    if not raw:
        cash_flows.sync_bank(instance)


@receiver(post_delete, sender=BankTransaction)
def bank_cash_flow_deleted(sender, instance, **kwargs):
    cash_flows.remove('bank', instance.pk)
