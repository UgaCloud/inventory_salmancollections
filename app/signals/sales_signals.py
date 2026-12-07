from django.db.models.signals import post_save, pre_save, post_delete
from django.dispatch import receiver
from django.db import transaction
from django.db.models import Q
from app.models.transactions import SalesItem
from app.models.products import Inventory, Product, ProductUnitPrice
from app.models.transactions import StockMovement
from app.models.transactions import InventoryBatch
from datetime import date

def _deduct_sold_stock(product, store, quantity, order, note):
    """Take `quantity` BASE units of product out of store (FIFO batches)."""
    from app.services.batches import draw_down_batches
    draw_down_batches(product, store, quantity)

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


def _return_sold_stock(product, store, quantity, order, note):
    """Put `quantity` BASE units of product back into store."""
    from app.views.salehelp import create_return_batch

    inventory, _ = Inventory.objects.select_for_update().get_or_create(product=product, store=store)
    inventory.quantity_in_stock += quantity
    inventory.save()

    create_return_batch(product, store, quantity)

    StockMovement.objects.create(
        product=product,
        store=store,
        transaction_type='IN',
        quantity=quantity,
        transaction_id=order.id,
        note=note,
        units_in_stock=inventory.quantity_in_stock,
        user=getattr(order, 'recorded_by', 'system')
    )


@receiver(post_save, sender=SalesItem)
def update_inventory_on_sale(sender, instance, created, **kwargs):
    from app.views.salehelp import sold_base_quantity

    order = instance.order
    store = order.store
    new_base = sold_base_quantity(instance)  # BASE UNITS

    with transaction.atomic():
        if created:
            if new_base:
                _deduct_sold_stock(instance.product, store, new_base, order, 'Sale')
            return

        if not hasattr(instance, '_old_base'):
            return
        # Cancelling a line/sale returns stock in return_stock_to_inventory()
        if instance.is_cancelled or instance._old_cancelled:
            return

        old_base = instance._old_base
        if instance._old_product_id != instance.product_id:
            # Product swapped: give the old product back in full, take the
            # new one in full (previously the old product was never restored)
            old_product = Product.objects.get(pk=instance._old_product_id)
            if old_base:
                _return_sold_stock(old_product, store, old_base, order, 'Sale (update, product changed)')
            if new_base:
                _deduct_sold_stock(instance.product, store, new_base, order, 'Sale (update, product changed)')
            return

        # Same product: compare in BASE units, so a unit change (2 Carton ->
        # 2 Piece) is a real change even though the typed quantity is equal
        diff = new_base - old_base
        if diff > 0:
            _deduct_sold_stock(instance.product, store, diff, order, 'Sale (update)')
        elif diff < 0:
            _return_sold_stock(instance.product, store, -diff, order, 'Sale (update, return)')


@receiver(pre_save, sender=SalesItem)
def store_old_sale_line(sender, instance, **kwargs):
    """Remember what this line took out of stock before the edit."""
    from app.views.salehelp import sold_base_quantity

    if not instance.pk:
        return
    old = SalesItem.objects.filter(pk=instance.pk).first()
    if old is None:
        return
    instance._old_product_id = old.product_id
    instance._old_base = sold_base_quantity(old)
    instance._old_cancelled = old.is_cancelled

@receiver(post_delete, sender=SalesItem)
def update_inventory_on_sale_delete(sender, instance, **kwargs):
    # Stock for cancelled sales/items was already returned by
    # return_stock_to_inventory(); returning it again would double-count.
    if instance.is_cancelled or instance.order.is_cancelled:
        return

    from app.views.salehelp import create_return_batch, sold_base_quantity

    returned_qty = sold_base_quantity(instance)  # BASE UNITS, not the UI quantity
    if not returned_qty:
        return

    with transaction.atomic():
        inventory = Inventory.objects.select_for_update().filter(
            product=instance.product,
            store=instance.order.store
        ).first()

        if inventory:
            inventory.quantity_in_stock += returned_qty
            inventory.save()

            # Keep batches in step with inventory so transfers can still
            # draw on this stock (apply_inventory_changes uses batches).
            create_return_batch(instance.product, instance.order.store, returned_qty)

            StockMovement.objects.create(
                product=instance.product,
                store=instance.order.store,
                transaction_type='IN',
                quantity=returned_qty,
                transaction_id=instance.order.id,
                note='Sale (delete)',
                units_in_stock=inventory.quantity_in_stock,
                user=getattr(instance.order, 'recorded_by', 'system')
            )