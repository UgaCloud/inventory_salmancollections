"""
Stock levels in every unit of a product.

Stock is kept in the product's base unit (Inventory.quantity_in_stock).
A product's other units say how many base units they hold
(ProductUnitPrice.conversion_factor), so a base quantity can be shown as

  - a breakdown into whole units, biggest first:
        1,250 ml  ->  2 x Bottle 500 ml + 250 ml
        50 Piece  ->  2 x Carton (24) + 2 x Piece
  - counted in each bigger unit, always in whole units with what is left
    over in smaller units (never 2.35 Cartons):
        113 Piece  ->  Carton: 2 Carton + 1 Dozen + 5 Piece
                       Dozen:  9 Dozen + 5 Piece
"""
from dataclasses import dataclass, field
from django.db.models import Prefetch

from app.models.products import Inventory, ProductUnitPrice


@dataclass
class Unit:
    unit: object
    factor: int

    @property
    def name(self):
        return self.unit.name


def product_units(product):
    """
    The product's units, biggest first, one per unit (both price levels share
    a factor). Uses product.ordered_unit_prices when prefetched.
    """
    rows = getattr(product, 'ordered_unit_prices', None)
    if rows is None:
        rows = product.unit_prices.all()          # prefetched when the caller asked for it
    units, seen = [], set()
    for row in rows:
        if row.unit_id not in seen and row.conversion_factor >= 1:
            seen.add(row.unit_id)
            units.append(Unit(row.unit, int(row.conversion_factor)))
    return sorted(units, key=lambda u: (-u.factor, u.name))


@dataclass
class Level:
    """A base quantity of one product, in its units."""
    quantity: int
    units: list
    parts: list = field(default_factory=list)          # [(count, unit name)], whole units, biggest first
    per_unit: list = field(default_factory=list)       # [(Unit, text)]: counted from each bigger unit down

    @property
    def base_unit(self):
        return next((u for u in self.units if u.factor == 1), None)

    @property
    def base_name(self):
        return self.base_unit.name if self.base_unit else 'base units'

    @property
    def breakdown_text(self):
        return _text(self.parts, self.base_name)

    @property
    def other_units(self):
        """Counted in each bigger unit other than the biggest (whose count is breakdown_text)."""
        return self.per_unit[1:]

    @property
    def has_bigger_units(self):
        return any(u.factor > 1 for u in self.units)


def _text(parts, base_name):
    if not parts:
        return f'0 {base_name}'
    return ' + '.join(f'{count:,} {name}' for count, name in parts)


def _split(quantity, units, base_name):
    """Whole units of each of `units` in turn (biggest first), the rest in the base unit."""
    parts, left = [], quantity
    for unit in units:
        count, left = divmod(left, unit.factor)
        if count:
            parts.append((count, unit.name))
    if left:
        parts.append((left, base_name))
    return parts


def level(quantity, units):
    """A base quantity in whole units, biggest first, and counted from each bigger unit down."""
    quantity = int(quantity or 0)
    result = Level(quantity, units)
    bigger = [u for u in units if u.factor > 1]
    result.parts = _split(quantity, bigger, result.base_name)
    for i, unit in enumerate(bigger):
        result.per_unit.append((unit, _text(_split(quantity, bigger[i:], result.base_name), result.base_name)))
    return result


@dataclass
class ProductLevel:
    product: object
    units: list
    total: Level
    stores: list          # [(store, Level, reorder_level)]
    reorder_level: int

    @property
    def is_low(self):
        return self.total.quantity <= self.reorder_level

    @property
    def is_out(self):
        return self.total.quantity == 0


def product_levels(products, stores):
    """Stock of each product in the given stores, in every one of its units."""
    store_ids = {s.pk for s in stores}
    products = products.prefetch_related(
        Prefetch('unit_prices', to_attr='ordered_unit_prices',
                 queryset=ProductUnitPrice.objects.select_related('unit').order_by('conversion_factor', 'id')),
        Prefetch('inventories', to_attr='store_stock',
                 queryset=Inventory.objects.filter(store_id__in=store_ids).select_related('store').order_by('store__name')))
    out = []
    for product in products:
        units = product_units(product)
        rows = [inv for inv in product.store_stock]
        total = sum(inv.quantity_in_stock for inv in rows)
        out.append(ProductLevel(
            product, units, level(total, units),
            [(inv.store, level(inv.quantity_in_stock, units), inv.reorder_level) for inv in rows],
            sum(inv.reorder_level for inv in rows)))
    return out
