"""
Data correction for audit item 9 (see 42843c2).

Before that fix, a purchase line bought in a non-base unit (e.g. Carton,
CF 10) created an InventoryBatch holding base units but carrying the
per-Carton cost, so stock was valued at CF x its real cost. Purchase
order totals were also sometimes stored wrongly (base_quantity x cost, a
subset of lines after an edit, or 0).

This migration:
  1. Divides the batch unit_cost by the conversion factor, for purchase
     batches whose line unit has CF != 1 and whose cost still equals the
     line's per-unit cost (i.e. the inflated value). Rows already correct
     are left alone, so re-running changes nothing.
  2. Recomputes PurchaseOrder.total_cost as sum(quantity x unit_cost) for
     every order that has lines (orders without lines are left alone).

Not corrected: batches created by stock transfers (purchase_order_item is
NULL) whose average cost was taken from inflated source batches, sales
cost history already recorded, and CashFlow entries.

Reverse is a no-op: the original (wrong) values are not needed.
"""
from decimal import Decimal

from django.db import migrations


def correct_costs(apps, schema_editor):
    InventoryBatch = apps.get_model('app', 'InventoryBatch')
    ProductUnitPrice = apps.get_model('app', 'ProductUnitPrice')
    PurchaseOrder = apps.get_model('app', 'PurchaseOrder')

    cf_cache = {}

    def conversion_factor(product_id, unit_id):
        key = (product_id, unit_id)
        if key not in cf_cache:
            upp = ProductUnitPrice.objects.filter(product_id=product_id, unit_id=unit_id).first()
            cf_cache[key] = Decimal(str(upp.conversion_factor)) if upp and upp.conversion_factor else Decimal('1')
        return cf_cache[key]

    batches_fixed = 0
    batches = InventoryBatch.objects.filter(purchase_order_item__isnull=False).select_related('purchase_order_item')
    for batch in batches:
        poi = batch.purchase_order_item
        cf = conversion_factor(poi.product_id, poi.unit_id)
        if cf == 1 or cf <= 0:
            continue
        if Decimal(batch.unit_cost) != Decimal(poi.unit_cost):
            continue  # already corrected or set some other way
        batch.unit_cost = (Decimal(poi.unit_cost) / cf).quantize(Decimal('0.01'))
        batch.save(update_fields=['unit_cost'])
        batches_fixed += 1

    orders_fixed = 0
    for order in PurchaseOrder.objects.prefetch_related('items'):
        items = list(order.items.all())
        if not items:
            continue  # no lines to recompute from; keep whatever was recorded
        total = sum((Decimal(i.quantity) * Decimal(i.unit_cost) for i in items), Decimal('0'))
        if Decimal(order.total_cost) != total:
            order.total_cost = total
            order.save(update_fields=['total_cost'])
            orders_fixed += 1

    if batches_fixed or orders_fixed:
        print(f"\n    corrected {batches_fixed} purchase batch cost(s), {orders_fixed} purchase order total(s)")


class Migration(migrations.Migration):

    dependencies = [
        ('app', '0084_alter_inventorybatch_unit_cost'),
    ]

    operations = [
        migrations.RunPython(correct_costs, migrations.RunPython.noop),
    ]
