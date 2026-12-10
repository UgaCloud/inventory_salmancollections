"""
Keep cash flow entries in step with the records they come from
(see app/services/cash_flows.py). Expenses: expense_signals.py; bank
transactions: bank_signals.py.
"""
from django.db.models.signals import post_delete, post_save
from django.dispatch import receiver

from app.models.customers import Payment, PaymentAllocation
from app.models.transactions import PurchaseOrder, Sales
from app.services import cash_flows


@receiver(post_save, sender=Sales)
def sale_cash_flow(sender, instance, raw=False, **kwargs):
    if not raw:
        cash_flows.sync_sale(instance)


@receiver(post_delete, sender=Sales)
def sale_cash_flow_deleted(sender, instance, **kwargs):
    cash_flows.remove('sale', instance.pk)
    cash_flows.remove('sale_cancel', instance.pk)


@receiver(post_save, sender=Payment)
def payment_cash_flow(sender, instance, raw=False, **kwargs):
    if not raw:
        cash_flows.sync_payment(instance)


@receiver(post_delete, sender=Payment)
def payment_cash_flow_deleted(sender, instance, **kwargs):
    cash_flows.remove('payment', instance.pk)


def _allocation_changed(allocation):
    # The payment's store split and the sale's "paid at sale" both depend on it
    payment = Payment.objects.filter(pk=allocation.payment_id).first()
    if payment:
        cash_flows.sync_payment(payment)
    sale = Sales.objects.filter(pk=allocation.sale_id).first()
    if sale:
        cash_flows.sync_sale(sale)


@receiver(post_save, sender=PaymentAllocation)
def allocation_saved(sender, instance, raw=False, **kwargs):
    if not raw:
        _allocation_changed(instance)


@receiver(post_delete, sender=PaymentAllocation)
def allocation_deleted(sender, instance, **kwargs):
    _allocation_changed(instance)


@receiver(post_save, sender=PurchaseOrder)
def purchase_cash_flow(sender, instance, raw=False, **kwargs):
    if not raw:
        cash_flows.sync_purchase(instance)


@receiver(post_delete, sender=PurchaseOrder)
def purchase_cash_flow_deleted(sender, instance, **kwargs):
    cash_flows.remove('purchase', instance.pk)


@receiver(post_save, sender='app.SupplierPayment')
def supplier_payment_cash_flow(sender, instance, raw=False, **kwargs):
    if not raw:
        cash_flows.sync_supplier_payment(instance)


@receiver(post_delete, sender='app.SupplierPayment')
def supplier_payment_cash_flow_deleted(sender, instance, **kwargs):
    cash_flows.remove('supplier_payment', instance.pk)
