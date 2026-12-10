"""
The batch layer (InventoryBatch) must always add up to Inventory.quantity_in_stock
for each product and store. Every change to stock goes through these helpers so
the two stay in step.
"""
from django.utils import timezone
from datetime import date

from django.db.models import Q, Sum

from app.models.transactions import InventoryBatch


def draw_down_batches(product, store, quantity, first=None):
    """
    Take `quantity` base units out of the product's batches in `store`.

    Order: the `first` batches (e.g. a purchase line's own), then unexpired
    batches FIFO (earliest expiry, then oldest), then expired ones -- expired
    stock that is sold or removed must leave the batch layer too, otherwise
    batches end up holding more than is in stock.

    Returns the units that no batch could cover (0 when batches matched stock).
    """
    to_remove = int(quantity)
    if to_remove <= 0:
        return 0
    today = timezone.localdate()
    base = InventoryBatch.objects.select_for_update().filter(product=product, store=store, remaining_quantity__gt=0)
    first_ids = list(first.values_list('id', flat=True)) if first is not None else []
    ordered = list(base.filter(id__in=first_ids).order_by('-received_date', '-id')) if first_ids else []
    rest = base.exclude(id__in=first_ids)
    ordered += list(rest.filter(Q(expiry_date__gte=today) | Q(expiry_date__isnull=True))
                    .order_by('expiry_date', 'received_date', 'id'))
    ordered += list(rest.filter(expiry_date__lt=today).order_by('expiry_date', 'received_date', 'id'))
    for batch in ordered:
        if to_remove <= 0:
            break
        take = min(batch.remaining_quantity, to_remove)
        batch.remaining_quantity -= take
        batch.save(update_fields=['remaining_quantity'])
        to_remove -= take
    return to_remove


def fallback_unit_cost(product, store):
    """
    Cost per base unit for stock that arrives without one (returns, adjustments
    entered without a cost, opening stock): the latest non-zero batch cost in
    the store, else in any store, else 0.
    """
    batches = InventoryBatch.objects.filter(product=product).exclude(unit_cost=0)
    latest = batches.filter(store=store).order_by('-received_date', '-id').first() or \
        batches.order_by('-received_date', '-id').first()
    return latest.unit_cost if latest else 0


def add_stock_batch(product, store, quantity, unit_cost=None, purchase_order_item=None, expiry_date=None):
    """Record `quantity` base units arriving in `store` as a new batch."""
    quantity = int(quantity)
    if quantity <= 0:
        return None
    return InventoryBatch.objects.create(
        product=product,
        store=store,
        quantity=quantity,
        remaining_quantity=quantity,
        unit_cost=fallback_unit_cost(product, store) if unit_cost is None else unit_cost,
        purchase_order_item=purchase_order_item,
        expiry_date=expiry_date,
    )


def reconcile_batches(product, store, stock):
    """
    Make the product's batches in `store` add up to `stock` base units.

    Surplus is drawn from the oldest batches first: by FIFO those were the
    first to be consumed, so stock on hand belongs to the latest receipts.
    A shortfall is added as one batch at the fallback cost.
    Returns (batch total before, change made).
    """
    current = InventoryBatch.objects.filter(product=product, store=store).aggregate(
        q=Sum('remaining_quantity'))['q'] or 0
    diff = int(stock) - current
    if diff > 0:
        add_stock_batch(product, store, diff)
    elif diff < 0:
        to_remove = -diff
        for batch in InventoryBatch.objects.select_for_update().filter(
                product=product, store=store, remaining_quantity__gt=0).order_by('received_date', 'id'):
            if to_remove <= 0:
                break
            take = min(batch.remaining_quantity, to_remove)
            batch.remaining_quantity -= take
            batch.save(update_fields=['remaining_quantity'])
            to_remove -= take
    return current, diff
