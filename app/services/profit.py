"""
Profit and loss for a period, optionally for one store.

    revenue        sale lines of non-cancelled sales (sale_price x quantity),
                   less the VAT in them (app/services/vat.py)
    cost of goods  base units sold x the product's average purchase cost per
                   base unit (purchase lines up to the period end, weighted
                   by quantity, as reports.purchase_cost_per_base_unit),
                   plus, for quick blends, the cost of what they took from
                   the display (app/services/display.py)
    gross profit   revenue - cost of goods
    expenses       Expense rows dated in the period
    net profit     gross profit - expenses

A product with no purchase cost on record has no known cost of goods. Its
revenue is reported separately as `uncosted_revenue` instead of being given
a made-up cost, so the page can say how much of the profit is overstated.
"""
from collections import defaultdict
from datetime import timedelta
from decimal import Decimal

from django.db.models import Count, DecimalField, ExpressionWrapper, F, Q, Sum
from django.db.models.functions import TruncMonth

from app.models.expense import Expense
from app.models.transactions import PurchaseOrderItem, SalesItem

ZERO = Decimal('0')

MONEY = DecimalField(max_digits=16, decimal_places=2)
# A line's revenue without the VAT it includes
REVENUE = ExpressionWrapper(F('sale_price') * F('quantity') - F('vat_amount'), output_field=MONEY)
# A returned line's VAT: its share of the sale line's VAT
RETURN_VAT = ExpressionWrapper(F('sale_item__vat_amount') * F('quantity') * Decimal('1.0') / F('sale_item__quantity'),
                               output_field=MONEY)


def _pct(part, whole):
    return (Decimal(part) / Decimal(whole) * 100) if whole else ZERO


def unit_costs(product_ids, end_date):
    """{product_id: average purchase cost of one base unit}, only for
    products with a non-zero cost on record up to end_date."""
    rows = (PurchaseOrderItem.objects
            .filter(product_id__in=product_ids, order__purchase_date__lte=end_date)
            .values('product_id')
            .annotate(cost=Sum(F('quantity') * F('unit_cost'), output_field=DecimalField()),
                      base=Sum('base_quantity')))
    costs = {}
    for r in rows:
        if r['base'] and r['cost']:
            costs[r['product_id']] = Decimal(r['cost']) / Decimal(r['base'])
    return costs


def _month_keys(start_date, end_date):
    month = start_date.replace(day=1)
    while month <= end_date:
        yield month
        month = (month.replace(day=28) + timedelta(days=4)).replace(day=1)


def profit_and_loss(start_date, end_date, store_id=None):
    sale_filter = {'order__sale_date__range': [start_date, end_date], 'order__is_cancelled': False,
                   'is_cancelled': False}
    expense_filter = {'date__range': [start_date, end_date]}
    if store_id:
        sale_filter['order__store_id'] = store_id
        expense_filter['store_id'] = store_id

    # One row per product per month: everything below is derived from these
    totals = defaultdict(lambda: ZERO)
    lines = list(SalesItem.objects.filter(**sale_filter)
                 .values('product_id', 'product__name', 'product__sku',
                         'product__category_id', 'product__category__name',
                         month=TruncMonth('order__sale_date'))
                 .annotate(revenue=Sum(REVENUE), qty=Sum('base_quantity'),
                           # quick blends: the cost of what they took from the display
                           display=Sum('display_cost'),
                           display_uncosted=Count('id', filter=Q(display_quantity__gt=0, display_cost__isnull=True))))
    # Returns dated in the period: revenue back out, and the cost of the units
    # put back in stock (damaged goods stay a cost)
    from app.models.transactions import SalesReturnItem
    return_filter = {'sales_return__date__range': [start_date, end_date]}
    if store_id:
        return_filter['sales_return__sale__store_id'] = store_id
    for r in (SalesReturnItem.objects.filter(**return_filter)
              .values('product_id', 'product__name', 'product__sku', 'product__category_id',
                      'product__category__name', 'restock', month=TruncMonth('sales_return__date'))
              .annotate(amount=Sum('amount'), base=Sum('base_quantity'), vat=Sum(RETURN_VAT))):
        amount = Decimal(r['amount'] or 0) - Decimal(r['vat'] or 0).quantize(Decimal(1))
        lines.append(dict(r, revenue=-amount, qty=-(r['base'] or 0),
                          cogs_qty=-(r['base'] or 0) if r['restock'] else 0))
        totals['returns'] += amount
    costs = unit_costs({l['product_id'] for l in lines}, end_date)

    months = {m: defaultdict(lambda: ZERO) for m in _month_keys(start_date, end_date)}
    categories = {}
    products = {}
    uncosted_ids = set()
    for l in lines:
        revenue = Decimal(l['revenue'] or 0)
        qty = l['qty'] or 0
        cost = costs.get(l['product_id'])
        cogs = cost * l.get('cogs_qty', qty) if cost is not None else ZERO
        cogs += Decimal(l.get('display') or 0)
        if l.get('display_uncosted'):
            cost = None   # blends sold from a display nothing was ever poured into
        if cost is None and revenue:
            uncosted_ids.add(l['product_id'])
            totals['uncosted_revenue'] += revenue
        totals['revenue'] += revenue
        totals['cogs'] += cogs

        month = l['month'].date() if hasattr(l['month'], 'date') else l['month']
        m = months.setdefault(month.replace(day=1), defaultdict(lambda: ZERO))
        m['revenue'] += revenue
        m['cogs'] += cogs

        cat = categories.setdefault(l['product__category_id'], {
            'category': {'id': l['product__category_id'], 'name': l['product__category__name'] or 'Uncategorized'},
            'revenue': ZERO, 'cogs': ZERO, 'quantity': 0})
        cat['revenue'] += revenue
        cat['cogs'] += cogs
        cat['quantity'] += qty

        p = products.setdefault(l['product_id'], {
            'product__id': l['product_id'], 'product__name': l['product__name'],
            'product__sku': l['product__sku'], 'total_revenue': ZERO, 'estimated_cogs': ZERO,
            'total_quantity': 0, 'has_cost': cost is not None})
        p['total_revenue'] += revenue
        p['estimated_cogs'] += cogs
        p['total_quantity'] += qty

    # Expenses, in total and per month
    expenses = Expense.objects.filter(**expense_filter)
    totals['expenses'] = Decimal(expenses.aggregate(t=Sum('amount'))['t'] or 0)
    for row in expenses.annotate(m=TruncMonth('date')).values('m').annotate(t=Sum('amount')):
        month = row['m'].date() if hasattr(row['m'], 'date') else row['m']
        months.setdefault(month.replace(day=1), defaultdict(lambda: ZERO))['expenses'] += Decimal(row['t'] or 0)

    gross = totals['revenue'] - totals['cogs']
    net = gross - totals['expenses']

    monthly = {}
    for month in sorted(months):
        m = months[month]
        m_gross = m['revenue'] - m['cogs']
        m_net = m_gross - m['expenses']
        monthly[month.strftime('%Y-%m')] = {
            'month': month.strftime('%Y-%m'), 'date': month.strftime('%b %Y'),
            'revenue': float(m['revenue']), 'cogs': float(m['cogs']), 'profit': float(m_gross),
            'margin': float(_pct(m_gross, m['revenue'])), 'expenses': float(m['expenses']),
            'net_profit': float(m_net), 'net_margin': float(_pct(m_net, m['revenue'])),
        }

    category_rows = []
    for cat in sorted(categories.values(), key=lambda c: c['revenue'], reverse=True):
        profit = cat['revenue'] - cat['cogs']
        category_rows.append(dict(cat, revenue=float(cat['revenue']), cogs=float(cat['cogs']),
                                  profit=float(profit), margin=float(_pct(profit, cat['revenue']))))

    product_rows = []
    for p in sorted(products.values(), key=lambda p: p['total_revenue'], reverse=True)[:10]:
        profit = p['total_revenue'] - p['estimated_cogs']
        avg_price = p['total_revenue'] / p['total_quantity'] if p['total_quantity'] else ZERO
        product_rows.append(dict(p, total_revenue=float(p['total_revenue']),
                                 estimated_cogs=float(p['estimated_cogs']), estimated_profit=float(profit),
                                 profit_margin=float(_pct(profit, p['total_revenue'])),
                                 avg_price=float(avg_price)))

    return {
        'total_revenue': totals['revenue'],
        'total_returns': totals['returns'],
        'total_cogs': totals['cogs'],
        'gross_profit': gross,
        'gross_margin': _pct(gross, totals['revenue']),
        'cogs_ratio': _pct(totals['cogs'], totals['revenue']),
        'total_expenses': totals['expenses'],
        'net_profit': net,
        'net_profit_margin': _pct(net, totals['revenue']),
        'uncosted_revenue': totals['uncosted_revenue'],
        'uncosted_products': len(uncosted_ids),
        'monthly_trends': monthly,
        'category_performance': category_rows,
        'top_products': product_rows,
    }
