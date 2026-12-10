# ===========================
# ORDER STATISTICS (for dashboard)
# ===========================

from django.utils import timezone
from django.db import connection
from django.db.models.functions import TruncDate, Cast
from django.db.models import DateField
from datetime import timedelta



def get_order_statistics(days=7, user=None):
    today = timezone.localdate()
    start_date = today - timedelta(days=days-1)
    qs = Sales.objects.filter(
        sale_date__range=(start_date, today),
        is_cancelled=False  # Exclude cancelled sales
    )
    if user:
        qs = qs.filter(recorded_by=user)
    
    if connection.vendor == 'sqlite':
        # SQLite: Cast to Date
        stats = (
            qs.annotate(day=Cast('sale_date', output_field=DateField()))
            .values('day')
            .annotate(count=Count('id'), total=Sum('total_amount'))
            .order_by('day')
        )
    else:
        # Other DBs: Use TruncDate
        stats = (
            qs.annotate(day=TruncDate('sale_date'))
            .values('day')
            .annotate(count=Count('id'), total=Sum('total_amount'))
            .order_by('day')
        )
    
    # Fill missing days with zeroes
    result = []
    day_map = {s['day']: s for s in stats}
    for i in range(days):
        d = start_date + timedelta(days=i)
        entry = day_map.get(d, {'day': d, 'count': 0, 'total': 0})
        result.append({'date': d.strftime('%Y-%m-%d'), 'count': entry['count'], 'total': float(entry['total'] or 0)})
    return result



from django.db.models import Sum, Count, F
from datetime import date
from app.models.transactions import *
from app.models.expense import Expense


# ===========================
# SALES
# ===========================

def get_all_sales(user=None):
    qs = Sales.objects.filter(is_cancelled=False)
    if user:
        qs = qs.filter(recorded_by=user)
    return qs.order_by("-sale_date")


def get_sale_by_id(sale_id, user=None):
    qs = Sales.objects.filter(id=sale_id, is_cancelled=False)  
    if user:
        qs = qs.filter(recorded_by=user)
    return qs.first()


def get_sales_by_customer(customer, user=None):
    qs = Sales.objects.filter(customer=customer, is_cancelled=False)  
    if user:
        qs = qs.filter(recorded_by=user)
    return qs



def get_sales_in_date_range(start_date, end_date, user=None):
    qs = Sales.objects.filter(
        sale_date__range=(start_date, end_date), 
        is_cancelled=False  
    )
    if user:
        qs = qs.filter(recorded_by=user)
    return qs


def get_recent_sales(user=None, limit=5):
    qs = Sales.objects.filter(is_cancelled=False).order_by("-sale_date")  
    if user:
        qs = qs.filter(recorded_by=user)
    return qs[:limit]


def get_total_sales_per_user(user, date=None):
    """
    Returns total sales for a specific user on a specific day.
    User is required.
    """

    if date is None:
        date = timezone.localdate()

    total = (
        Sales.objects
        .filter(
            is_cancelled=False,
            recorded_by=user,
            sale_date=date
        )
        .aggregate(total=Sum("total_amount"))["total"]
    )

    return total or 0


def get_total_sales():
    return (
        Sales.objects
        .filter(is_cancelled=False)
        .aggregate(total=Sum("total_amount"))["total"] or 0
    )


def get_todays_number_of_sales(user=None):
    today = timezone.localdate()
    qs = Sales.objects.filter(sale_date=today, is_cancelled=False)  
    if user:
        qs = qs.filter(recorded_by=user)
    return qs.count()


def get_total_payments_received(user=None):
    today = timezone.localdate()
    qs = Sales.objects.filter(sale_date=today, is_cancelled=False) 
    if user:
        qs = qs.filter(recorded_by=user)
    # amount_paid, not amount_received: the cash handed over includes change
    return qs.aggregate(total=Sum("amount_paid"))["total"] or 0


def get_todays_outstanding_balances(user=None):
    today = timezone.localdate()
    qs = Sales.objects.filter(sale_date=today, is_cancelled=False)  
    if user:
        qs = qs.filter(recorded_by=user)
    return qs.aggregate(total=Sum("balance"))["total"] or 0



def get_todays_fully_paid_sales(user=None):
    today = timezone.localdate()
    qs = Sales.objects.filter(
        sale_date=today, 
        balance=0, 
        is_cancelled=False  # Exclude cancelled
    )
    if user:
        qs = qs.filter(recorded_by=user)
    data = qs.aggregate(
        count=Count("id"),
        total_amount=Sum("total_amount"),
    )
    return {
        "count": data["count"] or 0,
        "total_amount": data["total_amount"] or 0,
    }


def get_todays_partially_paid_sales(user=None):
    today = timezone.localdate()
    qs = Sales.objects.filter(
        sale_date=today,
        balance__gt=0,
        amount_paid__gt=0,
        is_cancelled=False  # Exclude cancelled
    )
    if user:
        qs = qs.filter(recorded_by=user)
    data = qs.aggregate(
        count=Count("id"),
        total_received=Sum("amount_paid"),  # excludes change
    )
    return {
        "count": data["count"] or 0,
        "total_received": data["total_received"] or 0,
    }


def get_todays_collection_rate(user=None):
    today = timezone.localdate()
    qs = Sales.objects.filter(sale_date=today, is_cancelled=False)  # Exclude cancelled
    if user:
        qs = qs.filter(recorded_by=user)

    totals = qs.aggregate(
        total_sales=Sum("total_amount"),
        total_received=Sum("amount_paid"),  # excludes change
    )

    if not totals["total_sales"]:
        return 0

    return round((totals["total_received"] / totals["total_sales"]) * 100, 2)


# ===========================
# SALES ITEMS / PRODUCTS
# ===========================

def get_items_by_sale(sale):
    return SalesItem.objects.filter(order=sale)


def get_top_selling_products(limit=5):
    return (
        SalesItem.objects.filter(
            order__is_cancelled=False  # Exclude items from cancelled sales
        )
        .values("product__id", "product__name")
        .annotate(total_sold=Sum("base_quantity"))
        .order_by("-total_sold")[:limit]
    )



# ===========================
# PURCHASES
# ===========================

def get_all_orders():
    return PurchaseOrder.objects.all()


def get_orders_by_branch(branch):
    return PurchaseOrder.objects.filter(branch=branch)


def get_orders_by_supplier(supplier):
    return PurchaseOrder.objects.filter(supplier=supplier)


def get_orders_in_date_range(start, end):
    return PurchaseOrder.objects.filter(purchase_date__range=(start, end))


def get_total_purchases():
    """All-time total of purchase orders (same basis as the purchase reports)."""
    return PurchaseOrder.objects.aggregate(total=Sum("total_cost"))["total"] or 0


def get_order_by_id(order_id):
    return PurchaseOrder.objects.filter(id=order_id).first()


def get_items_by_order(order):
    return PurchaseOrderItem.objects.filter(order=order)


# ===========================
# STOCK
# ===========================

def get_all_stock_transfers():
    return StockTransfer.objects.all()


def get_stock_transfers_by_branch(branch):
    return StockTransfer.objects.filter(branch=branch)


def get_stock_movements_by_product(product):
    return StockMovement.objects.filter(product=product)


def get_stock_movements_by_store(store):
    return StockMovement.objects.filter(store=store)


def get_recent_stock_movements(limit=10):
    return StockMovement.objects.order_by("-timestamp")[:limit]


def get_all_stock_movements():
    return StockMovement.objects.all()


def get_stock_transfer_by_id(transfer_id):
    return StockTransfer.objects.filter(id=transfer_id).first()


# ===========================
# STOCK ADJUSTMENTS
# ===========================

def get_all_stock_adjustments():
    return StockAdjustment.objects.select_related(
        "product", "store", "created_by"
    ).order_by("-created_at")


def get_recent_stock_adjustments(limit=10):
    return StockAdjustment.objects.select_related(
        "product", "store", "created_by"
    ).order_by("-created_at")[:limit]


def get_pending_stock_adjustments():
    return StockAdjustment.objects.filter(status="pending")


def get_todays_stock_adjustments():
    today = timezone.localdate()
    return StockAdjustment.objects.filter(created_at__date=today)


def get_stock_adjustments_count():
    return StockAdjustment.objects.count()


def get_pending_stock_adjustments_count():
    return StockAdjustment.objects.filter(status="pending").count()


def get_total_revenue(start=None, end=None):
    """Revenue is what was sold (non-cancelled sales); costs are not deducted here.
    Optional start/end (inclusive) limit it to sales made in that period."""
    qs = Sales.objects.filter(is_cancelled=False)
    if start:
        qs = qs.filter(sale_date__gte=start)
    if end:
        qs = qs.filter(sale_date__lte=end)
    return qs.aggregate(total=Sum("total_amount"))["total"] or 0


def get_total_cogs(start=None, end=None):
    """
    Cost of goods sold: base units sold (active lines of non-cancelled sales)
    x each product's average purchase cost per base unit, the same method as
    the reports' purchase_cost_per_base_unit. Products with no purchase
    history count at zero cost. Optional start/end limit it to sales made in
    that period (the cost per unit is still the all-time average).
    """
    from decimal import Decimal
    from django.db.models import DecimalField
    lines = SalesItem.objects.filter(order__is_cancelled=False, is_cancelled=False)
    if start:
        lines = lines.filter(order__sale_date__gte=start)
    if end:
        lines = lines.filter(order__sale_date__lte=end)
    sold = dict(lines.values_list("product_id").annotate(q=Sum("base_quantity")))
    costs = (
        PurchaseOrderItem.objects.filter(product_id__in=sold.keys())
        .values("product_id")
        .annotate(
            cost=Sum(F("quantity") * F("unit_cost"), output_field=DecimalField()),
            base=Sum("base_quantity"),
        )
    )
    total = Decimal("0")
    for row in costs:
        if row["base"]:
            total += Decimal(row["cost"] or 0) / Decimal(row["base"]) * sold[row["product_id"]]
    return total


def get_net_profit(start=None, end=None):
    """Sales - cost of goods sold - expenses (optionally within start/end)."""
    from decimal import Decimal
    expenses = Expense.objects.all()
    if start:
        expenses = expenses.filter(date__gte=start)
    if end:
        expenses = expenses.filter(date__lte=end)
    total_expenses = expenses.aggregate(total=Sum("amount"))["total"] or 0
    return Decimal(get_total_revenue(start, end)) - get_total_cogs(start, end) - Decimal(total_expenses)
