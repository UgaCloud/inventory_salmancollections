"""
The shop's display: perfume poured out of whole stock bottles into the
display bottles that blends are made from, and sold as quick blends.

  Pour       whole bottles leave the store's stock (DisplayPour); their
             stock cost moves into the store's display (journal: Perfume in
             display / Inventory).
  Sell       a quick blend of n bottles of capacity c takes n x c from the
             display, at the display's average cost per unit at that moment
             (SalesItem.display_quantity / display_cost). That cost is cost
             of goods on the day of the sale (journal: Cost of goods sold /
             Perfume in display), with the empty bottles' own cost.

Each store has one display: blends mix brands, so the display is measured
in one unit (the poured products' base unit, e.g. ml) and valued at the
average cost of everything poured into it.

What is in the display = poured - sold. It can go below zero when blends
are sold before the bottles they came from were recorded as poured; such
sales are then costed at the average cost of all pours so far, and the
Pour into Display page shows the shortfall so the pours can be recorded.
"""
from collections import defaultdict
from datetime import timedelta
from decimal import ROUND_HALF_UP, Decimal

from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import F, Q, Sum
from django.db.models.functions import TruncDay, TruncMonth, TruncWeek
from django.utils import timezone

D0 = Decimal(0)


def quick_lines(store=None):
    """Quick blend lines that are sold (not cancelled), optionally for one store."""
    from app.models.transactions import SalesItem
    lines = SalesItem.objects.filter(display_quantity__gt=0, is_cancelled=False, order__is_cancelled=False)
    return lines.filter(order__store=store) if store is not None else lines


def level(store):
    """(quantity, value) in the store's display now: poured less sold."""
    from app.models.blends import DisplayPour
    poured = DisplayPour.objects.filter(store=store).aggregate(q=Sum('quantity'), v=Sum('cost'))
    sold = quick_lines(store).aggregate(q=Sum('display_quantity'), v=Sum('display_cost'))
    return ((poured['q'] or 0) - (sold['q'] or 0),
            Decimal(poured['v'] or 0) - Decimal(sold['v'] or 0))


def unit_cost(store):
    """Cost of one unit (e.g. 1 ml) taken from the store's display now; None if nothing was ever poured."""
    from app.models.blends import DisplayPour
    quantity, value = level(store)
    if quantity > 0 and value > 0:
        return value / quantity
    # Empty or overdrawn: the average of everything poured so far
    poured = DisplayPour.objects.filter(store=store).aggregate(q=Sum('quantity'), v=Sum('cost'))
    if poured['q']:
        return Decimal(poured['v'] or 0) / poured['q']
    return None


def cost_of(store, quantity):
    """Cost of taking `quantity` from the store's display (whole shillings), None if not known."""
    per_unit = unit_cost(store)
    if per_unit is None:
        return None
    return int((per_unit * quantity).quantize(Decimal(1), rounding=ROUND_HALF_UP))


def display_unit(store):
    """The unit the store's display is measured in (the first poured product's base unit)."""
    from app.models.blends import DisplayPour
    first = DisplayPour.objects.filter(store=store).select_related('product').order_by('id').first()
    return first.product.get_base_unit() if first else None


def by_brand(store):
    """
    What is left in the store's display, per poured product (brand): an
    ESTIMATE, since quick blends do not say what is in them. Each quick
    blend is taken to draw on every product in the display in proportion
    to how much of it is there; a blend sold before its bottles were
    recorded as poured is taken out of the next pours. The rows add up to
    the display's total (level()), which is exact; the value is split by
    each product's quantity left at its own pour cost.

    Returns (rows, shortfall): rows of {product, poured, left, value,
    share} with something left, largest first; shortfall = quantity sold
    beyond everything poured (the display is overdrawn).
    """
    from app.models.blends import DisplayPour
    events = [(p.created_at, 0, p.pk, p.product, p.quantity, p.cost)
              for p in DisplayPour.objects.filter(store=store).select_related('product')]
    events += [(l.order.created_at, 1, l.pk, None, l.display_quantity, None)
               for l in quick_lines(store).select_related('order')]
    events.sort(key=lambda e: (e[0], e[1], e[2]))

    left, poured, cost, products = defaultdict(lambda: D0), defaultdict(int), defaultdict(lambda: D0), {}
    shortfall = D0
    for _, kind, _, product, quantity, pour_cost in events:
        if kind == 0:
            products[product.pk] = product
            poured[product.pk] += quantity
            cost[product.pk] += Decimal(pour_cost or 0)
            covered = min(shortfall, Decimal(quantity))      # sold before it was recorded
            shortfall -= covered
            left[product.pk] += Decimal(quantity) - covered
            continue
        total = sum(left.values())
        take = min(Decimal(quantity), total)
        if total > 0:
            for pid in list(left):
                left[pid] -= take * left[pid] / total
        shortfall += Decimal(quantity) - take

    _, value = level(store)
    weights = {pid: left[pid] * (cost[pid] / poured[pid]) for pid in left if poured[pid] and left[pid] > 0}
    weight_total = sum(weights.values())
    total_left = sum(q for q in left.values() if q > 0)
    rows = []
    for pid, q in left.items():
        if q <= Decimal('0.5'):
            continue
        rows.append({'product': products[pid], 'poured': poured[pid],
                     'left': int(q.quantize(Decimal(1), rounding=ROUND_HALF_UP)),
                     'value': (value * weights.get(pid, D0) / weight_total) if weight_total else D0,
                     'share': (q / total_left * 100) if total_left else D0})
    rows.sort(key=lambda r: -r['left'])
    return rows, int(shortfall)


def displays(stores=None):
    """Every store's display now: exact totals and the per-brand estimate."""
    from app.models.products import StoreLocation
    out = []
    for store in (stores if stores is not None else StoreLocation.objects.filter(is_active=True).order_by('name')):
        unit = display_unit(store)
        if unit is None:
            continue
        quantity, value = level(store)
        brands, shortfall = by_brand(store)
        out.append({'store': store, 'unit': unit, 'quantity': quantity, 'value': value,
                    'per_unit': unit_cost(store), 'brands': brands, 'shortfall': shortfall})
    return out


def total_value():
    """Value of the perfume in every display (what the balance sheet shows as Perfume in display)."""
    from app.models.products import StoreLocation
    return sum((level(s)[1] for s in StoreLocation.objects.filter(display_pours__isnull=False).distinct()), D0)


# ── Pouring ──────────────────────────────────────────────────────────────

def _ref(pour):
    """What the stock movement log needs from the record that moved the stock."""
    from types import SimpleNamespace
    return SimpleNamespace(id=pour.pk, recorded_by=str(pour.recorded_by or 'system'))


def bottle_units(product):
    """The product's units bigger than its base unit (the bottle sizes it can be poured in)."""
    from app.models.products import ProductUnitPrice
    seen, units = set(), []
    for up in (ProductUnitPrice.objects.filter(product=product, conversion_factor__gt=1)
               .select_related('unit').order_by('conversion_factor')):
        if up.unit_id not in seen:
            seen.add(up.unit_id)
            units.append((up.unit, int(up.conversion_factor)))
    return units


def pourable_products():
    """Active products (not blend bottles) with a bottle size to pour, as plain data for the page."""
    from app.models.products import Product
    rows = []
    for product in (Product.objects.filter(is_active=True, blend_capacity__isnull=True)
                    .prefetch_related('unit_prices__unit').order_by('name')):
        prices = list(product.unit_prices.all())
        base = next((up.unit for up in prices if up.conversion_factor == 1), None)
        sizes, seen = [], set()
        for up in sorted(prices, key=lambda up: up.conversion_factor):
            if up.conversion_factor > 1 and up.unit_id not in seen:
                seen.add(up.unit_id)
                sizes.append({'id': up.unit_id, 'name': up.unit.name, 'holds': int(up.conversion_factor)})
        if base and sizes:
            rows.append({'id': product.pk, 'name': f'{product.name} ({product.brand})' if product.brand else product.name,
                         'base_unit': base.name, 'sizes': sizes})
    return rows


def record_pour(store, product, unit, bottles, user=None, note='', date=None):
    """
    Pour `bottles` whole bottles of `product` (bottle size `unit`) into the
    store's display: take them out of the store's stock and move their cost
    into the display. Raises ValidationError with a message for staff.
    """
    from app.models.blends import DisplayPour
    from app.models.products import Inventory
    from app.services import accounting
    from app.signals.sales_signals import _deduct_sold_stock

    if not isinstance(bottles, int) or bottles < 1:
        raise ValidationError('Enter how many whole bottles were poured (at least 1).')
    if product.blend_capacity:
        raise ValidationError(f'{product.name} is a blend bottle, not something to pour.')
    holds = dict((u.pk, factor) for u, factor in bottle_units(product)).get(unit.pk)
    if not holds:
        raise ValidationError(f'{unit} is not a bottle size of {product.name}. Add it under the product\'s '
                              f'unit prices (e.g. a 500 ml bottle = 500), then pour whole bottles of it.')
    base = product.get_base_unit()
    current = display_unit(store)
    if current is not None and base is not None and base.pk != current.pk:
        raise ValidationError(f"{store}'s display is measured in {current}, but {product.name} is kept in {base}. "
                              f'Only products measured in {current} can go into the same display.')
    quantity = bottles * holds
    day = date or timezone.localdate()

    with transaction.atomic():
        inventory = Inventory.objects.select_for_update().filter(product=product, store=store).first()
        in_stock = inventory.quantity_in_stock if inventory else 0
        if in_stock < quantity:
            have = in_stock // holds
            raise ValidationError(f'{store} has {have} whole {unit} of {product.name} in stock '
                                  f'({in_stock} {base or ""}), not {bottles}.')
        cost = (accounting.unit_cost(product.pk, day) * quantity).quantize(Decimal(1), rounding=ROUND_HALF_UP)
        pour = DisplayPour.objects.create(store=store, product=product, unit=unit, bottles=bottles,
                                          quantity=quantity, cost=cost, date=day, recorded_by=user, note=note or '')
        _deduct_sold_stock(product, store, quantity, _ref(pour), f'Poured into display ({bottles} x {unit})')
    return pour


def undo_pour(pour):
    """Put a pour's bottles back into stock and delete it (the journal entry goes with it)."""
    from app.signals.sales_signals import _return_sold_stock
    with transaction.atomic():
        _return_sold_stock(pour.product, pour.store, pour.quantity, _ref(pour),
                           f'Pour undone ({pour.bottles} x {pour.unit} back in stock)')
        pour.delete()


# ── Reporting ────────────────────────────────────────────────────────────

PERIODS = {'day': TruncDay, 'week': TruncWeek, 'month': TruncMonth}


def _key(value):
    return value.date() if hasattr(value, 'date') else value


def period_label(start, period):
    if period == 'month':
        return start.strftime('%B %Y')
    if period == 'week':
        end = start + timedelta(days=6)
        return f'{start:%d %b} - {end:%d %b %Y}'
    return start.strftime('%a %d %b %Y')


def blend_sales(start, end, store_id=None, period='day'):
    """
    Blend sales from `start` to `end`, grouped by day, week or month:
    quick blends (pieces, quantity from the display, revenue, cost),
    made-up blends (pieces, revenue) and what was poured into the display.
    """
    from app.models.blends import DisplayPour
    from app.models.transactions import SalesItem

    trunc = PERIODS.get(period, TruncDay)
    lines = SalesItem.objects.filter(is_blend=True, is_cancelled=False, order__is_cancelled=False,
                                     order__sale_date__range=(start, end))
    pours = DisplayPour.objects.filter(date__range=(start, end))
    if store_id:
        lines = lines.filter(order__store_id=store_id)
        pours = pours.filter(store_id=store_id)

    rows = defaultdict(lambda: defaultdict(lambda: D0))
    revenue = F('sale_price') * F('quantity') - F('vat_amount')
    for r in (lines.annotate(p=trunc('order__sale_date')).values('p')
              .annotate(quick_pieces=Sum('quantity', filter=Q(display_quantity__gt=0)),
                        quick_quantity=Sum('display_quantity'),
                        quick_revenue=Sum(revenue, filter=Q(display_quantity__gt=0)),
                        quick_cost=Sum('display_cost'),
                        mixed_pieces=Sum('quantity', filter=Q(display_quantity=0)),
                        mixed_revenue=Sum(revenue, filter=Q(display_quantity=0)))):
        row = rows[_key(r['p'])]
        for k, v in r.items():
            if k != 'p':
                row[k] += Decimal(v or 0)
    for r in pours.annotate(p=trunc('date')).values('p').annotate(bottles=Sum('bottles'), poured=Sum('quantity'),
                                                                  poured_cost=Sum('cost')):
        row = rows[_key(r['p'])]
        row['bottles'] += Decimal(r['bottles'] or 0)
        row['poured'] += Decimal(r['poured'] or 0)
        row['poured_cost'] += Decimal(r['poured_cost'] or 0)

    out, totals = [], defaultdict(lambda: D0)
    for key in sorted(rows):
        row = rows[key]
        row['revenue'] = row['quick_revenue'] + row['mixed_revenue']
        row['quick_profit'] = row['quick_revenue'] - row['quick_cost']
        for k, v in list(row.items()):
            totals[k] += v
        out.append(dict(row, start=key, label=period_label(key, period)))

    by_size = (lines.filter(display_quantity__gt=0).values('product__name', 'product__blend_capacity')
               .annotate(pieces=Sum('quantity'), revenue=Sum(revenue), cost=Sum('display_cost'))
               .order_by('-pieces'))
    by_product = (pours.values('product__name', 'unit__name')
                  .annotate(bottles=Sum('bottles'), poured=Sum('quantity'), cost=Sum('cost'))
                  .order_by('-bottles', 'product__name'))
    return {'rows': out, 'totals': dict(totals), 'by_size': list(by_size), 'by_product': list(by_product)}
