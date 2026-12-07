"""
Fill in base_quantity on old sale, purchase, transfer and transfer request
lines where it is stored as 0.

Those rows were written before base_quantity was kept up to date, so it
defaulted to 0. Stock code recomputes it when it is 0, but reports summing
base_quantity and PurchaseOrder.consumed_lines read the stored value.

base_quantity = quantity x the conversion factor of the line's unit for
that product (ProductUnitPrice). Lines with no conversion factor on record
(or a fractional result) are left at 0 and counted in the output. Only
rows with base_quantity = 0 and quantity > 0 are touched, so re-running
changes nothing. Reverse is a no-op.
"""
from decimal import Decimal

from django.db import migrations

LINE_MODELS = (
    ('SalesItem', 'unit'),
    ('PurchaseOrderItem', 'unit'),
    ('StockTransferItem', 'units'),
    ('TransferRequestItem', 'units'),
)


def backfill(apps, schema_editor):
    ProductUnitPrice = apps.get_model('app', 'ProductUnitPrice')
    factors = {
        (p, u): Decimal(str(cf))
        for p, u, cf in ProductUnitPrice.objects.values_list('product_id', 'unit_id', 'conversion_factor')
        if cf
    }
    for model_name, unit_field in LINE_MODELS:
        Model = apps.get_model('app', model_name)
        fixed = skipped = 0
        for line in Model.objects.filter(base_quantity=0, quantity__gt=0):
            cf = factors.get((line.product_id, getattr(line, f'{unit_field}_id')))
            base = Decimal(line.quantity) * cf if cf else None
            if base is None or base % 1:
                skipped += 1
                continue
            Model.objects.filter(pk=line.pk).update(base_quantity=int(base))
            fixed += 1
        if fixed or skipped:
            print(f'\n  {model_name}: base_quantity filled on {fixed} line(s), {skipped} left (no conversion factor)', end='')


class Migration(migrations.Migration):

    dependencies = [
        ('app', '0086_purchaseorder_stock_received'),
    ]

    operations = [
        migrations.RunPython(backfill, migrations.RunPython.noop),
    ]
