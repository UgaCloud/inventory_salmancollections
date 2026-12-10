"""
What customers owe the business.

A sale's `balance` is what is still unpaid on it (payments allocated to it
are already taken off). A customer's `balance` is the ledger total: sales
owed minus every payment, so it is lower than their open sales when they
have paid money not yet tied to a sale (customer credit).

Customers have no credit terms, so aging is by days since the sale.
The customer statement is the customer's ledger with a running balance.
"""
from collections import OrderedDict
from datetime import datetime, time, timedelta
from decimal import Decimal

from django.db.models import Sum
from django.utils import timezone

ZERO = Decimal('0')

AGING_BUCKETS = [
    ('0_30', '0–30 days'),
    ('31_60', '31–60 days'),
    ('61_90', '61–90 days'),
    ('90_plus', 'Over 90 days'),
]


def bucket_for(days_old):
    if days_old <= 30:
        return '0_30'
    if days_old <= 60:
        return '31_60'
    if days_old <= 90:
        return '61_90'
    return '90_plus'


def open_sales(customer=None, store=None):
    """Non-cancelled sales with something left to pay, oldest first."""
    from app.models.transactions import Sales
    qs = (Sales.objects.filter(balance__gt=0, is_cancelled=False)
          .select_related('customer', 'store').order_by('sale_date', 'id'))
    if customer is not None:
        qs = qs.filter(customer=customer)
    if store is not None:
        qs = qs.filter(store=store)
    return qs


def receivables_aging(customer=None, store=None, today=None):
    """
    Unpaid sales grouped by age, per customer (sales with no customer are
    one "No customer" row). Returns rows, totals, sales and buckets.
    A row: customer (or None), buckets {key: amount}, owed_on_sales,
    credit (paid but not tied to a sale), balance (ledger balance), oldest.
    """
    from app.models.customers import Customer
    today = today or timezone.localdate()
    per_customer = OrderedDict()
    sales = []
    for sale in open_sales(customer, store):
        days_old = (today - sale.sale_date).days
        bucket = bucket_for(days_old)
        amount = Decimal(sale.balance)
        sales.append(dict(sale=sale, days_old=days_old, bucket=bucket, balance_due=amount))
        row = per_customer.setdefault(sale.customer_id, dict(
            customer=sale.customer, buckets={k: ZERO for k, _ in AGING_BUCKETS},
            owed_on_sales=ZERO, oldest=days_old))
        row['buckets'][bucket] += amount
        row['owed_on_sales'] += amount

    # Customers with a ledger balance but no open sale (credit, or a drifted
    # balance) still belong on the list
    others = Customer.objects.exclude(balance=0).exclude(balance__isnull=True).exclude(pk__in=[
        k for k in per_customer if k is not None])
    if customer is not None:
        others = others.filter(pk=customer.pk)
    if store is None:
        for c in others:
            per_customer[c.pk] = dict(customer=c, buckets={k: ZERO for k, _ in AGING_BUCKETS},
                                      owed_on_sales=ZERO, oldest=None)

    rows = []
    for key, row in per_customer.items():
        c = row['customer']
        if c is None:
            row['balance'] = row['owed_on_sales']
        elif store is not None:
            row['balance'] = row['owed_on_sales']      # a store view: only that store's sales
        else:
            row['balance'] = Decimal(c.balance or 0)
        row['credit'] = max(row['owed_on_sales'] - row['balance'], ZERO)
        rows.append(row)
    rows.sort(key=lambda r: (r['owed_on_sales'], r['balance']), reverse=True)

    totals = {k: sum((r['buckets'][k] for r in rows), ZERO) for k, _ in AGING_BUCKETS}
    for k in ('owed_on_sales', 'credit', 'balance'):
        totals[k] = sum((r[k] for r in rows), ZERO)
    return {'rows': rows, 'totals': totals, 'sales': sales, 'today': today, 'buckets': AGING_BUCKETS}


def _day_start(d):
    return timezone.make_aware(datetime.combine(d, time.min))


def customer_statement(customer, start=None, end=None):
    """
    The customer's ledger in date order with a running balance (debit adds
    to what they owe, credit takes off). Entries before `start` fold into
    the opening balance. Returns {'opening', 'lines', 'closing',
    'total_debit', 'total_credit'}.
    """
    entries = customer.ledger_entries.all()
    opening = ZERO
    if start:
        t = entries.filter(date__lt=_day_start(start)).aggregate(d=Sum('debit'), c=Sum('credit'))
        opening = Decimal(t['d'] or 0) - Decimal(t['c'] or 0)
        entries = entries.filter(date__gte=_day_start(start))
    if end:
        entries = entries.filter(date__lt=_day_start(end + timedelta(days=1)))
    balance = opening
    lines = []
    total_debit = total_credit = ZERO
    for e in entries.order_by('date', 'id'):
        debit, credit = Decimal(e.debit or 0), Decimal(e.credit or 0)
        balance += debit - credit
        total_debit += debit
        total_credit += credit
        lines.append(dict(entry=e, date=timezone.localtime(e.date).date(), debit=debit, credit=credit,
                          balance=balance))
    return {'opening': opening, 'lines': lines, 'closing': balance,
            'total_debit': total_debit, 'total_credit': total_credit}


# ── Credit limits ────────────────────────────────────────────────────────

def credit_position(customer):
    """(owed now, limit or None, still available or None)."""
    owed = Decimal(customer.balance or 0)
    limit = customer.credit_limit
    if limit is None:
        return owed, None, None
    return owed, Decimal(limit), max(Decimal(limit) - owed, ZERO)


def check_credit(customer, unpaid, replacing=0):
    """
    None if a sale leaving `unpaid` owing keeps the customer within their
    credit limit, else a message saying why not. `replacing` is what the
    sale being edited already left owing (it is in their balance already).
    A sale paid in full never trips the limit.
    """
    unpaid = Decimal(unpaid or 0)
    if customer is None or customer.credit_limit is None or unpaid <= 0:
        return None
    owed, limit, _ = credit_position(customer)
    after = owed - Decimal(replacing or 0) + unpaid
    if after <= limit:
        return None
    if limit == 0:
        return f'{customer.name} has no credit: this sale must be paid in full ({unpaid:,.0f} is unpaid).'
    over = after - limit
    return (f'{customer.name} would owe {after:,.0f}, over their credit limit of {limit:,.0f} '
            f'by {over:,.0f}. Take at least {over:,.0f} more in payment, or raise the limit.')
