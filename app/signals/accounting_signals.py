"""
Keep the journal in step with the records it is generated from
(app/services/accounting.py). Sales returns post from
app/services/sales_returns.py, after their items exist.
"""
from django.db.models.signals import post_delete, post_save
from django.dispatch import receiver

from app.services import accounting


def _on_save(sender, sync):
    def handler(sender, instance, raw=False, **kwargs):
        if not raw:
            sync(instance)
    post_save.connect(handler, sender=sender, weak=False, dispatch_uid=f'journal-save-{sender}')


def _on_delete(sender, *sources, key=lambda i: i.pk):
    def handler(sender, instance, **kwargs):
        for source in sources:
            accounting.remove(source, key(instance))
    post_delete.connect(handler, sender=sender, weak=False, dispatch_uid=f'journal-delete-{sender}')


_on_save('app.Sales', accounting.sync_sale)
_on_delete('app.Sales', 'sale', 'sale_cancel')
_on_save('app.Payment', accounting.sync_payment)
_on_delete('app.Payment', 'payment')
_on_save('app.PurchaseOrder', accounting.sync_purchase)
_on_delete('app.PurchaseOrder', 'purchase')
_on_save('app.SupplierPayment', accounting.sync_supplier_payment)
_on_delete('app.SupplierPayment', 'supplier_payment')
_on_save('app.Expense', accounting.sync_expense)
_on_delete('app.Expense', 'expense')
_on_save('app.BankTransaction', accounting.sync_bank)
_on_delete('app.BankTransaction', 'bank')
_on_save('app.BankAccount', accounting.sync_bank_opening)
_on_delete('app.BankAccount', 'bank_opening')
_on_save('app.StoreLocation', accounting.sync_till_float)
_on_delete('app.StoreLocation', 'till_float')
_on_save('app.StockAdjustment', accounting.sync_stock_adjustment)
_on_delete('app.StockAdjustment', 'stock_adjustment')
_on_save('app.DisplayPour', accounting.sync_display_pour)
_on_delete('app.DisplayPour', 'display_pour')


@receiver(post_save, sender='app.StockMovement', dispatch_uid='journal-opening-stock')
def opening_stock_saved(sender, instance, raw=False, **kwargs):
    if not raw and instance.transaction_type == 'Initial Stock':
        accounting.sync_opening_stock(instance)


@receiver(post_delete, sender='app.StockMovement', dispatch_uid='journal-opening-stock-del')
def opening_stock_deleted(sender, instance, **kwargs):
    if instance.transaction_type == 'Initial Stock':
        accounting.remove('opening_stock', instance.pk)


def _resync_sale(sale_id):
    from app.models.transactions import Sales
    sale = Sales.objects.filter(pk=sale_id).first()
    if sale:
        accounting.sync_sale(sale)


# A sale's cost of goods comes from its lines; what was paid at the sale
# depends on later payments allocated to it
@receiver(post_save, sender='app.SalesItem', dispatch_uid='journal-salesitem-save')
@receiver(post_delete, sender='app.SalesItem', dispatch_uid='journal-salesitem-delete')
def sales_item_changed(sender, instance, raw=False, **kwargs):
    if not raw:
        _resync_sale(instance.order_id)


@receiver(post_save, sender='app.PaymentAllocation', dispatch_uid='journal-allocation-save')
@receiver(post_delete, sender='app.PaymentAllocation', dispatch_uid='journal-allocation-delete')
def allocation_changed(sender, instance, raw=False, **kwargs):
    if not raw:
        _resync_sale(instance.sale_id)


# The bank opening entry is dated the account's first transaction
@receiver(post_save, sender='app.BankTransaction', dispatch_uid='journal-bank-opening-date')
@receiver(post_delete, sender='app.BankTransaction', dispatch_uid='journal-bank-opening-date-del')
def bank_opening_date(sender, instance, raw=False, **kwargs):
    from app.models.finance import BankAccount
    if not raw:
        account = BankAccount.objects.filter(pk=instance.bank_account_id).first()
        if account:
            accounting.sync_bank_opening(account)
