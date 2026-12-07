"""
Bulk import of product unit prices from a CSV file.

Columns (header names ignore case, spaces and dashes):
  product_sku | sku | product   SKU or exact product name; optional when
                                importing from a product's page
  unit | unit_name              unit of measure name (must exist)
  conversion_factor             base units per unit; optional: the unit's
                                existing factor, else 1
  price | unit_price            whole UGX
  price_level | level           Retail or Wholesale; blank = Retail

All or nothing: every row is checked with the same rules as the Add Unit
form (ProductUnitPrice.clean) and nothing is saved unless all rows are
valid. Setting a unit's conversion factor also updates its other price
level, since both levels of a unit share one factor.
"""
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation

from django.core.exceptions import ValidationError
from django.db import transaction

from app.services.csv_import import read_rows

COLUMNS = {
    'product': ['product_sku', 'sku', 'product', 'product_name'],
    'unit': ['unit', 'unit_name', 'unit_of_measure'],
    'conversion_factor': ['conversion_factor', 'conversion', 'factor'],
    'price': ['price', 'unit_price'],
    'price_level': ['price_level', 'level'],
}
LEVELS = {'retail': 'RETAIL', 'wholesale': 'WHOLESALE'}


@dataclass
class ImportResult:
    created: int = 0
    updated: int = 0
    errors: list = field(default_factory=list)   # (line number, message)

    @property
    def ok(self):
        return not self.errors


def _whole_number(raw, label):
    try:
        value = Decimal(raw.replace(',', ''))
    except InvalidOperation:
        raise ValueError(f'{label} "{raw}" is not a number')
    if value != value.to_integral_value():
        raise ValueError(f'{label} must be a whole number (got {raw})')
    return value.to_integral_value()


def import_unit_prices(data, default_product=None):
    from app.models.products import Product, ProductUnitPrice, UnitOfMeasure

    result = ImportResult()
    rows, found = read_rows(data, COLUMNS)
    missing = [n for n in ('unit', 'price') if not found[n]]
    if not found['product'] and default_product is None:
        missing.insert(0, 'product_sku')
    if missing:
        result.errors.append((1, f'Missing column(s): {", ".join(missing)}. Download the template for the expected columns.'))
        return result

    def value(row, name):
        return row[name]

    seen = {}
    with transaction.atomic():
        for line, row in rows:
            try:
                key = value(row, 'product')
                if key:
                    product = (Product.objects.filter(sku__iexact=key).first()
                               or Product.objects.filter(name__iexact=key).first())
                    if not product:
                        raise ValueError(f'no product with SKU or name "{key}"')
                elif default_product is not None:
                    product = default_product
                else:
                    raise ValueError('product is empty')

                unit_name = value(row, 'unit')
                unit = UnitOfMeasure.objects.filter(name__iexact=unit_name).first() if unit_name else None
                if not unit:
                    raise ValueError(f'unknown unit "{unit_name}"' if unit_name else 'unit is empty')

                level_raw = value(row, 'price_level')
                level = LEVELS.get(level_raw.lower(), None) if level_raw else 'RETAIL'
                if not level:
                    raise ValueError(f'price level must be Retail or Wholesale (got "{level_raw}")')

                if not value(row, 'price'):
                    raise ValueError('price is empty')
                price = _whole_number(value(row, 'price'), 'Price')

                cf_raw = value(row, 'conversion_factor')
                siblings = ProductUnitPrice.objects.filter(product=product, unit=unit)
                if cf_raw:
                    cf = _whole_number(cf_raw, 'Conversion factor')
                else:
                    existing = siblings.first()
                    cf = existing.conversion_factor if existing else Decimal(1)

                ident = (product.pk, unit.pk, level)
                if ident in seen:
                    raise ValueError(f'{product.name} / {unit.name} / {level.title()} is also on line {seen[ident]}')
                seen[ident] = line

                # Both levels of a unit share the factor: move the other level along
                siblings.exclude(price_level=level).exclude(conversion_factor=cf).update(conversion_factor=cf)

                pup = siblings.filter(price_level=level).first()
                is_new = pup is None
                if is_new:
                    pup = ProductUnitPrice(product=product, unit=unit, price_level=level)
                pup.conversion_factor, pup.price = cf, price
                pup.full_clean()
                pup.save()
                if is_new:
                    result.created += 1
                else:
                    result.updated += 1
            except ValidationError as e:
                msgs = [m for msgs in e.message_dict.values() for m in msgs] if hasattr(e, 'message_dict') else e.messages
                result.errors.append((line, ' '.join(msgs)))
            except ValueError as e:
                result.errors.append((line, str(e)[:1].upper() + str(e)[1:]))
        if result.errors:
            transaction.set_rollback(True)
            result.created = result.updated = 0
    return result
