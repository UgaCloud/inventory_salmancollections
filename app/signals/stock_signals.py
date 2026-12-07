from django.db.models.signals import post_save, pre_save, post_delete, pre_delete
from django.dispatch import receiver
from django.db import transaction
from django.db.models import Q, Sum
from app.models.products import Inventory, Product, ProductUnitPrice
from app.models.transactions import PurchaseOrderItem, StockMovement, InventoryBatch
from datetime import date
from decimal import Decimal


# ---------------------------------------------------------------------------
# Purchase order stock
#
# Stock from a purchase order is in inventory only while the order's
# stock_received flag is True. It is set when the order is marked RECEIVED
# (PurchaseOrder.apply_stock_status) and cleared when it goes back to
# PENDING. While it is False, saving or deleting lines does not touch stock.
# ---------------------------------------------------------------------------

def purchase_line_base_quantity(item):
    """Base units for a purchase line (falls back to quantity x CF)."""
    if item.base_quantity:
        return int(item.base_quantity)
    unit_price = ProductUnitPrice.objects.filter(product_id=item.product_id, unit_id=item.unit_id).first()
    return int(item.quantity * (unit_price.conversion_factor if unit_price else 1))


def purchase_line_base_cost(item):
    """Cost per BASE unit: unit_cost is per chosen unit (item 9)."""
    unit_price = ProductUnitPrice.objects.filter(product_id=item.product_id, unit_id=item.unit_id).first()
    cf = Decimal(str(unit_price.conversion_factor)) if unit_price and unit_price.conversion_factor else Decimal('1')
    return (Decimal(item.unit_cost) / cf).quantize(Decimal('0.01'))


def add_purchased_stock(item, quantity, note='Purchase Order'):
    """Put `quantity` base units of a purchase line into its order's store."""
    if quantity <= 0:
        return
    order = item.order
    inventory, _ = Inventory.objects.select_for_update().get_or_create(product=item.product, store=order.store)
    inventory.quantity_in_stock += quantity
    inventory.save()
    InventoryBatch.objects.create(
        product=item.product,
        store=order.store,
        quantity=quantity,
        remaining_quantity=quantity,
        unit_cost=purchase_line_base_cost(item),  # per BASE unit
        purchase_order_item=item,
        expiry_date=item.expiry_date,
    )
    StockMovement.objects.create(
        product=item.product,
        store=order.store,
        transaction_type='IN',
        quantity=quantity,
        transaction_id=order.id,
        note=note,
        units_in_stock=inventory.quantity_in_stock,
        user=getattr(order, 'recorded_by', 'system')
    )


def remove_purchased_stock(item_id, product, order, quantity, note):
    """Take `quantity` base units back out: this line's own batches first, then FIFO."""
    if quantity <= 0:
        return
    from app.services.batches import draw_down_batches
    store = order.store
    draw_down_batches(product, store, quantity,
                      first=InventoryBatch.objects.filter(purchase_order_item_id=item_id))

    inventory, _ = Inventory.objects.select_for_update().get_or_create(product=product, store=store)
    inventory.quantity_in_stock -= quantity
    inventory.save()
    StockMovement.objects.create(
        product=product,
        store=store,
        transaction_type='OUT',
        quantity=-quantity,
        transaction_id=order.id,
        note=note,
        units_in_stock=inventory.quantity_in_stock,
        user=getattr(order, 'recorded_by', 'system')
    )


@receiver(pre_save, sender=PurchaseOrderItem)
def store_old_purchase_line(sender, instance, **kwargs):
    """Remember what the line put into stock before this edit."""
    if not instance.pk:
        return
    old = PurchaseOrderItem.objects.filter(pk=instance.pk).first()
    if old is None:
        return
    instance._old_product_id = old.product_id
    instance._old_base = purchase_line_base_quantity(old)
    instance._old_unit_cost = old.unit_cost
    instance._old_unit_id = old.unit_id


@receiver(post_save, sender=PurchaseOrderItem)
def update_inventory_on_purchase(sender, instance, created, **kwargs):
    order = instance.order
    if not order.stock_received:
        return  # stock is added when the order is received

    with transaction.atomic():
        new_base = purchase_line_base_quantity(instance)
        if created or not hasattr(instance, '_old_base'):
            add_purchased_stock(instance, new_base)
            return

        if instance._old_product_id != instance.product_id:
            old_product = Product.objects.get(pk=instance._old_product_id)
            remove_purchased_stock(instance.pk, old_product, order, instance._old_base,
                                   'Purchase line changed (product removed)')
            add_purchased_stock(instance, new_base, 'Purchase line changed (product added)')
            return

        diff = new_base - instance._old_base
        if diff > 0:
            add_purchased_stock(instance, diff, 'Stock (update)')
        elif diff < 0:
            remove_purchased_stock(instance.pk, instance.product, order, -diff, 'Stock (update, reduce)')

        # Cost or unit changed: revalue what is left of this line's batches
        if instance._old_unit_cost != instance.unit_cost or instance._old_unit_id != instance.unit_id:
            InventoryBatch.objects.filter(purchase_order_item=instance).update(
                unit_cost=purchase_line_base_cost(instance))


@receiver(pre_delete, sender=PurchaseOrderItem)
def update_inventory_on_purchase_delete(sender, instance, **kwargs):
    # pre_delete: the line's batches still point at it (SET_NULL runs before
    # post_delete), so they can be drawn down first
    order = instance.order
    if not order.stock_received:
        return
    with transaction.atomic():
        remove_purchased_stock(instance.pk, instance.product, order,
                               purchase_line_base_quantity(instance), 'Purchase Order Item deleted')

@receiver(post_save, sender=Inventory)
def log_stockmovement_on_inventory_insert_update(sender, instance, created, **kwargs):
    with transaction.atomic():
        if created:
            StockMovement.objects.create(
                product=instance.product,
                store=instance.store,
                transaction_type='Initial Stock',
                quantity=instance.quantity_in_stock,
                transaction_id=None,
                note='Inventory created',
                units_in_stock=instance.quantity_in_stock,
                user='system'
            )

@receiver(post_delete, sender=Inventory)
def log_stockmovement_on_inventory_delete(sender, instance, **kwargs):
    with transaction.atomic():
        StockMovement.objects.create(
            product=instance.product,
            store=instance.store,
            transaction_type='Removed',
            quantity=-instance.quantity_in_stock,
            transaction_id=None,
            note='Inventory deleted',
            units_in_stock=0,
            user='system'
        )
