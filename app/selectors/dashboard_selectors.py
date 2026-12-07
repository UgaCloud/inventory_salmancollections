"""Figures for the admin dashboard's trend badges and charts (all from real data)."""
import calendar
from datetime import date, timedelta

from django.db.models import Count, Min, Sum
from django.db.models.functions import ExtractMonth, ExtractYear
from django.utils import timezone

from app.models.expense import Expense
from app.models.transactions import PurchaseOrder, Sales
from app.selectors.transaction_selectors import get_net_profit, get_total_revenue


def _shift_month(d, months):
    """Same day `months` months away, clamped to that month's length."""
    m = d.month - 1 + months
    y, m = d.year + m // 12, m % 12 + 1
    return date(y, m, min(d.day, calendar.monthrange(y, m)[1]))


def _pct_change(current, previous):
    """Percentage change, or None when there is nothing to compare against."""
    current, previous = float(current or 0), float(previous or 0)
    if previous == 0:
        return None
    return round((current - previous) / abs(previous) * 100, 1)


def _purchases(start, end):
    return PurchaseOrder.objects.filter(purchase_date__range=(start, end)).aggregate(t=Sum('total_cost'))['t'] or 0


def _expenses(start, end):
    return Expense.objects.filter(date__range=(start, end)).aggregate(t=Sum('amount'))['t'] or 0


def get_month_to_date_changes(today=None):
    """
    % change of this month so far vs the same days of last month, for the
    sales / purchases / expenses / net profit cards. None = no comparison.
    """
    today = today or timezone.localdate()
    cur_start = today.replace(day=1)
    prev_start = _shift_month(cur_start, -1)
    prev_end = min(_shift_month(today, -1), cur_start - timedelta(days=1))
    cur, prev = (cur_start, today), (prev_start, prev_end)
    return {
        'sales': _pct_change(get_total_revenue(*cur), get_total_revenue(*prev)),
        'purchases': _pct_change(_purchases(*cur), _purchases(*prev)),
        'expenses': _pct_change(_expenses(*cur), _expenses(*prev)),
        'net_profit': _pct_change(get_net_profit(*cur), get_net_profit(*prev)),
        'period': f"{cur_start:%d %b}–{today:%d %b} vs {prev_start:%d %b}–{prev_end:%d %b}",
    }


def _monthly(qs, date_field, value_field):
    rows = (
        qs.annotate(y=ExtractYear(date_field), m=ExtractMonth(date_field))
        .values('y', 'm').annotate(t=Sum(value_field)).order_by()
    )
    return {(r['y'], r['m']): float(r['t'] or 0) for r in rows}


def get_sales_purchases_last_12_months(today=None):
    """Monthly sales and purchase totals for the last 12 months (incl. this one)."""
    today = today or timezone.localdate()
    first = _shift_month(today.replace(day=1), -11)
    months = [_shift_month(first, i) for i in range(12)]
    sales = _monthly(Sales.objects.filter(is_cancelled=False, sale_date__gte=first), 'sale_date', 'total_amount')
    purchases = _monthly(PurchaseOrder.objects.filter(purchase_date__gte=first), 'purchase_date', 'total_cost')
    data = {
        'labels': [m.strftime('%b %Y') for m in months],
        'sales': [sales.get((m.year, m.month), 0) for m in months],
        'purchases': [purchases.get((m.year, m.month), 0) for m in months],
    }
    data['total_sales'] = sum(data['sales'])
    data['total_purchases'] = sum(data['purchases'])
    return data


def get_revenue_expenses_for_year(year=None):
    """Monthly revenue (sales) and expenses for one calendar year."""
    year = year or timezone.localdate().year
    sales = _monthly(Sales.objects.filter(is_cancelled=False, sale_date__year=year), 'sale_date', 'total_amount')
    expenses = _monthly(Expense.objects.filter(date__year=year), 'date', 'amount')
    data = {
        'year': year,
        'labels': list(calendar.month_abbr)[1:],
        'revenue': [sales.get((year, m), 0) for m in range(1, 13)],
        'expenses': [expenses.get((year, m), 0) for m in range(1, 13)],
    }
    data['total_revenue'] = sum(data['revenue'])
    data['total_expenses'] = sum(data['expenses'])
    return data


def get_first_time_vs_returning_customers(days=30, today=None):
    """
    Customers who bought in the last `days` days: first-time = their first
    ever (non-cancelled) sale falls in that window; returning = bought before.
    Walk-in sales (no customer) are not counted.
    """
    today = today or timezone.localdate()
    start = today - timedelta(days=days - 1)
    buyers = set(
        Sales.objects.filter(is_cancelled=False, customer__isnull=False, sale_date__range=(start, today))
        .values_list('customer', flat=True)
    )
    first_sale = (
        Sales.objects.filter(is_cancelled=False, customer__in=buyers)
        .values('customer').annotate(first=Min('sale_date')).order_by()
    )
    first_time = sum(1 for r in first_sale if r['first'] >= start)
    return {'first_time': first_time, 'returning': len(buyers) - first_time, 'days': days}


# ---------------------------------------------------------------------------
# Sales dashboard (the logged-in user's own sales)
# ---------------------------------------------------------------------------

OVERDUE_AFTER_DAYS = 30


def _pct(part, whole):
    part, whole = float(part or 0), float(whole or 0)
    return round(part / whole * 100, 1) if whole else 0


def get_sales_dashboard_figures(user, today=None):
    """
    Figures for the Sales dashboard, from the sales this user recorded
    (non-cancelled). "Collected" is amount_paid, which later customer
    payments also add to; balance is what is still owed.
    """
    from django.db.models import Count, Q

    today = today or timezone.localdate()
    mine = Sales.objects.filter(is_cancelled=False, recorded_by=user)
    open_sales = mine.filter(balance__gt=0)

    todays = mine.filter(sale_date=today)
    t = todays.aggregate(total=Sum('total_amount'), paid=Sum('amount_paid'))
    credit = todays.filter(balance__gt=0).aggregate(n=Count('id'), owed=Sum('balance'))
    unpaid = todays.filter(amount_paid=0, balance__gt=0).aggregate(n=Count('id'), total=Sum('total_amount'))

    week = mine.filter(sale_date__range=(today - timedelta(days=6), today)).aggregate(
        total=Sum('total_amount'), paid=Sum('amount_paid'))
    month_qs = mine.filter(sale_date__range=(today.replace(day=1), today))
    month = month_qs.aggregate(total=Sum('total_amount'), paid=Sum('amount_paid'),
                               n=Count('id'), fully_paid=Count('id', filter=Q(balance__lte=0)))

    open_rows = list(open_sales.values('customer', 'balance', 'sale_date'))
    ages = [(today - r['sale_date']).days for r in open_rows]

    # Customers owing on this user's sales, largest first
    owed = list(
        open_sales.filter(customer__isnull=False)
        .values('customer', 'customer__name', 'customer__phone')
        .annotate(balance=Sum('balance')).order_by('-balance')
    )
    top_outstanding = [
        {'name': r['customer__name'], 'phone': r['customer__phone'], 'balance': r['balance']} for r in owed
    ]
    overdue = list(
        open_sales.filter(sale_date__lt=today - timedelta(days=OVERDUE_AFTER_DAYS))
        .values('customer', 'customer__name').annotate(balance=Sum('balance')).order_by('-balance')
    )

    return {
        'total_outstanding_balances': open_sales.aggregate(s=Sum('balance'))['s'] or 0,
        'today_payment_percentage': _pct(t['paid'], t['total']),
        'todays_credit_sales': credit['owed'] or 0,
        'today_credit_count': credit['n'] or 0,
        'todays_unpaid_sales': {'count': unpaid['n'] or 0, 'total_amount': unpaid['total'] or 0},
        'weekly_sales': week['total'] or 0,
        'weekly_payments': week['paid'] or 0,
        'monthly_sales': month['total'] or 0,
        'monthly_payments': month['paid'] or 0,
        'collection_target_percentage': min(_pct(month['paid'], month['total']), 100),
        'payment_efficiency': _pct(month['fully_paid'], month['n']),
        'average_days_outstanding': round(sum(ages) / len(ages)) if ages else 0,
        'customers_with_balance': len(owed),
        'top_outstanding_customers': top_outstanding[:5],
        'overdue_payments': [
            {'name': r['customer__name'] or 'Walk-in', 'balance': r['balance']} for r in overdue
        ],
        'total_overdue_amount': sum(r['balance'] for r in overdue),
    }


# ---------------------------------------------------------------------------
# Stores dashboard (all stores)
# ---------------------------------------------------------------------------

def get_inventory_value():
    """
    Stock on hand (Inventory.quantity_in_stock, base units) x each product's
    average purchase cost per base unit -- the same cost basis as COGS.
    Products never purchased count at zero cost. (The batch layer's
    remaining quantities are not used: they can drift from actual stock.)
    """
    from decimal import Decimal
    from django.db.models import DecimalField, F
    from app.models.products import Inventory
    from app.models.transactions import PurchaseOrderItem
    on_hand = dict(Inventory.objects.filter(quantity_in_stock__gt=0)
                   .values_list('product_id').annotate(q=Sum('quantity_in_stock')))
    total = Decimal('0')
    for row in (PurchaseOrderItem.objects.filter(product_id__in=on_hand.keys()).values('product_id')
                .annotate(cost=Sum(F('quantity') * F('unit_cost'), output_field=DecimalField()),
                          base=Sum('base_quantity'))):
        if row['base']:
            total += Decimal(row['cost'] or 0) / Decimal(row['base']) * on_hand[row['product_id']]
    return total


def get_stores_dashboard_figures(user, today=None):
    """Figures for the Stores dashboard across all stores."""
    from django.db.models import Count, DecimalField, F, Q
    from django.urls import reverse
    from app.models.products import Inventory
    from app.models.transactions import (InventoryBatch, SalesItem, StockAdjustment, StockTransfer,
                                         TransferRequest)
    from app.selectors.transaction_selectors import get_total_cogs

    today = today or timezone.localdate()
    live = Sales.objects.filter(is_cancelled=False)
    todays = live.filter(sale_date=today)
    sold_lines_today = SalesItem.objects.filter(order__in=todays, is_cancelled=False)

    received = InventoryBatch.objects.filter(purchase_order_item__isnull=False, received_date__date=today).aggregate(
        qty=Sum('quantity'), value=Sum(F('quantity') * F('unit_cost'), output_field=DecimalField()))
    inventory_value = get_inventory_value()
    cogs_30 = get_total_cogs(today - timedelta(days=29), today)

    walk_ins = todays.filter(customer__isnull=True).count()
    named = todays.filter(customer__isnull=False).values('customer').distinct().count()

    # Recent activity across transfers, adjustments and sales
    activities = []
    for t in StockTransfer.objects.select_related('from_store', 'to_store').order_by('-created_at')[:6]:
        activities.append({'type': 'transfer', 'timestamp': t.created_at,
                           'description': f"Transfer #{t.id}: {t.from_store.name} → {t.to_store.name} ({t.get_status_display()})"})
    for a in StockAdjustment.objects.select_related('product', 'store').order_by('-created_at')[:6]:
        activities.append({'type': 'adjustment', 'timestamp': a.created_at,
                           'description': f"Adjustment: {a.product.name} {a.quantity_change:+} at {a.store.name} ({a.get_status_display()})"})
    for s in live.select_related('customer').order_by('-created_at')[:6]:
        activities.append({'type': 'sale', 'timestamp': s.created_at,
                           'description': f"Sale #{s.receipt_no} to {s.customer.name if s.customer else 'walk-in'}: UGX {s.total_amount:,}"})
    activities.sort(key=lambda a: a['timestamp'], reverse=True)

    alerts = []
    out_of_stock = Inventory.objects.filter(quantity_in_stock__lte=0).count()
    if out_of_stock:
        alerts.append({'type': 'danger', 'icon': 'ti ti-package-off', 'title': 'Out of stock',
                       'message': f"{out_of_stock} product/store line{'s' if out_of_stock != 1 else ''} have no stock",
                       'action_url': reverse('products_page')})
    pending_adj = StockAdjustment.objects.filter(status='pending').count()
    if pending_adj:
        alerts.append({'type': 'warning', 'icon': 'ti ti-adjustments', 'title': 'Stock adjustments',
                       'message': f"{pending_adj} adjustment{'s' if pending_adj != 1 else ''} awaiting approval",
                       'action_url': reverse('stock_adjustment_list') + '?status=pending'})
    pending_req = TransferRequest.objects.filter(status='pending').count()
    if pending_req:
        alerts.append({'type': 'info', 'icon': 'ti ti-truck', 'title': 'Transfer requests',
                       'message': f"{pending_req} request{'s' if pending_req != 1 else ''} awaiting approval",
                       'action_url': reverse('transfer_request_list') + '?status=pending'})

    return {
        'current_store': None,   # users are not assigned to a store; figures cover all stores
        'today_sales': todays.aggregate(s=Sum('total_amount'))['s'] or 0,
        'sales_count_today': todays.count(),
        'stock_sold_today': sold_lines_today.aggregate(q=Sum('base_quantity'))['q'] or 0,
        'top_moving_products': list(
            sold_lines_today.values('product__name').annotate(total_sold=Sum('base_quantity')).order_by('-total_sold')[:3]
        ),
        'stock_received_today': received['qty'] or 0,
        'stock_received_value': round(received['value'] or 0),
        'total_inventory_value': round(inventory_value),
        'weekly_sales': live.filter(sale_date__range=(today - timedelta(days=6), today)).aggregate(
            s=Sum('total_amount'))['s'] or 0,
        'stock_turnover_rate': round(float(cogs_30) / float(inventory_value), 2) if inventory_value else 0,
        'daily_customers': named + walk_ins,
        'recent_activities': activities[:6],
        'my_transfer_requests': list(
            TransferRequest.objects.filter(requested_by=user).prefetch_related('items').order_by('-request_date')[:5]
        ),
        'critical_alerts': alerts,
    }


# Periods offered by the Today / Weekly / Monthly dropdowns on the admin cards
DASHBOARD_PERIODS = (('today', 'Today', 1), ('weekly', 'Weekly', 7), ('monthly', 'Monthly', 30))


def _period_start(today, days):
    return today - timedelta(days=days - 1)


def get_admin_dashboard_cards(today=None, limit=5):
    """
    Data for the admin dashboard's Top Selling, Top Categories and Recent Sales
    cards, one list per dropdown period, plus per-day sale counts for the
    Orders Calendar. Cancelled sales and cancelled lines are left out.
    """
    from app.models.products import ProductUnitPrice
    from app.models.transactions import SalesItem

    today = today or timezone.localdate()
    items = SalesItem.objects.filter(order__is_cancelled=False, is_cancelled=False)
    sales = Sales.objects.filter(is_cancelled=False)

    top_selling, top_categories, recent_sales = {}, {}, {}
    for key, _label, days in DASHBOARD_PERIODS:
        period_items = items.filter(order__sale_date__range=(_period_start(today, days), today))
        top_selling[key] = list(
            period_items.values('product_id', 'product__name', 'product__sku', 'product__category__name')
            .annotate(total_sold=Sum('base_quantity'))
            .order_by('-total_sold', 'product__name')[:limit]
        )
        top_categories[key] = [
            {'name': row['product__category__name'] or 'Uncategorised', 'total_sales': row['total']}
            for row in period_items.values('product__category__name')
            .annotate(total=Sum('base_quantity')).order_by('-total')[:3]
        ]
        recent_sales[key] = list(
            sales.filter(sale_date__range=(_period_start(today, days), today))
            .select_related('customer').order_by('-sale_date', '-id')[:limit]
        )

    # Base unit name per product, for "Sold 12 Litre"
    product_ids = {row['product_id'] for rows in top_selling.values() for row in rows}
    base_units = dict(
        ProductUnitPrice.objects.filter(product_id__in=product_ids, conversion_factor=1)
        .values_list('product_id', 'unit__name')
    )
    for rows in top_selling.values():
        for row in rows:
            row['base_unit'] = base_units.get(row['product_id'], '')

    # Orders Calendar: counts for every day with sales over the last ~13 months
    calendar_counts = {
        row['sale_date'].isoformat(): row['count']
        for row in sales.filter(sale_date__gte=_shift_month(today, -13))
        .values('sale_date').annotate(count=Count('id'))
    }

    periods = [
        {
            'key': key, 'label': label,
            'top_selling': top_selling[key],
            'top_categories': top_categories[key],
            'recent_sales': recent_sales[key],
        }
        for key, label, _days in DASHBOARD_PERIODS
    ]
    return {
        'admin_card_periods': periods,
        'top_categories_by_period_json': {
            key: {'labels': [c['name'] for c in rows], 'data': [float(c['total_sales'] or 0) for c in rows]}
            for key, rows in top_categories.items()
        },
        'calendar_counts': calendar_counts,
    }
