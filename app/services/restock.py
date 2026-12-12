"""
Acting on low stock: what to restock, how much, and reminders.

A product is low in a store when its stock is at or below the store's
reorder level (Inventory.reorder_level). For each low product:

  on order    stock already coming: pending purchase orders for the store,
              transfer requests to it not yet sent, transfers on their way.
              A product on order is handled: its alert stops counting.
  sold/day    average daily sales (sales lines plus pours into a blend
              display) over Settings > Stock "Sales history" days.
  suggested   enough for "Order enough for" days at that rate, less what is
              in stock and on order; and always enough to get back above the
              reorder level. With no sales yet, up to twice the reorder level.

Managers reorder from suppliers (draft purchase orders, grouped by the
supplier each product was last bought from); everyone else asks another
store for stock (a transfer request). When a product stays low for
Settings > Notifications "Tell managers after" days with nothing on order,
the managers of that store get a stored notification, once.
"""
import math
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import timedelta

from django.contrib.auth.models import User
from django.core.cache import cache
from django.db import transaction
from django.db.models import F, Q, Sum
from django.urls import reverse
from django.utils import timezone

from app.models.products import Inventory, ProductUnitPrice


def settings():
    from app.models.organization import OrganizationSetting
    return OrganizationSetting.load()


# ---- Who ----

def is_manager(user):
    """Admins and anyone holding the Manager role (or group)."""
    from app.services.daily_cash import is_admin_user
    if not (user and user.is_authenticated):
        return False
    if is_admin_user(user) or user.groups.filter(name__iexact='Manager').exists():
        return True
    profile = getattr(user, 'profile', None)
    return bool(profile and profile.roles.filter(name__iexact='Manager').exists())


def managers_of(store):
    """Active managers whose stores include `store`."""
    from app.services.notifications import user_stores
    candidates = User.objects.filter(
        Q(is_superuser=True) | Q(groups__name__iexact='Manager') | Q(profile__roles__name__iexact='Manager')
        | Q(profile__roles__is_superuser=True), is_active=True).distinct()
    return [u for u in candidates if user_stores(u).filter(pk=store.pk).exists()]


# ---- What is coming ----

def on_order(store_ids, product_ids=None):
    """{(store_id, product_id): base units already coming} for these stores."""
    from app.models.transactions import PurchaseOrderItem, StockTransferItem, TransferRequestItem
    totals = defaultdict(int)

    def add(rows, store_key):
        for r in rows:
            totals[(r[store_key], r['product_id'])] += r['qty'] or 0

    pos = PurchaseOrderItem.objects.filter(order__store_id__in=store_ids, order__status='PENDING')
    requests = TransferRequestItem.objects.filter(transfer_request__to_store_id__in=store_ids,
                                                  transfer_request__status__in=['pending', 'approved'],
                                                  transfer_request__stock_transfers__isnull=True)
    transfers = StockTransferItem.objects.filter(stock_transfer__to_store_id__in=store_ids,
                                                 stock_transfer__status__in=['pending', 'in_transit'])
    if product_ids is not None:
        pos, requests, transfers = (q.filter(product_id__in=product_ids) for q in (pos, requests, transfers))
    add(pos.values('order__store_id', 'product_id').annotate(qty=Sum('base_quantity')), 'order__store_id')
    add(requests.values('transfer_request__to_store_id', 'product_id').annotate(qty=Sum('base_quantity')),
        'transfer_request__to_store_id')
    add(transfers.values('stock_transfer__to_store_id', 'product_id').annotate(qty=Sum('base_quantity')),
        'stock_transfer__to_store_id')
    return dict(totals)


def low_stock(store_ids):
    """Low store stock rows (active products) for these stores."""
    return (Inventory.objects.filter(store_id__in=store_ids, product__is_active=True,
                                     quantity_in_stock__lte=F('reorder_level'))
            .select_related('product', 'store'))


# ---- How much ----

def daily_sales(store, product_ids, days):
    """{product_id: base units used per day} in this store over the last `days` days."""
    from app.models.blends import DisplayPour
    from app.models.transactions import SalesItem
    since = timezone.localdate() - timedelta(days=days)
    used = defaultdict(int)
    for r in (SalesItem.objects.filter(order__store=store, order__is_cancelled=False, is_cancelled=False,
                                       order__sale_date__gte=since, product_id__in=product_ids)
              .values('product_id').annotate(qty=Sum('base_quantity'))):
        used[r['product_id']] += r['qty'] or 0
    for r in (DisplayPour.objects.filter(store=store, date__gte=since, product_id__in=product_ids)
              .values('product_id').annotate(qty=Sum('quantity'))):
        used[r['product_id']] += r['qty'] or 0
    return {pid: qty / days for pid, qty in used.items()} if days else {}


def suggested_base(stock, reorder_level, coming, per_day, cover_days):
    """Base units to order: see the module docstring."""
    target = math.ceil(per_day * cover_days) if per_day > 0 else reorder_level * 2
    target = max(target, reorder_level + 1)
    return max(0, target - stock - coming)


@dataclass
class Line:
    inventory: Inventory
    coming: int
    per_day: float
    suggested: int                  # base units
    units: list = field(default_factory=list)   # [(unit, factor)] the product's units
    unit: object = None             # suggested unit to order in
    factor: int = 1
    quantity: int = 0               # in that unit
    supplier: object = None         # last bought from
    unit_cost: int = None           # last cost per `unit`

    @property
    def product(self):
        return self.inventory.product

    @property
    def stock(self):
        return self.inventory.quantity_in_stock

    @property
    def on_order(self):
        return self.coming > 0

    @property
    def is_out(self):
        return self.stock == 0

    @property
    def days_left(self):
        """Days the stock lasts at the current rate, or None without sales."""
        return int(self.stock / self.per_day) if self.per_day > 0 else None


def lines_for(store):
    """Every low product in the store, with suggestions, needing action first."""
    from app.models.transactions import PurchaseOrderItem
    config = settings()
    rows = list(low_stock([store.pk]))
    product_ids = [r.product_id for r in rows]
    coming = on_order([store.pk], product_ids)
    rates = daily_sales(store, product_ids, config.sales_history_days)
    units = defaultdict(list)
    for up in (ProductUnitPrice.objects.filter(product_id__in=product_ids, price_level=ProductUnitPrice.RETAIL)
               .select_related('unit').order_by('conversion_factor')):
        units[up.product_id].append((up.unit, int(up.conversion_factor)))
    # The last purchase of each product: its supplier, unit and cost
    last = {}
    for item in (PurchaseOrderItem.objects.filter(product_id__in=product_ids).select_related('order__supplier', 'unit')
                 .order_by('-order__purchase_date', '-id')):
        last.setdefault(item.product_id, item)

    lines = []
    for inv in rows:
        per_day = rates.get(inv.product_id, 0)
        base = suggested_base(inv.quantity_in_stock, inv.reorder_level, coming.get((store.pk, inv.product_id), 0),
                              per_day, config.reorder_cover_days)
        line = Line(inv, coming.get((store.pk, inv.product_id), 0), per_day, base, units[inv.product_id])
        bought = last.get(inv.product_id)
        factors = dict((u.pk, f) for u, f in line.units)
        if bought and bought.unit_id in factors:
            line.unit, line.factor = bought.unit, factors[bought.unit_id]
            line.supplier, line.unit_cost = bought.order.supplier, int(bought.unit_cost)
        elif line.units:
            line.unit, line.factor = line.units[-1]          # the biggest unit
        line.quantity = math.ceil(base / line.factor) if line.factor else base
        lines.append(line)
    lines.sort(key=lambda l: (l.on_order, not l.is_out, l.days_left if l.days_left is not None else 10 ** 6,
                              l.product.name))
    return lines


# ---- Acting ----

def create_purchase_orders(store, picks, user):
    """
    Draft (pending) purchase orders from the reorder page, one per supplier.
    picks: [(product, unit, quantity, unit_cost, supplier)]. Returns the orders.
    """
    from app.models.transactions import PurchaseOrder, PurchaseOrderItem
    by_supplier = defaultdict(list)
    for pick in picks:
        by_supplier[pick[4]].append(pick)
    orders = []
    with transaction.atomic():
        for supplier, items in by_supplier.items():
            order = PurchaseOrder.objects.create(
                supplier=supplier, store=store, status='PENDING', recorded_by=user.username,
                note='Reorder of low stock (from the low stock reminder).')
            for product, unit, quantity, unit_cost, _ in items:
                PurchaseOrderItem.objects.create(order=order, product=product, unit=unit, quantity=quantity,
                                                 unit_cost=unit_cost)
            orders.append(order)
    return orders


def create_transfer_request(store, from_store, picks, user, note=''):
    """A transfer request asking `from_store` for low stock. picks: [(product, unit, quantity)]."""
    from app.models.transactions import TransferRequest, TransferRequestItem
    with transaction.atomic():
        request = TransferRequest.objects.create(
            requested_by=user, from_store=from_store, to_store=store, status='pending',
            note=(note or 'Restock of low stock (from the low stock reminder).'))
        for product, unit, quantity in picks:
            TransferRequestItem.objects.create(transfer_request=request, product=product, units=unit,
                                               quantity=quantity)
    return request


# ---- Reminders ----

def snooze(user, stores, days):
    """Hide these stores' low-stock alerts for `user` until the start of the day `days` days from now."""
    from app.models.notifications import StockAlertSnooze
    start = timezone.make_aware(timezone.datetime.combine(timezone.localdate() + timedelta(days=days),
                                                          timezone.datetime.min.time()))
    for store in stores:
        StockAlertSnooze.objects.update_or_create(user=user, store=store, defaults={'until': start})
    return start


def snoozed_store_ids(user):
    from app.models.notifications import StockAlertSnooze
    return set(StockAlertSnooze.objects.filter(user=user, until__gt=timezone.now()).values_list('store_id', flat=True))


def escalate(now=None):
    """
    Tell managers about products low for longer than the setting with nothing
    on order (each low spell once). Returns how many products were reported.
    """
    from app.models.notifications import Notification
    from app.services.notifications import notify
    config = settings()
    if not config.escalate_after_days:
        return 0
    now = now or timezone.now()
    rows = list(Inventory.objects.filter(product__is_active=True, store__is_active=True, escalated_at__isnull=True,
                                         low_since__lte=now - timedelta(days=config.escalate_after_days),
                                         quantity_in_stock__lte=F('reorder_level'))
                .select_related('product', 'store'))
    if not rows:
        return 0
    coming = on_order({r.store_id for r in rows}, {r.product_id for r in rows})
    by_store = defaultdict(list)
    for r in rows:
        if not coming.get((r.store_id, r.product_id)):
            by_store[r.store].append(r)
    reported = 0
    for store, items in by_store.items():
        names = ', '.join(i.product.name for i in items[:5]) + (f' and {len(items) - 5} more' if len(items) > 5 else '')
        days = config.escalate_after_days
        notify(managers_of(store), Notification.STOCK, f'low-{store.pk}-{now:%Y%m%d%H%M}-{items[0].pk}',
               f'Low stock not reordered at {store.name}',
               f'{len(items)} product{"s" if len(items) != 1 else ""} low for over {days} day{"s" if days != 1 else ""} '
               f'with nothing ordered: {names}.',
               f"{reverse('restock_reorder')}?store={store.pk}", tell_actor=True)
        Inventory.objects.filter(pk__in=[i.pk for i in items]).update(escalated_at=now)
        reported += len(items)
    return reported


def maybe_escalate():
    """Run the escalation check at most once an hour (the bell refresh calls this)."""
    if cache.add('restock-escalation-check', 1, 3600):
        try:
            escalate()
        except Exception:       # never break the bell over it; try again next time
            import logging
            logging.getLogger(__name__).exception('Low stock escalation check failed')
            cache.delete('restock-escalation-check')
