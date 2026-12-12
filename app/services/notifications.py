"""
Notifications in the header bell and on the Notifications page.

Two kinds:

1. Live alerts, worked out on each look and never stored, so they go away
   by themselves once dealt with: stock low or out, transfer requests
   waiting for approval or dispatch, transfers on their way, adjustments
   waiting, purchase orders not received, batches expiring, customers over
   their credit limit or long overdue, products with no price.

2. Stored notifications (app.models.Notification) for one person, made
   when something they started moves on: their transfer request approved
   or rejected, the stock sent or received, their adjustment applied.
   Created by app/signals/notification_signals.py; nobody is told about
   their own action.

Settings > Notifications turns each kind of alert (and the stored
updates) on or off and sets the expiry and overdue days.

Who sees what follows the person's role (module access, the same map as the
menu) and their stores: the stores of their staff record's branch. People
without a branch (and admins) see every store. Everyone, cashiers and sales
staff included, gets the stock alerts for their stores.
"""
from dataclasses import dataclass
from datetime import timedelta

from django.db import IntegrityError, transaction
from django.db.models import Count, F, Q
from django.urls import reverse
from django.utils import timezone

FEED_EVENTS = 8         # stored notifications shown in the bell


def settings():
    from app.models.organization import OrganizationSetting
    return OrganizationSetting.load()


def user_stores(user):
    """The active stores this person works with: their branch's stores, or all of them."""
    from app.models.products import StoreLocation
    stores = StoreLocation.objects.filter(is_active=True)
    if user.is_superuser:
        return stores
    from django.core.exceptions import ObjectDoesNotExist
    employee = None
    for path in (('profile', 'employee'), ('employee_profile',)):
        try:
            obj = user
            for attr in path:
                obj = getattr(obj, attr)
            employee = employee or obj
        except (ObjectDoesNotExist, AttributeError):
            pass
    branch_id = getattr(employee, 'branch_id', None)
    if branch_id and stores.filter(branch_id=branch_id).exists():
        return stores.filter(branch_id=branch_id)
    return stores


def can(user, url_name):
    from app.utils.module_mapping import user_has_url_access
    return user.is_superuser or user_has_url_access(user, url_name)


@dataclass
class Alert:
    key: str
    group: str          # Stock, Transfers, Purchases, Customers, Products
    level: str          # danger, warning, info
    title: str
    text: str
    url: str
    count: int


def _plural(n, word, plural=None):
    return f'{n:,} {word if n == 1 else (plural or word + "s")}'


def stock_alerts(user, stores):
    """
    One alert per store with low products still needing action: products
    already on order (app/services/restock.py) and stores this person
    snoozed are left out. Managers are sent to reorder, everyone else to
    request stock from another store.
    """
    from app.services import restock
    snoozed = restock.snoozed_store_ids(user)
    store_ids = [s.pk for s in stores if s.pk not in snoozed]
    rows = list(restock.low_stock(store_ids).values('store_id', 'store__name', 'product_id', 'quantity_in_stock'))
    if not rows:
        return []
    coming = restock.on_order(store_ids, {r['product_id'] for r in rows})
    by_store = {}
    for r in rows:
        entry = by_store.setdefault(r['store_id'], {'name': r['store__name'], 'out': 0, 'low': 0, 'coming': 0})
        if coming.get((r['store_id'], r['product_id'])):
            entry['coming'] += 1
        elif r['quantity_in_stock'] == 0:
            entry['out'] += 1
        else:
            entry['low'] += 1
    page = 'restock_reorder' if restock.is_manager(user) else 'restock_request'
    alerts = []
    for store_id, e in sorted(by_store.items(), key=lambda kv: kv[1]['name']):
        if not (e['out'] or e['low']):
            continue                    # everything low is already on order
        parts = []
        if e['out']:
            parts.append(f"{_plural(e['out'], 'product')} out of stock")
        if e['low']:
            parts.append(f"{_plural(e['low'], 'product')} running low")
        text = ', '.join(parts) + (f" ({e['coming']:,} more already on order)." if e['coming'] else '.')
        alerts.append(Alert(f'stock-{store_id}', 'Stock', 'danger' if e['out'] else 'warning',
                            f"Restock {e['name']}", text, f"{reverse(page)}?store={store_id}", e['out'] + e['low']))
    return alerts


def transfer_alerts(user, stores):
    from app.models.transactions import StockAdjustment, StockTransfer, TransferRequest
    alerts = []
    if can(user, 'transfer_request_for_approval'):
        n = TransferRequest.objects.filter(Q(from_store__in=stores) | Q(to_store__in=stores),
                                           status='pending').distinct().count()
        if n:
            alerts.append(Alert('requests-pending', 'Transfers', 'warning', 'Transfer requests to approve',
                                f"{_plural(n, 'request')} waiting for approval.",
                                reverse('transfer_request_for_approval'), n))
    if can(user, 'stock_transfer_list'):
        n = TransferRequest.objects.filter(from_store__in=stores, status='approved',
                                           stock_transfers__isnull=True).distinct().count()
        if n:
            alerts.append(Alert('requests-to-send', 'Transfers', 'info', 'Approved requests to send',
                                f"{_plural(n, 'approved request')} not dispatched yet.",
                                reverse('transfer_request_list'), n))
        n = StockTransfer.objects.filter(to_store__in=stores, status='in_transit').count()
        if n:
            alerts.append(Alert('transfers-incoming', 'Transfers', 'info', 'Stock on its way',
                                f"{_plural(n, 'transfer')} in transit to your store, to be received.",
                                reverse('stock_transfer_list'), n))
    if can(user, 'stock_adjustment_list'):
        refs = (StockAdjustment.objects.filter(store__in=stores, status='pending')
                .values('store_id', 'reference').distinct().count())
        if refs:
            alerts.append(Alert('adjustments-pending', 'Stock', 'warning', 'Stock adjustments to apply',
                                f"{_plural(refs, 'adjustment')} waiting to be applied.",
                                reverse('stock_adjustment_list'), refs))
    return alerts


def purchase_alerts(user, stores):
    from app.models.transactions import PurchaseOrder
    if not can(user, 'purchase_order_list'):
        return []
    pending = PurchaseOrder.objects.filter(store__in=stores, status='PENDING')
    n = pending.count()
    if not n:
        return []
    late = pending.filter(expected_date__lt=timezone.localdate()).count()
    text = f"{_plural(n, 'purchase order')} not received yet"
    text += f", {late:,} past the expected date." if late else '.'
    return [Alert('purchases-pending', 'Purchases', 'warning' if late else 'info', 'Purchase orders to receive',
                  text, reverse('purchase_order_list'), n)]


def expiring_batches(stores, days):
    from app.models.transactions import InventoryBatch
    today = timezone.localdate()
    return (InventoryBatch.objects.filter(store__in=stores, remaining_quantity__gt=0, expiry_date__isnull=False,
                                          expiry_date__lte=today + timedelta(days=days))
            .select_related('product', 'store').order_by('expiry_date'))


def expiry_alerts(user, stores, days):
    batches = list(expiring_batches(stores, days))
    if not batches:
        return []
    today = timezone.localdate()
    expired = sum(1 for b in batches if b.expiry_date < today)
    text = f"{_plural(len(batches) - expired, 'batch', 'batches')} expiring within {days} days"
    text += f", {expired:,} already expired." if expired else '.'
    return [Alert('batches-expiring', 'Stock', 'danger' if expired else 'warning', 'Batches expiring', text,
                  f"{reverse('notifications')}#expiry", len(batches))]


def customer_alerts(user, stores, overdue_days):
    from app.models.customers import Customer
    from app.services.receivables import open_sales
    if not can(user, 'customer_list'):
        return []
    alerts = []
    over = Customer.objects.filter(credit_limit__isnull=False, balance__gt=F('credit_limit')).count()
    if over:
        alerts.append(Alert('customers-over-limit', 'Customers', 'danger', 'Customers over their credit limit',
                            f"{_plural(over, 'customer')} owing more than their limit.",
                            reverse('customer_list'), over))
    cutoff = timezone.localdate() - timedelta(days=overdue_days)
    late = (open_sales().filter(store__in=stores, customer__isnull=False, sale_date__lt=cutoff)
            .values('customer').distinct().count())
    if late:
        alerts.append(Alert('customers-overdue', 'Customers', 'warning', 'Overdue customer balances',
                            f"{_plural(late, 'customer')} with sales unpaid for over {overdue_days} days.",
                            reverse('receivables') if can(user, 'receivables') else reverse('customer_list'), late))
    return alerts


def product_alerts(user):
    from django.db.models import Exists, OuterRef
    from app.models.products import Product, ProductUnitPrice
    if not can(user, 'price_list'):
        return []
    n = Product.objects.filter(is_active=True).exclude(
        Exists(ProductUnitPrice.objects.filter(product=OuterRef('pk')))).count()
    if not n:
        return []
    return [Alert('products-unpriced', 'Products', 'warning', 'Products without a price',
                  f"{_plural(n, 'product')} can't be sold or bought until priced.",
                  f"{reverse('price_list')}?show=missing", n)]


def live_alerts(user):
    """Everything needing this person's attention now, most urgent groups first."""
    if not user.is_authenticated:
        return []
    stores = user_stores(user)
    config = settings()
    alerts = []
    if config.alert_low_stock:
        alerts += stock_alerts(user, stores)
    if config.alert_transfers:
        alerts += transfer_alerts(user, stores)
    if config.alert_expiry:
        alerts += expiry_alerts(user, stores, config.alert_expiry_days)
    if config.alert_purchases:
        alerts += purchase_alerts(user, stores)
    if config.alert_customers:
        alerts += customer_alerts(user, stores, config.alert_overdue_days)
    if config.alert_unpriced:
        alerts += product_alerts(user)
    if config.sales_approval:
        alerts += sale_flow_alerts(user, stores)
    return alerts


def sale_flow_alerts(user, stores):
    """Cashier approval: sales to take payment for (cashiers) and to hand over (dispatch staff)."""
    from app.services import sale_flow
    alerts = []
    if sale_flow.can_take_payment(user):
        n = sale_flow.awaiting(stores).count()
        if n:
            alerts.append(Alert('sales-awaiting', 'Sales', 'warning', 'Customers to pay',
                                f'{_plural(n, "sale")} waiting at the cashier.', reverse('sales_cashier'), n))
    n = sale_flow.ready(stores).count() if sale_flow.can_dispatch(user) else 0
    if n:
        alerts.append(Alert('sales-ready', 'Sales', 'info', 'Items to hand over',
                            f'{_plural(n, "paid sale")} ready to dispatch.', reverse('sales_dispatch'), n))
    return alerts


def low_stock_rows(stores):
    """Products at or below their reorder level, per store, for the Notifications page."""
    from app.models.products import Inventory
    from app.services.stock_levels import level, product_units
    rows = (Inventory.objects.filter(store__in=stores, product__is_active=True,
                                     quantity_in_stock__lte=F('reorder_level'))
            .select_related('product', 'store').prefetch_related('product__unit_prices__unit')
            .order_by('store__name', 'quantity_in_stock', 'product__name'))
    from app.services.restock import on_order
    rows = list(rows)
    coming = on_order({inv.store_id for inv in rows}, {inv.product_id for inv in rows}) if rows else {}
    return [(inv, level(inv.quantity_in_stock, product_units(inv.product)), coming.get((inv.store_id, inv.product_id), 0))
            for inv in rows]


# ---- Stored notifications ----

def notify(users, kind, key, title, message='', url='', tell_actor=False):
    """
    Tell each of `users` (duplicates and None ignored) once per key, never
    the person whose action caused it (unless tell_actor: for checks that
    merely run during someone's request).
    """
    from app.models.notifications import Notification
    from app.services.controls import current_user
    if not settings().notify_updates:
        return
    actor_id = None if tell_actor else getattr(current_user(), 'pk', None)
    seen = set()
    for user in users:
        if user is None or user.pk in seen or user.pk == actor_id or not user.is_active:
            continue
        seen.add(user.pk)
        try:
            with transaction.atomic():
                Notification.objects.create(user=user, kind=kind, key=key[:120], title=title[:150],
                                            message=message, url=url)
        except IntegrityError:
            pass        # already told


def unread_count(user):
    return user.notifications.filter(is_read=False).count()


def feed(user):
    """What the bell shows: live alerts and the latest stored notifications."""
    alerts = live_alerts(user)
    events = list(user.notifications.all()[:FEED_EVENTS])
    unread = unread_count(user)
    return {
        'count': len(alerts) + unread,
        'unread': unread,
        'alerts': [a.__dict__ for a in alerts],
        'events': [{'id': n.pk, 'title': n.title, 'message': n.message, 'read': n.is_read,
                    'url': reverse('notification_open', args=[n.pk]),
                    'when': timezone.localtime(n.created_at).isoformat()} for n in events],
    }
