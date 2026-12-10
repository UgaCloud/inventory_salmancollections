"""
VAT for a VAT-registered business (OrganizationSetting.vat_registered).

Selling prices include VAT. A sale takes the rate in force when it is made
(Sales.vat_rate, null = no VAT, so turning VAT on or changing the rate never
alters past sales); each line keeps the VAT inside its amount
(SalesItem.vat_amount, 0 for VAT-exempt products and blend ingredients,
which are priced 0).

Purchases: item costs are entered without VAT and the supplier invoice's
VAT goes in PurchaseOrder.vat_amount (input VAT, claimed back), which is
added to the order's total, i.e. to what is owed.

In the journal (app/services/accounting.py) all of it goes through one
account, VAT payable: output VAT on sales is credited, input VAT on
purchases and VAT on returns and cancellations is debited, and a payment
to the tax authority (a manual journal entry: Dr VAT payable / Cr bank or
cash) clears it. Its balance is what is owed (credit) or reclaimable (debit).
"""
from decimal import ROUND_HALF_UP, Decimal

from django.db.models import Sum

D0 = Decimal(0)


def settings():
    from app.models.organization import OrganizationSetting
    return OrganizationSetting.load()


def vat_enabled():
    return settings().vat_registered


def current_rate():
    """The rate for a new sale, or None when the business is not VAT registered."""
    org = settings()
    return Decimal(org.vat_rate) if org.vat_registered and org.vat_rate else None


def vat_in(amount, rate):
    """The VAT inside a VAT-inclusive amount, to the whole shilling."""
    if not rate or not amount:
        return 0
    amount, rate = Decimal(amount), Decimal(rate)
    return int((amount * rate / (100 + rate)).quantize(Decimal(1), rounding=ROUND_HALF_UP))


def line_vat(item):
    """VAT inside a sale line, from its sale's rate and the product's exemption."""
    rate = item.order.vat_rate if item.order_id else None
    if not rate or item.product.vat_exempt:
        return 0
    return vat_in(item.amount(), rate)


def sale_vat(sale):
    """VAT included in a sale (sum of its lines)."""
    if not sale.vat_rate:
        return 0
    return int(sale.items.aggregate(v=Sum('vat_amount'))['v'] or 0)


def return_vat(ret):
    """VAT inside a sales return: each returned line's share of its sale line's VAT."""
    total = 0
    for item in ret.items.select_related('sale_item'):
        line = item.sale_item
        if line.vat_amount and line.quantity:
            total += vat_in_share(line.vat_amount, item.quantity, line.quantity)
    return total


def vat_in_share(vat, part, whole):
    return int((Decimal(vat) * part / whole).quantize(Decimal(1), rounding=ROUND_HALF_UP))


def purchase_vat(order):
    return Decimal(order.vat_amount or 0)


# ── Report ───────────────────────────────────────────────────────────────

def vat_return(start, end):
    """
    VAT for a period, from the journal's VAT payable account:
    output VAT (sales less cancellations and returns), input VAT (purchases),
    the net for the period, payments made, and the balance owed at the end.
    """
    from app.models.accounting import JournalLine
    from app.services.accounting import account

    vat = account('vat')
    lines = JournalLine.objects.filter(account=vat, entry__date__gte=start, entry__date__lte=end)

    def side(sources, col):
        return Decimal(lines.filter(entry__source__in=sources).aggregate(s=Sum(col))['s'] or 0)

    sales = side(['sale'], 'credit')
    cancelled = side(['sale_cancel'], 'debit')
    returned = side(['sales_return'], 'debit')
    purchases = side(['purchase'], 'debit') - side(['purchase'], 'credit')
    paid = side(['manual', 'bank'], 'debit') - side(['manual', 'bank'], 'credit')
    output = sales - cancelled - returned
    owed_before = _balance(vat, end_before=start)
    owed_after = _balance(vat, end=end)
    return {
        'start': start, 'end': end, 'account': vat,
        'sales_vat': sales, 'cancelled_vat': cancelled, 'returned_vat': returned, 'output_vat': output,
        'input_vat': purchases, 'net_vat': output - purchases, 'paid': paid,
        'owed_before': owed_before, 'owed_after': owed_after,
    }


def _balance(acc, end=None, end_before=None):
    """Credit balance of the VAT account (what is owed; negative = reclaimable)."""
    from app.models.accounting import JournalLine
    q = JournalLine.objects.filter(account=acc)
    if end is not None:
        q = q.filter(entry__date__lte=end)
    if end_before is not None:
        q = q.filter(entry__date__lt=end_before)
    row = q.aggregate(d=Sum('debit'), c=Sum('credit'))
    return Decimal(row['c'] or 0) - Decimal(row['d'] or 0)


def vat_sales(start, end):
    """Sales with VAT in the period (cancelled ones included, marked)."""
    from app.models.transactions import Sales
    return (Sales.objects.filter(sale_date__gte=start, sale_date__lte=end, vat_rate__isnull=False)
            .select_related('customer').annotate(vat=Sum('items__vat_amount')).order_by('sale_date', 'id'))


def vat_purchases(start, end):
    """Received purchase orders with input VAT, by the date the goods came in."""
    from app.models.accounting import JournalEntry
    from app.models.transactions import PurchaseOrder
    ids = (JournalEntry.objects.filter(source='purchase', date__gte=start, date__lte=end,
                                       lines__account__system_key='vat')
           .values_list('source_id', flat=True))
    return PurchaseOrder.objects.filter(pk__in=set(ids)).select_related('supplier').order_by('id')
