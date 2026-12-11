"""Price List: every product's units and prices on one page, editable in place. See app/services/pricing.py."""
import json

from django.contrib.auth.decorators import login_required
from django.core.exceptions import ValidationError
from django.core.paginator import Paginator
from django.db.models import Exists, OuterRef, Q
from django.http import HttpResponse, JsonResponse
from django.shortcuts import render
from django.views.decorators.http import require_POST

from app.models.products import Category, Product, ProductUnitPrice, UnitOfMeasure
from app.services import pricing

SHOW = {
    'all': 'All products',
    'missing': 'No price yet',
    'no_wholesale': 'Missing a Wholesale price',
}


def _filtered(request):
    q = request.GET.get('q', '').strip()
    category = request.GET.get('category', '')
    show = request.GET.get('show') if request.GET.get('show') in SHOW else 'all'
    products = Product.objects.filter(is_active=True).select_related('category').order_by('name')
    if q:
        products = products.filter(Q(name__icontains=q) | Q(sku__icontains=q) | Q(brand__icontains=q)
                                   | Q(barcode__icontains=q))
    if category.isdigit():
        products = products.filter(category_id=int(category))
    priced = ProductUnitPrice.objects.filter(product=OuterRef('pk'))
    if show == 'missing':
        products = products.filter(~Exists(priced))
    elif show == 'no_wholesale':
        # A unit with a Retail price and no Wholesale price
        retail = priced.filter(price_level=ProductUnitPrice.RETAIL).exclude(
            Exists(ProductUnitPrice.objects.filter(product=OuterRef('product'), unit=OuterRef('unit'),
                                                   price_level=ProductUnitPrice.WHOLESALE)))
        products = products.filter(Exists(retail))
    return products, {'q': q, 'category': category, 'show': show}


@login_required
def price_list_view(request):
    products, filters = _filtered(request)
    page = Paginator(products, 50).get_page(request.GET.get('page'))
    no_price = Product.objects.filter(is_active=True).exclude(
        Exists(ProductUnitPrice.objects.filter(product=OuterRef('pk')))).count()
    query = '&'.join(f'{k}={v}' for k, v in filters.items() if v and v != 'all')
    return render(request, 'products/price_list.html', {
        'page': page, 'entries': pricing.price_list(page.object_list), 'filters': filters, 'show_options': SHOW,
        'categories': Category.objects.order_by('name'), 'units': UnitOfMeasure.objects.order_by('name'),
        'no_price_count': no_price, 'query': query,
    })


def _whole(value, label, required=False):
    """A whole number from the posted JSON (None when blank and allowed)."""
    if value in (None, ''):
        if required:
            raise ValidationError(f'Enter the {label}.')
        return None
    text = str(value).replace(',', '').strip()
    if not text.isdigit():
        raise ValidationError(f'The {label} must be a whole number.')
    return int(text)


@login_required
@require_POST
def price_save_view(request):
    """Save one unit's Retail and Wholesale price (JSON in, JSON out)."""
    try:
        data = json.loads(request.body or b'{}')
    except ValueError:
        return JsonResponse({'ok': False, 'error': 'The prices could not be read.'}, status=400)
    product = Product.objects.filter(pk=data.get('product') or 0).first()
    unit = UnitOfMeasure.objects.filter(pk=data.get('unit') or 0).first()
    if product is None or unit is None:
        return JsonResponse({'ok': False, 'error': 'Choose the product and the unit.'}, status=400)
    try:
        retail = _whole(data.get('retail'), 'Retail price', required=True)
        wholesale = _whole(data.get('wholesale'), 'Wholesale price')
        factor = _whole(data.get('conversion_factor'), 'conversion factor')
        is_new = not ProductUnitPrice.objects.filter(product=product, unit=unit).exists()
        if is_new and factor is None:
            # A product's first unit is its base unit
            has_base = ProductUnitPrice.objects.filter(product=product, conversion_factor=1).exists()
            if has_base:
                raise ValidationError(f'Enter how many base units one {unit.name} holds.')
            factor = 1
        row = pricing.set_unit_prices(product, unit, retail, wholesale, conversion_factor=factor)
    except ValidationError as e:
        return JsonResponse({'ok': False, 'error': ' '.join(e.messages)}, status=400)
    return JsonResponse({'ok': True, 'product': product.pk, 'unit': unit.pk, 'unit_name': unit.name,
                         'factor': int(row.conversion_factor), 'retail': retail, 'wholesale': wholesale,
                         'new_unit': is_new})


@login_required
def price_export_view(request):
    """The listed products' prices as CSV, ready to edit and import back."""
    products, _ = _filtered(request)
    response = HttpResponse(content_type='text/csv')
    response['Content-Disposition'] = 'attachment; filename="price_list.csv"'
    pricing.export_csv(products, response)
    return response
