"""
Setting product prices quickly: with the product when it is added, and for
many products at once on the Price List page.

A product's prices are ProductUnitPrice rows: one per unit and price level
(Retail, and optionally Wholesale). The base unit has conversion factor 1;
a bigger unit (box, carton, 500 ml bottle) says how many base units it
holds, and both levels of a unit share that factor. Every row is checked
with ProductUnitPrice.clean(), the same rules as the product's own page.
"""
import csv
from dataclasses import dataclass, field
from decimal import Decimal

from django.core.exceptions import ValidationError
from django.db import transaction

from app.models.products import Product, ProductUnitPrice

RETAIL, WHOLESALE = ProductUnitPrice.RETAIL, ProductUnitPrice.WHOLESALE


def _messages(error):
    if hasattr(error, 'message_dict'):
        return ' '.join(m for msgs in error.message_dict.values() for m in msgs)
    return ' '.join(error.messages)


def set_unit_prices(product, unit, retail, wholesale=None, conversion_factor=None):
    """
    Set the Retail (required) and Wholesale (optional; None removes it)
    price of one unit of a product. conversion_factor is needed only when
    the unit is new to the product; an existing unit keeps its own.
    Returns the Retail row. Raises ValidationError with a message for staff.
    """
    if retail is None:
        raise ValidationError('Enter a Retail price.')
    for label, value in (('Retail', retail), ('Wholesale', wholesale)):
        if value is not None and value < 0:
            raise ValidationError(f'The {label} price cannot be negative.')
    existing = {row.price_level: row for row in ProductUnitPrice.objects.filter(product=product, unit=unit)}
    factor = next((row.conversion_factor for row in existing.values()), None)
    if factor is None:
        factor = Decimal(conversion_factor or 1)

    with transaction.atomic():
        saved = {}
        for level, price in ((RETAIL, retail), (WHOLESALE, wholesale)):
            row = existing.get(level)
            if price is None:
                if row is not None:
                    row.delete()
                continue
            row = row or ProductUnitPrice(product=product, unit=unit, price_level=level)
            row.conversion_factor = factor
            row.price = Decimal(price)
            try:
                row.full_clean()
            except ValidationError as e:
                raise ValidationError(_messages(e))
            row.save()
            saved[level] = row
    return saved[RETAIL]


@dataclass
class UnitRow:
    """One unit of one product on the Price List: its two price levels."""
    product: Product
    unit: object
    factor: int
    retail: object = None        # ProductUnitPrice or None
    wholesale: object = None

    @property
    def is_base(self):
        return self.factor == 1


@dataclass
class ProductRows:
    product: Product
    units: list = field(default_factory=list)

    @property
    def base_unit(self):
        return next((u.unit for u in self.units if u.is_base), None)


def price_list(products):
    """The products' prices grouped per unit (base unit first), for the Price List page."""
    products = list(products)
    rows = {p.pk: ProductRows(p) for p in products}
    by_unit = {}
    for up in (ProductUnitPrice.objects.filter(product__in=products).select_related('unit')
               .order_by('conversion_factor', 'unit__name')):
        key = (up.product_id, up.unit_id)
        if key not in by_unit:
            by_unit[key] = UnitRow(rows[up.product_id].product, up.unit, int(up.conversion_factor))
            rows[up.product_id].units.append(by_unit[key])
        setattr(by_unit[key], 'wholesale' if up.price_level == WHOLESALE else 'retail', up)
    return [rows[p.pk] for p in products]


EXPORT_COLUMNS = ['product_sku', 'product', 'unit', 'conversion_factor', 'price', 'price_level']


def export_csv(products, out):
    """Write the products' prices as CSV, in the columns the unit price import reads back."""
    writer = csv.writer(out)
    writer.writerow(EXPORT_COLUMNS)
    for entry in price_list(products):
        for u in entry.units:
            for row in (u.retail, u.wholesale):
                if row is not None:
                    writer.writerow([entry.product.sku, entry.product.name, u.unit.name, u.factor,
                                     int(row.price), row.get_price_level_display()])
