"""
Product compatibility: what a product fits (see CompatibilityType).

Written in uploads as "Type: Value" pairs separated by semicolons, e.g.
    Vehicle: Bajaj Boxer 2015-2020; Vehicle: TVS Star; Pipe size: 1/2 inch
A value without "Type:" is allowed when the business has exactly one type.
"""
from django.db.models import Prefetch

# Model field lengths (CompatibilityType.name, CompatibilityValue.name)
TYPE_MAX, VALUE_MAX = 60, 120


def enabled():
    """The feature shows up once a business has set up at least one type."""
    from app.models.products import CompatibilityType
    return CompatibilityType.objects.exists()


def prefetch():
    """Prefetch for a Product queryset: product.fits = [CompatibilityValue, ...]."""
    from app.models.products import CompatibilityValue
    return Prefetch('compatible_with', to_attr='fits',
                    queryset=CompatibilityValue.objects.select_related('type').order_by('type__name', 'name'))


def fits_text(product):
    """'Bajaj Boxer, TVS Star, 1/2 inch' for search / display (uses the prefetch if present)."""
    values = getattr(product, 'fits', None)
    if values is None:
        values = product.compatible_with.select_related('type')
    return ', '.join(v.name for v in values)


def grouped(values):
    """[(type name, [value, ...]), ...] in type order."""
    groups = {}
    for v in values:
        groups.setdefault(v.type.name, []).append(v)
    return list(groups.items())


def parse(text, create=False):
    """
    "Vehicle: Bajaj Boxer; Pipe size: 1/2 inch" -> (values, created, errors).
    With create=True, unknown types and values are created (and listed in
    `created` as "Type: Value" strings); otherwise they're errors.
    """
    from app.models.products import CompatibilityType, CompatibilityValue

    values, created, errors = [], [], []
    for part in (text or '').split(';'):
        part = part.strip()
        if not part:
            continue
        if ':' in part:
            type_name, value_name = (p.strip() for p in part.split(':', 1))
        else:
            types = list(CompatibilityType.objects.all()[:2])
            if len(types) != 1:
                errors.append(f'"{part}": write it as "Type: {part}" (e.g. "Vehicle: {part}")')
                continue
            type_name, value_name = types[0].name, part
        if not type_name or not value_name:
            errors.append(f'"{part}" needs both a type and a value')
            continue
        if len(type_name) > TYPE_MAX:
            errors.append(f'type "{type_name[:20]}..." is too long (at most {TYPE_MAX} characters)')
            continue
        if len(value_name) > VALUE_MAX:
            errors.append(f'"{value_name[:20]}..." is too long (at most {VALUE_MAX} characters)')
            continue

        ctype = CompatibilityType.objects.filter(name__iexact=type_name).first()
        if ctype is None and create:
            ctype = CompatibilityType.objects.create(name=type_name)
        if ctype is None:
            errors.append(f'unknown type "{type_name}"')
            continue
        value = CompatibilityValue.objects.filter(type=ctype, name__iexact=value_name).first()
        if value is None and create:
            value = CompatibilityValue.objects.create(type=ctype, name=value_name)
            created.append(f'{ctype.name}: {value.name}')
        if value is None:
            errors.append(f'unknown {ctype.name} "{value_name}"')
            continue
        if value not in values:
            values.append(value)
    return values, created, errors
