"""
Blends: several products mixed into one bottle and sold at the bottle's
fixed price (OrganizationSetting.enable_blends).

A blend is saved as ordinary sale lines:
  - the bottle line: the bottle product, 1 of its base unit, at the
    bottle's blend price for the chosen level (Retail or Wholesale; never
    its unit price, which is for selling it empty), is_blend=True;
  - one ingredient line per product: quantity in the product's base unit
    (e.g. ml), sale_price 0, blend_parent = the bottle line.
So stock deduction, cancellation, deletion, store moves and cost of goods
all work on them unchanged.

A quick blend is a blend made from the shop's display without saying
what is in it (app/services/display.py): "3 x 6 ml" is one bottle line of
3 bottles at the bottle's blend price, no ingredient lines; the bottles
leave stock and 18 ml leaves the display, costed when sold.

The Record Sale page sends the blends as JSON in the `blends` field:
  [{"recipe": 3 | null, "bottle": 12, "level": "RETAIL" | "WHOLESALE",
    "ingredients": [{"product": 5, "quantity": 4}, {"product": 7, "quantity": 2}]},
   {"quick": true, "bottle": 12, "level": "RETAIL", "quantity": 3}]
Prices are never taken from the browser.
"""
import json
from dataclasses import dataclass, field

from app.models.blends import BlendRecipe
from app.models.organization import OrganizationSetting
from app.models.products import Product, ProductUnitPrice
from app.models.transactions import SalesItem

CUSTOM_BLEND_NAME = 'Custom blend'
QUICK_BLEND_NAME = 'Quick blend'


def blends_enabled():
    return OrganizationSetting.load().enable_blends


@dataclass
class Ingredient:
    product: Product
    unit: object
    quantity: int


@dataclass
class BlendSpec:
    bottle: Product
    bottle_unit: object
    price: int
    name: str
    level: str = ProductUnitPrice.RETAIL
    recipe: BlendRecipe = None
    ingredients: list = field(default_factory=list)
    quantity: int = 1          # bottles (more than 1 only for a quick blend)
    quick: bool = False        # made from the display, no ingredients

    @property
    def total(self):
        return self.price * self.quantity

    def stock_needed(self):
        """product_id -> base units this blend takes out of stock."""
        needed = {self.bottle.pk: self.quantity}
        for ing in self.ingredients:
            needed[ing.product.pk] = needed.get(ing.product.pk, 0) + ing.quantity
        return needed


def bottle_price(bottle, base_unit=None, level=ProductUnitPrice.RETAIL):
    """
    (base unit, blend price, problem) for a blend bottle at a price level.
    The blend price is the bottle's own blend_price / blend_wholesale_price,
    never its unit price (that is the price of the bottle sold empty).
    problem says why it cannot be sold as a blend at that level.
    """
    unit = base_unit or bottle.get_base_unit()
    if bottle.blend_price is None:
        return unit, None, 'no blend price set'
    if unit is None:
        return None, bottle.blend_price, 'no unit set up (add a Piece unit price)'
    if level == ProductUnitPrice.WHOLESALE:
        if bottle.blend_wholesale_price is None:
            return unit, None, 'no wholesale blend price set'
        return unit, bottle.blend_wholesale_price, ''
    return unit, bottle.blend_price, ''


def parse_blends(raw):
    """The posted JSON as a list of dicts (errors for anything else)."""
    if not raw or not str(raw).strip():
        return [], []
    try:
        data = json.loads(raw)
    except (TypeError, ValueError):
        return [], ['The blends could not be read. Please add them again.']
    if not isinstance(data, list) or not all(isinstance(b, dict) for b in data):
        return [], ['The blends could not be read. Please add them again.']
    return data, []


def _as_int(value):
    """A whole number from JSON (int or digit string); None for 2.5, '', null..."""
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, str) and value.strip().lstrip('-').isdigit():
        return int(value.strip())
    return None


def build_blends(raw):
    """
    Turn the posted blends into BlendSpecs, checking every rule:
    blends switched on, a real blend bottle with a price, at least one
    ingredient, whole positive amounts, every ingredient sharing one base
    unit, and the amounts filling the bottle exactly.

    Returns (specs, errors); specs is only usable when errors is empty.
    """
    data, errors = parse_blends(raw)
    if errors or not data:
        return [], errors
    if not blends_enabled():
        return [], ['Blends are switched off for this business (Settings > Company Profile).']

    specs = []
    for number, blend in enumerate(data, start=1):
        label = f'Blend {number}'
        bottle = Product.objects.filter(pk=_as_int(blend.get('bottle')), is_active=True).first()
        if bottle is None or not bottle.blend_capacity:
            errors.append(f'{label}: choose a blend bottle.')
            continue
        level = blend.get('level') or ProductUnitPrice.RETAIL
        if level not in (ProductUnitPrice.RETAIL, ProductUnitPrice.WHOLESALE):
            errors.append(f'{label}: choose Retail or Wholesale.')
            continue
        unit, price, problem = bottle_price(bottle, level=level)
        if problem:
            errors.append(f'{label}: {bottle.name} cannot be sold as a blend: {problem} (Products > Edit).')
            continue

        if blend.get('quick') is True:
            quantity = _as_int(blend.get('quantity'))
            if quantity is None or quantity < 1:
                errors.append(f'{label}: enter how many {bottle.name} blends (a whole number, at least 1).')
                continue
            specs.append(BlendSpec(bottle=bottle, bottle_unit=unit, price=price, level=level,
                                   name=QUICK_BLEND_NAME, quantity=quantity, quick=True))
            continue

        recipe = None
        recipe_id = blend.get('recipe')
        if recipe_id not in (None, ''):
            recipe = BlendRecipe.objects.filter(pk=_as_int(recipe_id)).first()

        rows = blend.get('ingredients') or []
        if not isinstance(rows, list) or not rows:
            errors.append(f'{label}: add at least one product to the blend.')
            continue

        ingredients, seen, base_units, ok = [], set(), set(), True
        for row in rows:
            if not isinstance(row, dict):
                ok = False
                errors.append(f'{label}: the blend could not be read. Please add it again.')
                break
            product = Product.objects.filter(pk=_as_int(row.get('product')), is_active=True).first()
            quantity = _as_int(row.get('quantity'))
            if product is None:
                ok = False
                errors.append(f'{label}: one of the products was not found.')
                continue
            if product.blend_capacity:
                ok = False
                errors.append(f'{label}: {product.name} is a blend bottle, not something to blend.')
                continue
            if product.pk in seen:
                ok = False
                errors.append(f'{label}: {product.name} is in the blend twice. Put the whole amount on one row.')
                continue
            if quantity is None or quantity < 1:
                ok = False
                errors.append(f'{label}: enter a whole amount of at least 1 for {product.name}.')
                continue
            base_unit = product.get_base_unit()
            if base_unit is None:
                ok = False
                errors.append(f'{label}: {product.name} has no base unit set up.')
                continue
            seen.add(product.pk)
            base_units.add(base_unit.pk)
            ingredients.append(Ingredient(product, base_unit, quantity))
        if not ok:
            continue
        if len(base_units) > 1:
            errors.append(f'{label}: the products use different base units, so they cannot be measured into one bottle.')
            continue

        total = sum(ing.quantity for ing in ingredients)
        if total != bottle.blend_capacity:
            unit_name = ingredients[0].unit.name if ingredients else ''
            errors.append(
                f'{label}: the amounts add up to {total} {unit_name} but {bottle.name} holds '
                f'{bottle.blend_capacity}. A blend must fill the bottle exactly.')
            continue

        specs.append(BlendSpec(bottle=bottle, bottle_unit=unit, price=price, level=level,
                               name=recipe.name if recipe else CUSTOM_BLEND_NAME,
                               recipe=recipe, ingredients=ingredients))
    return specs, errors


def stock_needed(specs):
    """product_id -> base units all these blends take out of stock."""
    needed = {}
    for spec in specs:
        for product_id, qty in spec.stock_needed().items():
            needed[product_id] = needed.get(product_id, 0) + qty
    return needed


def blends_total(specs):
    return sum(spec.total for spec in specs)


def save_blend(sale, spec):
    """Create the bottle line and its ingredient lines (signals take the stock).
    A quick blend has no ingredient lines: it takes its contents from the
    sale store's display, at the display's cost now."""
    extra = {}
    if spec.quick:
        from app.services import display
        taken = spec.bottle.blend_capacity * spec.quantity
        extra = dict(display_quantity=taken, display_cost=display.cost_of(sale.store, taken))
    bottle_line = SalesItem.objects.create(
        order=sale, product=spec.bottle, unit=spec.bottle_unit, quantity=spec.quantity,
        sale_price=spec.price, price_level=spec.level, is_blend=True, blend_name=spec.name, **extra)
    for ing in spec.ingredients:
        SalesItem.objects.create(
            order=sale, product=ing.product, unit=ing.unit, quantity=ing.quantity,
            sale_price=0, blend_parent=bottle_line, blend_name=spec.name)
    return bottle_line


def sale_blends(sale):
    """The sale's blends: bottle lines with their ingredients prefetched."""
    return (SalesItem.objects.filter(order=sale, is_blend=True)
            .select_related('product', 'unit')
            .prefetch_related('blend_ingredients__product', 'blend_ingredients__unit')
            .order_by('id'))


def normal_lines(sale):
    """The sale's lines that are not part of a blend (the editable formset)."""
    return SalesItem.objects.filter(order=sale, is_blend=False, blend_parent__isnull=True)


def blend_setup():
    """What the Record Sale blend panel needs, as plain data for json_script."""
    bottles, ingredients = [], []
    for product in (Product.objects.filter(is_active=True)
                    .prefetch_related('unit_prices__unit').order_by('name')):
        base = next((up for up in product.unit_prices.all() if up.conversion_factor == 1), None)
        if product.blend_capacity:
            # A bottle with a problem is listed but not selectable, so staff see why
            _, price, problem = bottle_price(product, base.unit if base else None)
            bottles.append({'id': product.pk, 'name': product.name, 'capacity': product.blend_capacity,
                            'price': price, 'wholesale_price': product.blend_wholesale_price if not problem else None,
                            'problem': problem})
        elif base is not None:
            name = f'{product.name} ({product.brand})' if product.brand else product.name
            ingredients.append({'id': product.pk, 'name': name, 'unit': base.unit.name})
    recipes = [
        {'id': r.pk, 'name': r.name, 'bottle': r.bottle_id,
         'items': [{'product': i.product_id, 'quantity': i.quantity} for i in r.items.all()]}
        for r in BlendRecipe.objects.filter(is_active=True, bottle__is_active=True).prefetch_related('items')
    ]
    return {'bottles': bottles, 'ingredients': ingredients, 'recipes': recipes}
