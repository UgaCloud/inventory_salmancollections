"""
Bulk product upload from a CSV file.

Columns (header names ignore case, spaces and dashes):
  name                    required for new products
  sku                     optional; matches an existing product by SKU, or
                          adds a new one with it (an error if another product
                          already has that name). Without a SKU the name
                          matches; new products get a generated SKU
  brand, description, barcode
  category                must be an existing category name
  is_active               true/false, yes/no, 1/0 (blank = active)
  compatible_with | fits  "Vehicle: Bajaj Boxer; Pipe size: 1/2 inch"
                          (see app/services/compatibility.py); types and
                          values that don't exist yet are created

Existing products are updated: non-empty cells replace the stored value
and compatibility values are added (never removed). All or nothing: if any
row has a problem nothing is saved.
"""
from dataclasses import dataclass, field

from django.core.exceptions import ValidationError
from django.db import transaction

from app.services.csv_import import read_rows

COLUMNS = {
    'name': ['name', 'product', 'product_name'],
    'sku': ['sku', 'product_sku'],
    'brand': ['brand'],
    'description': ['description'],
    'barcode': ['barcode'],
    'category': ['category', 'category_name'],
    'is_active': ['is_active', 'active'],
    'compatible_with': ['compatible_with', 'compatibility', 'fits'],
}
TRUE = {'true', '1', 'yes', 'y', 'active'}
FALSE = {'false', '0', 'no', 'n', 'inactive'}


@dataclass
class ProductImportResult:
    created: int = 0
    updated: int = 0
    new_values: list = field(default_factory=list)   # "Type: Value" created for compatibility
    errors: list = field(default_factory=list)       # (line, message)

    @property
    def ok(self):
        return not self.errors


def import_products(data):
    from app.models.products import Category, Product
    from app.services import compatibility

    result = ProductImportResult()
    rows, found = read_rows(data, COLUMNS)
    if not found['name'] and not found['sku']:
        result.errors.append((1, 'Missing column: name (or sku to update existing products). '
                                 'Download the template for the expected columns.'))
        return result

    seen = {}
    with transaction.atomic():
        for line, row in rows:
            try:
                # Repeated in this file? Checked by name before looking the
                # product up, since an earlier line may just have created it.
                name_key = ('name', row['name'].lower()) if row['name'] else None
                if name_key in seen:
                    raise ValueError(f'{row["name"]} is also on line {seen[name_key]}')

                product = None
                if row['sku']:
                    product = Product.objects.filter(sku__iexact=row['sku']).first()
                    if product is None and row['name']:
                        # A SKU that matches nothing never falls back to the
                        # name: that would update a different product and
                        # silently drop the SKU in the file
                        other = Product.objects.filter(name__iexact=row['name']).first()
                        if other is not None:
                            raise ValueError(f'no product with SKU "{row["sku"]}", but "{other.name}" '
                                             f'already exists with SKU "{other.sku}"; use that SKU to '
                                             f'update it, or give the new product a different name')
                elif row['name']:
                    product = Product.objects.filter(name__iexact=row['name']).first()
                is_new = product is None
                if is_new:
                    if not row['name']:
                        raise ValueError(f'no product with SKU "{row["sku"]}"; give a name to add it')
                    product = Product(name=row['name'], sku=row['sku'] or '')

                pk_key = ('pk', product.pk) if product.pk else None
                if pk_key in seen:
                    raise ValueError(f'{product.name} is also on line {seen[pk_key]}')

                if not is_new and row['name']:
                    product.name = row['name']
                for attr in ('brand', 'description', 'barcode'):
                    if row[attr]:
                        setattr(product, attr, row[attr])
                if row['category']:
                    category = Category.objects.filter(name__iexact=row['category']).first()
                    if not category:
                        raise ValueError(f'no category named "{row["category"]}"')
                    product.category = category
                if row['is_active']:
                    flag = row['is_active'].lower()
                    if flag not in TRUE | FALSE:
                        raise ValueError(f'is_active must be true or false (got "{row["is_active"]}")')
                    product.is_active = flag in TRUE

                values, new_values, problems = compatibility.parse(row['compatible_with'], create=True)
                if problems:
                    raise ValueError('; '.join(problems))

                product.full_clean(exclude=['sku'] if is_new and not product.sku else None)
                product.save()
                # Remember both ways in: by name and by the saved product
                for key in (name_key, ('name', product.name.lower()), ('pk', product.pk)):
                    if key:
                        seen.setdefault(key, line)
                if values:
                    product.compatible_with.add(*values)
                result.new_values += [v for v in new_values if v not in result.new_values]
                if is_new:
                    result.created += 1
                else:
                    result.updated += 1
            except ValidationError as e:
                msgs = [f'{k}: {m}' if k != '__all__' else m
                        for k, ms in e.message_dict.items() for m in ms]
                result.errors.append((line, '; '.join(msgs)))
            except ValueError as e:
                result.errors.append((line, str(e)[:1].upper() + str(e)[1:]))
        if result.errors:
            transaction.set_rollback(True)
            result.created = result.updated = 0
            result.new_values = []
    return result
