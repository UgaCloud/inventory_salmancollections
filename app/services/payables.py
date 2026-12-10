"""
What the business owes its suppliers.

A purchase order becomes a debt to its supplier once it is RECEIVED, for its
total_cost. It is paid by:
  * PurchaseOrder.amount_paid   paid when the order was placed (any status;
                                on a pending order it is an advance), and
  * SupplierPaymentAllocation   parts of later SupplierPayments.

    order balance due   = total_cost - amount_paid - allocated payments
    supplier balance    = received orders' totals - everything paid
                          (positive: the business owes; negative: advance)

An order is due `payment_terms` days after its purchase date ("Net 30" -> 30;
terms with no number, such as "Due on receipt" or "COD", -> 0).
"""
import re
from collections import defaultdict
from datetime import timedelta
from decimal import Decimal

from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import DecimalField, ExpressionWrapper, F, OuterRef, Subquery, Sum, Value
from django.db.models.functions import Coalesce
from django.utils import timezone

ZERO = Decimal('0')
MONEY = DecimalField(max_digits=16, decimal_places=2)

AGING_BUCKETS = [
    ('not_due', 'Not yet due'),
    ('1_30', '1–30 days overdue'),
    ('31_60', '31–60 days overdue'),
    ('61_90', '61–90 days overdue'),
    ('90_plus', 'Over 90 days overdue'),
]


def terms_days(terms):
    match = re.search(r'\d+', terms or '')
    return int(match.group()) if match else 0


def due_date(order):
    return order.purchase_date + timedelta(days=terms_days(order.supplier.payment_terms))


def orders_with_payments(qs=None):
    """Purchase orders annotated with allocated (later payments), paid_total
    and balance_due."""
    from app.models.suppliers import SupplierPaymentAllocation
    from app.models.transactions import PurchaseOrder
    qs = PurchaseOrder.objects.all() if qs is None else qs
    allocated = (SupplierPaymentAllocation.objects.filter(purchase_order=OuterRef('pk'))
                 .values('purchase_order').annotate(t=Sum('amount')).values('t'))
    return qs.annotate(
        allocated=Coalesce(Subquery(allocated, output_field=MONEY), Value(ZERO), output_field=MONEY),
    ).annotate(
        paid_total=ExpressionWrapper(F('amount_paid') + F('allocated'), output_field=MONEY),
        balance_due=ExpressionWrapper(F('total_cost') - F('amount_paid') - F('allocated'), output_field=MONEY),
    )


def open_orders(supplier):
    """The supplier's received orders that still have something to pay, oldest first."""
    return (orders_with_payments(supplier.purchaseorder_set.filter(status='RECEIVED'))
            .filter(balance_due__gt=0).order_by('purchase_date', 'id'))


@transaction.atomic
def record_supplier_payment(supplier, amount, payment_method, store=None, date=None, user='',
                            reference='', note='', purchase_order=None):
    """
    Pay a supplier. With purchase_order, the payment goes to that order (up to
    what it still owes); otherwise to the oldest received orders first.
    Whatever is left stays unallocated, as an advance with the supplier.
    """
    from app.models.suppliers import Supplier, SupplierPayment, SupplierPaymentAllocation
    amount = Decimal(amount or 0)
    if amount <= 0:
        raise ValidationError('Enter an amount greater than zero.')
    Supplier.objects.select_for_update().filter(pk=supplier.pk).first()   # one payment at a time per supplier
    if purchase_order is not None:
        if purchase_order.supplier_id != supplier.pk:
            raise ValidationError(f'PO-{purchase_order.pk} belongs to another supplier.')
        targets = list(orders_with_payments().filter(pk=purchase_order.pk, balance_due__gt=0))
        if not targets:
            raise ValidationError(f'PO-{purchase_order.pk} has nothing left to pay.')
    else:
        targets = list(open_orders(supplier))

    payment = SupplierPayment.objects.create(
        supplier=supplier, amount=amount, payment_method=payment_method, store=store,
        date=date or timezone.localdate(), user=str(user or ''), reference=reference or '', note=note or '')
    left = amount
    for order in targets:
        if left <= 0:
            break
        part = min(left, order.balance_due)
        SupplierPaymentAllocation.objects.create(payment=payment, purchase_order=order, amount=part)
        left -= part
    return payment


def supplier_balances():
    """{supplier_id: balance}: received order totals minus everything paid."""
    from app.models.suppliers import SupplierPayment
    from app.models.transactions import PurchaseOrder
    owed = defaultdict(lambda: ZERO)
    for row in (PurchaseOrder.objects.filter(status='RECEIVED').values('supplier_id')
                .annotate(t=Sum('total_cost'))):
        owed[row['supplier_id']] += Decimal(row['t'] or 0)
    for row in PurchaseOrder.objects.values('supplier_id').annotate(t=Sum('amount_paid')):
        owed[row['supplier_id']] -= Decimal(row['t'] or 0)
    for row in SupplierPayment.objects.values('supplier_id').annotate(t=Sum('amount')):
        owed[row['supplier_id']] -= Decimal(row['t'] or 0)
    return owed


def supplier_balance(supplier):
    return supplier_balances().get(supplier.pk, ZERO)


def supplier_statement(supplier, start=None, end=None):
    """
    The supplier's account in date order: received orders increase what is
    owed, payments reduce it. Lines before `start` are folded into the
    opening balance. Returns {'opening', 'lines', 'closing'}; each line has
    date, kind, reference, description, owed (+), paid (-), balance.
    """
    events = []
    for o in supplier.purchaseorder_set.all().select_related('payment_method', 'store').order_by('purchase_date', 'id'):
        if o.status == 'RECEIVED' and o.total_cost:
            events.append(dict(date=o.purchase_date, group=o.pk, order=0, kind='Purchase', reference=f'PO-{o.pk}',
                               description=f'Purchase order received ({o.store.name})', owed=Decimal(o.total_cost),
                               paid=ZERO, url_order=o.pk))
        if o.amount_paid:
            method = f' by {o.payment_method}' if o.payment_method else ''
            events.append(dict(date=o.purchase_date, group=o.pk, order=1, kind='Payment', reference=f'PO-{o.pk}',
                               description=f'Paid when ordering{method}' + ('' if o.status == 'RECEIVED' else ' (order not yet received)'),
                               owed=ZERO, paid=Decimal(o.amount_paid), url_order=o.pk))
    for p in supplier.payments.all().select_related('payment_method').prefetch_related('allocations'):
        parts = ', '.join(f'PO-{a.purchase_order_id} {a.amount:,.0f}' for a in p.allocations.all())
        unallocated = p.amount - sum((a.amount for a in p.allocations.all()), ZERO)
        if unallocated > 0:
            parts = (parts + ', ' if parts else '') + f'{unallocated:,.0f} advance'
        events.append(dict(date=p.date, group=float('inf'), order=p.pk, kind='Payment', reference=p.reference or f'SP-{p.pk}',
                           description=f'Payment by {p.payment_method}' + (f' ({parts})' if parts else ''),
                           owed=ZERO, paid=Decimal(p.amount), payment_id=p.pk))
    # By date; on one day each order's purchase then its payment, later payments last
    events.sort(key=lambda e: (e['date'], e['group'], e['order']))

    opening = ZERO
    lines = []
    balance = ZERO
    for e in events:
        balance += e['owed'] - e['paid']
        if start and e['date'] < start:
            opening = balance
            continue
        if end and e['date'] > end:
            break
        lines.append(dict(e, balance=balance))
    closing = lines[-1]['balance'] if lines else opening
    return {'opening': opening, 'lines': lines, 'closing': closing}


def payables_aging(as_of=None, supplier=None):
    """
    Unpaid received orders grouped by how overdue they are, per supplier.
    Returns {'rows': [...per supplier...], 'totals': {...}, 'orders': [...]}.
    A supplier row: supplier, buckets {key: amount}, owed_on_orders, advance
    (paid but not allocated to any received order), balance (net).
    """
    from app.models.suppliers import Supplier
    from app.models.transactions import PurchaseOrder
    as_of = as_of or timezone.localdate()
    qs = PurchaseOrder.objects.filter(status='RECEIVED').select_related('supplier', 'store')
    if supplier is not None:
        qs = qs.filter(supplier=supplier)
    orders = []
    per_supplier = {}
    for o in orders_with_payments(qs).filter(balance_due__gt=0).order_by('purchase_date', 'id'):
        due = due_date(o)
        overdue = (as_of - due).days
        if overdue <= 0:
            bucket = 'not_due'
        elif overdue <= 30:
            bucket = '1_30'
        elif overdue <= 60:
            bucket = '31_60'
        elif overdue <= 90:
            bucket = '61_90'
        else:
            bucket = '90_plus'
        orders.append(dict(order=o, due_date=due, days_overdue=max(overdue, 0), bucket=bucket,
                           balance_due=o.balance_due))
        row = per_supplier.setdefault(o.supplier_id, dict(supplier=o.supplier,
                                                          buckets={k: ZERO for k, _ in AGING_BUCKETS},
                                                          owed_on_orders=ZERO))
        row['buckets'][bucket] += o.balance_due
        row['owed_on_orders'] += o.balance_due

    balances = supplier_balances()
    suppliers = Supplier.objects.all() if supplier is None else Supplier.objects.filter(pk=supplier.pk)
    rows = []
    for s in suppliers.order_by('name'):
        balance = balances.get(s.pk, ZERO)
        row = per_supplier.get(s.pk) or dict(supplier=s, buckets={k: ZERO for k, _ in AGING_BUCKETS},
                                             owed_on_orders=ZERO)
        if not row['owed_on_orders'] and not balance:
            continue
        row['balance'] = balance
        row['advance'] = row['owed_on_orders'] - balance   # money paid but not tied to an open order
        rows.append(row)
    rows.sort(key=lambda r: r['balance'], reverse=True)

    totals = {k: sum((r['buckets'][k] for r in rows), ZERO) for k, _ in AGING_BUCKETS}
    totals['owed_on_orders'] = sum((r['owed_on_orders'] for r in rows), ZERO)
    totals['advance'] = sum((r['advance'] for r in rows), ZERO)
    totals['balance'] = sum((r['balance'] for r in rows), ZERO)
    return {'rows': rows, 'totals': totals, 'orders': orders, 'as_of': as_of,
            'buckets': AGING_BUCKETS}
