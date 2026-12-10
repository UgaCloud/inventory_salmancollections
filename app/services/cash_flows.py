"""
Cash flow = money actually received or paid, tagged with how it was paid.

Every entry is generated from a source record (CashFlow.source/source_id) and
rewritten whenever that record changes, so the two never drift:

  sale         + what was paid when the sale was made (not the sale total:
                 a credit sale's unpaid part is not money in). Dated the sale
                 date, in the sale's store and payment method.
  sale_cancel  - what had been paid on a sale that was later cancelled
                 (treated as refunded). Dated the day it was cancelled.
  payment      + a customer's later payment (not a sale's own payment, which
                 is in its "sale" entry), in the store that received it.
                 Older payments have no store: they're split over the stores
                 of the sales they paid off (anything not allocated goes with
                 the store that got most of it), or have no store at all.
  purchase     - what was paid to the supplier when the purchase order was
                 placed (PurchaseOrder.amount_paid).
  supplier_payment
               - a later payment to a supplier (SupplierPayment), in the
                 store and payment method it was paid from.
  expense      - the expense amount.
  bank         deposits / withdrawals and other bank transactions, in the
               "Bank" payment method. Cash moved between a store's till and
               the bank is recorded twice (out of one method, into the
               other), so it doesn't change the business total.

Use sync_*() after changing a source record; the signals in
app/signals/finance_signals.py do this for normal saves and deletes.
`manage.py rebuild_cash_flows` regenerates every entry from scratch.
"""
from decimal import Decimal

from django.db.models import Sum
from django.utils import timezone

D0 = Decimal(0)


def _method(name):
    from app.models.finance import PaymentMethod
    return PaymentMethod.objects.filter(name__iexact=name).first()


def _local_date(dt):
    return timezone.localtime(dt).date() if dt else timezone.localdate()


def _replace(source, source_id, entries):
    """Make the entries of one source record exactly `entries` (dicts)."""
    from app.models.finance import CashFlow
    existing = list(CashFlow.objects.filter(source=source, source_id=source_id).order_by('id'))
    entries = [e for e in entries if e['amount']]
    for i, data in enumerate(entries):
        cf = existing[i] if i < len(existing) else CashFlow(source=source, source_id=source_id)
        for key, value in data.items():
            setattr(cf, key, value)
        cf.amount = Decimal(cf.amount).quantize(Decimal(1))
        cf.save()
    for cf in existing[len(entries):]:
        cf.delete()


def remove(source, source_id):
    _replace(source, source_id, [])


# ── Sales ────────────────────────────────────────────────────────────────

def paid_at_sale(sale):
    """Amount paid when the sale was made (later payments are allocations)."""
    from app.models.customers import PaymentAllocation
    later = PaymentAllocation.objects.filter(sale=sale).exclude(
        payment__reference=sale.receipt_no).aggregate(t=Sum('amount'))['t'] or 0
    return max(Decimal(sale.amount_paid or 0) - Decimal(later), D0)


def sync_sale(sale):
    user = str(sale.recorded_by or '')
    _replace('sale', sale.pk, [dict(
        store=sale.store, date=sale.sale_date, amount=paid_at_sale(sale), transaction_type='SALE',
        reference=sale.receipt_no, user=user, payment_method=sale.payment_method,
        note=f'Paid at sale {sale.receipt_no}')])
    refund = []
    if sale.is_cancelled:
        refund = [dict(
            store=sale.store, date=_local_date(sale.cancelled_at), amount=-Decimal(sale.amount_paid or 0),
            transaction_type='REFUND', reference=f'{sale.receipt_no}-CANCEL',
            user=str(sale.cancelled_by or user), payment_method=sale.payment_method,
            note=f'Refund for cancelled sale {sale.receipt_no}')]
    _replace('sale_cancel', sale.pk, refund)


# ── Customers' later payments ────────────────────────────────────────────

def is_sale_payment(payment):
    """The payment made at a sale (reference = its receipt) is in the sale entry."""
    from app.models.transactions import Sales
    return bool(payment.reference) and Sales.objects.filter(receipt_no=payment.reference).exists()


def payment_store_split(payment):
    """[(store or None, amount)] for a later customer payment."""
    if payment.store_id:
        return [(payment.store, Decimal(payment.amount or 0))]
    # Older payments don't say which store took them: use the stores of the
    # sales they paid off
    allocations = list(payment.allocations.select_related('sale__store'))
    total = Decimal(payment.amount or 0)
    if not allocations:
        return [(None, total)]
    by_store = {}
    for a in allocations:
        by_store.setdefault(a.sale.store, D0)
        by_store[a.sale.store] += Decimal(a.amount)
    remainder = total - sum(by_store.values(), D0)
    if remainder:
        main = max(allocations, key=lambda a: a.amount).sale.store
        by_store[main] += remainder
    return list(by_store.items())


def sync_payment(payment):
    if is_sale_payment(payment):
        remove('payment', payment.pk)
        return
    who = str(payment.customer) if payment.customer_id else ''
    _replace('payment', payment.pk, [dict(
        store=store, date=_local_date(payment.payment_date), amount=amount, transaction_type='PAYMENT',
        reference=payment.reference or f'PAY-{payment.pk}', user='', payment_method=payment.payment_method,
        note=f'Payment from {who}' + ('' if store else ' (not allocated to any sale)'))
        for store, amount in payment_store_split(payment)])


# ── Purchases, expenses, bank ────────────────────────────────────────────

def sync_purchase(order):
    _replace('purchase', order.pk, [dict(
        store=order.store, date=order.purchase_date or timezone.localdate(),
        amount=-Decimal(order.amount_paid or 0), transaction_type='PURCHASE', reference=f'PO-{order.pk}',
        user=str(order.recorded_by or ''), payment_method=order.payment_method,
        note=f'Paid to {order.supplier}' if order.supplier_id else 'Purchase')])


def sync_supplier_payment(payment):
    _replace('supplier_payment', payment.pk, [dict(
        store=payment.store, date=payment.date or timezone.localdate(), amount=-Decimal(payment.amount or 0),
        transaction_type='SUPPLIER_PAYMENT', reference=payment.reference or f'SP-{payment.pk}',
        user=str(payment.user or ''), payment_method=payment.payment_method,
        note=f'Paid to {payment.supplier}')])


def sync_sales_return(ret):
    """Money given back for returned goods (nothing when it reduced the debt or became credit)."""
    _replace('sales_return', ret.pk, [dict(
        store=ret.sale.store, date=ret.date, amount=-Decimal(ret.refund_amount or 0), transaction_type='REFUND',
        reference=ret.reference, user=str(ret.user or ''), payment_method=ret.refund_method,
        note=f'Refund for return {ret.reference} on {ret.sale.receipt_no}')])


def sync_expense(expense):
    from app.models.expense import Expense
    _replace('expense', expense.pk, [dict(
        store=expense.store, date=expense.date or timezone.localdate(), amount=-Decimal(expense.amount or 0),
        transaction_type='EXPENSE', reference=expense.reference, user=str(expense.user or ''),
        payment_method=expense.payment_method, note=f'Expense: {expense.description or ""}')])
    from app.models.finance import CashFlow
    cf = CashFlow.objects.filter(source='expense', source_id=expense.pk).first()
    if expense.related_cashflow_id != (cf.pk if cf else None):
        Expense.objects.filter(pk=expense.pk).update(related_cashflow=cf)


# Bank transaction types that put money into the account
BANK_IN = {'DEPOSIT', 'TRANSFER_IN', 'RECEIPT', 'INTEREST'}


def sync_bank(bt):
    amount = abs(Decimal(bt.amount or 0))
    into_bank = bt.transaction_type in BANK_IN
    kind = bt.transaction_type if bt.transaction_type in ('DEPOSIT', 'WITHDRAWAL') else 'BANK'
    common = dict(store=bt.store, date=bt.date or timezone.localdate(), transaction_type=kind,
                  reference=bt.reference, user=str(bt.user or ''))
    account = str(bt.bank_account)
    entries = [dict(common, amount=amount if into_bank else -amount, payment_method=_method('Bank'),
                    note=f'{bt.get_transaction_type_display()} {"into" if into_bank else "from"} {account}'
                         + (f': {bt.note}' if bt.note else ''))]
    if kind in ('DEPOSIT', 'WITHDRAWAL') and bt.money_source == 'TILL':
        # The other side: cash leaves (deposit) or enters (withdrawal) the till
        entries.append(dict(common, amount=-amount if into_bank else amount, payment_method=_method('Cash'),
                            note=('Cash banked to ' if into_bank else 'Cash withdrawn from ') + account))
    _replace('bank', bt.pk, entries)
    from app.models.finance import BankTransaction, CashFlow
    first = CashFlow.objects.filter(source='bank', source_id=bt.pk).order_by('id').first()
    BankTransaction.objects.filter(pk=bt.pk).update(related_cashflow=first)


def rebuild_all():
    """Regenerate every cash flow entry from its source. Returns counts."""
    from app.models.customers import Payment
    from app.models.expense import Expense
    from app.models.finance import BankTransaction, CashFlow
    from app.models.transactions import PurchaseOrder, Sales, SalesReturn
    from app.models.suppliers import SupplierPayment

    Expense.objects.update(related_cashflow=None)
    BankTransaction.objects.update(related_cashflow=None)
    CashFlow.objects.all().delete()
    counts = {}
    for label, qs, fn in [
        ('sales', Sales.objects.select_related('store', 'payment_method'), sync_sale),
        ('payments', Payment.objects.select_related('customer', 'payment_method'), sync_payment),
        ('purchases', PurchaseOrder.objects.select_related('store', 'supplier', 'payment_method'), sync_purchase),
        ('supplier_payments', SupplierPayment.objects.select_related('store', 'supplier', 'payment_method'),
         sync_supplier_payment),
        ('sales_returns', SalesReturn.objects.select_related('sale__store', 'refund_method'), sync_sales_return),
        ('expenses', Expense.objects.select_related('store', 'payment_method'), sync_expense),
        ('bank', BankTransaction.objects.select_related('store', 'bank_account'), sync_bank),
    ]:
        for obj in qs:
            fn(obj)
        counts[label] = qs.count()
    counts['entries'] = CashFlow.objects.count()
    return counts
