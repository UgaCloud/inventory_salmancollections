# Retail / Wholesale price levels for product unit prices.
#
# 1. Drop the unique constraint on ProductUnitPrice. The migration history says
#    it is (product, unit), but some databases carry a different one from
#    migrations on other branches (product, unit, conversion_factor) or from
#    an earlier version of this change (product, unit, price), so the database
#    side drops whichever unique constraint covers product and unit.
# 2. Add price_level (default Retail) to ProductUnitPrice and SalesItem.
# 3. Where a product already has the same unit more than once, the highest
#    price stays Retail and the next one becomes Wholesale. More than two rows
#    for one unit cannot be mapped and stops the migration.
# 4. Make (product, unit, price_level) unique.

from django.db import migrations, models


def drop_product_unit_unique(apps, schema_editor):
    model = apps.get_model('app', 'ProductUnitPrice')
    with schema_editor.connection.cursor() as cursor:
        constraints = schema_editor.connection.introspection.get_constraints(cursor, model._meta.db_table)
    for name, info in constraints.items():
        if info['unique'] and not info['primary_key'] and {'product_id', 'unit_id'} <= set(info['columns'] or []):
            schema_editor.execute(schema_editor._delete_unique_sql(model, name))


def assign_levels_to_duplicates(apps, schema_editor):
    ProductUnitPrice = apps.get_model('app', 'ProductUnitPrice')
    groups = {}
    for row in ProductUnitPrice.objects.order_by('product_id', 'unit_id', '-price', 'id'):
        groups.setdefault((row.product_id, row.unit_id), []).append(row)
    for (product_id, unit_id), rows in groups.items():
        if len(rows) > 2:
            raise RuntimeError(
                f"Product {product_id} has {len(rows)} prices for unit {unit_id}; only Retail and Wholesale "
                f"are supported. Remove the extra rows and run the migration again."
            )
        if len(rows) == 2:
            rows[1].price_level = 'WHOLESALE'   # the lower price
            rows[1].save(update_fields=['price_level'])


def no_op(apps, schema_editor):
    pass


class Migration(migrations.Migration):

    dependencies = [
        ('app', '0087_backfill_line_base_quantity'),
    ]

    operations = [
        migrations.SeparateDatabaseAndState(
            state_operations=[
                migrations.AlterUniqueTogether(name='productunitprice', unique_together=set()),
            ],
            database_operations=[
                migrations.RunPython(drop_product_unit_unique, no_op),
            ],
        ),
        migrations.AddField(
            model_name='productunitprice',
            name='price_level',
            field=models.CharField(choices=[('RETAIL', 'Retail'), ('WHOLESALE', 'Wholesale')], default='RETAIL', max_length=10),
        ),
        migrations.AddField(
            model_name='salesitem',
            name='price_level',
            field=models.CharField(choices=[('RETAIL', 'Retail'), ('WHOLESALE', 'Wholesale')], default='RETAIL', max_length=10),
        ),
        migrations.RunPython(assign_levels_to_duplicates, no_op),
        migrations.AlterUniqueTogether(
            name='productunitprice',
            unique_together={('product', 'unit', 'price_level')},
        ),
        migrations.AlterModelOptions(
            name='productunitprice',
            options={'ordering': ['conversion_factor', 'price_level']},
        ),
    ]
