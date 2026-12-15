from django.shortcuts import (
    render, redirect, 
    get_object_or_404, HttpResponseRedirect
)
from django.urls import reverse
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.views.decorators.http import require_POST
import csv
from django.http import HttpResponse, JsonResponse

from app.forms.product_forms import *
from app.forms.transaction_forms import StockAdjustmentForm
from app.selectors.product_selectors import *
from app.models.products import *

from django.db.models import Q, Sum
from django.utils.dateparse import parse_date
import csv
from django.utils import timezone
from app.models.products import Inventory
from app.services import compatibility
from app.models.transactions import StockTransferItem
from django.core.paginator import Paginator, EmptyPage, PageNotAnInteger
from django.views.decorators.csrf import csrf_exempt
import json
from django.db import transaction



def _filter_products(products, params):
    """The products page filters (search, category, brand, status, fits), for the page and its export."""
    category_id = params.get('category')
    brand_filter = params.get('brand')
    search_query = params.get('search', '').strip()
    status_filter = params.get('status')
    fits = params.get('fits')

    if category_id:
        products = products.filter(category_id=category_id)
    if brand_filter:
        products = products.filter(brand__iexact=brand_filter)
    if search_query:
        products = products.filter(
            Q(name__icontains=search_query) |
            Q(sku__icontains=search_query) |
            Q(brand__icontains=search_query) |
            Q(description__icontains=search_query) |
            Q(compatible_with__name__icontains=search_query)
        ).distinct()
    if status_filter == 'active':
        products = products.filter(is_active=True)
    elif status_filter == 'inactive':
        products = products.filter(is_active=False)
    if fits and fits.isdigit():
        products = products.filter(compatible_with__pk=fits).distinct()
    return products


def _products_with_stock():
    """Products with their stock totals (as subqueries) and unit prices prefetched."""
    from django.db.models import OuterRef, Subquery, IntegerField, Prefetch
    from django.db.models.functions import Coalesce

    physical = (Inventory.objects.filter(product=OuterRef('pk'))
                .values('product').annotate(total=Sum('quantity_in_stock')).values('total'))
    committed = (StockTransferItem.objects
                 .filter(product=OuterRef('pk'), stock_transfer__status__in=['pending', 'in_transit'])
                 .values('product').annotate(total=Sum('base_quantity')).values('total'))
    return (Product.objects.select_related('category')
            .annotate(stock_physical=Coalesce(Subquery(physical, output_field=IntegerField()), 0),
                      stock_committed=Coalesce(Subquery(committed, output_field=IntegerField()), 0))
            .prefetch_related(Prefetch('unit_prices', to_attr='ordered_unit_prices',
                                       queryset=ProductUnitPrice.objects.select_related('unit').order_by('id')),
                              compatibility.prefetch())
            .order_by('id'))


def can_export_products(user):
    """Admins only: superusers, the Admin role or the Admin group."""
    from app.context_processors import is_admin
    from app.services.daily_cash import is_admin_user
    return is_admin_user(user) or is_admin(user)


def products_page_context(request, form, pricing_form=None):
    """
    Context for products/products.html. The table is built client-side from
    products_json, so everything is computed in a few queries: stock totals
    as subqueries and unit prices prefetched (this used to cost ~5 queries
    per product, plus one rendered edit form per product).
    """
    # Apply filters from query parameters
    category_id = request.GET.get('category')
    brand_filter = request.GET.get('brand')
    search_query = request.GET.get('search', '').strip()
    status_filter = request.GET.get('status')
    products = _filter_products(_products_with_stock(), request.GET)

    brands = Product.objects.exclude(
        brand__isnull=True
    ).exclude(
        brand=''
    ).values_list('brand', flat=True).distinct().order_by('brand')

    products_json = []
    for product in products:
        # Same as Product.default_unit / default_price: the first unit price by id
        first_price = product.ordered_unit_prices[0] if product.ordered_unit_prices else None
        products_json.append({
            'id': product.id,
            'name': product.name,
            'sku': product.sku or '',
            'brand': product.brand or '',
            'description': product.description or '',
            'barcode': product.barcode or '',
            'is_active': product.is_active,
            'blend_capacity': product.blend_capacity,
            'blend_price': product.blend_price,
            'blend_wholesale_price': product.blend_wholesale_price,
            'vat_exempt': product.vat_exempt,
            'default_price': float(first_price.price) if first_price and first_price.price else 0,
            'default_unit': str(first_price.unit) if first_price else 'Piece',
            'category_name': product.category.name if product.category else None,
            'category_id': product.category_id,
            'total_available_stock': max(0, product.stock_physical - product.stock_committed),
            'unit_count': 0,  # badge not shown (unchanged)
            'total_physical_stock': product.stock_physical,
            'total_committed_stock': product.stock_committed,
            'fits': [v.pk for v in product.fits],
            'fits_text': compatibility.fits_text(product),
            'fits_list': [[v.type.name, v.name] for v in product.fits],   # Fits column
        })

    pricing_form = pricing_form or ProductPricingForm(prefix='price')
    return {
        'form': form,
        # The new product's prices, entered with it (app/services/pricing.py)
        'pricing_form': pricing_form,
        # Reopen the Add Product modal when the last attempt had errors
        'reopen_add': bool(form.errors or pricing_form.errors),
        # One shared edit modal, filled in by JavaScript from products_json.
        # auto_id keeps its field ids apart from the add form's.
        'edit_form': ProductForm(auto_id='edit_%s'),
        'products_json': json.dumps(products_json),
        'categories': Category.objects.all(),
        'brands': brands,
        'selected_category': category_id,
        'selected_brand': brand_filter,
        'search_query': search_query,
        'selected_status': status_filter,
        'can_export': can_export_products(request.user),
        'compatibility_groups': compatibility.grouped(
            CompatibilityValue.objects.select_related('type').order_by('type__name', 'name')),
    }


@login_required
def manage_product_view(request):
    return render(request, 'products/products.html', products_page_context(request, ProductForm()))

@login_required
def add_product_view(request):
    """Add a product with its prices, so it can be sold and bought straight away."""
    pricing_form = None
    if request.method == 'POST':
        form = ProductForm(request.POST)
        pricing_form = ProductPricingForm(request.POST, prefix='price')
        form_ok, prices_ok = form.is_valid(), pricing_form.is_valid()
        if form_ok and prices_ok:
            from django.core.exceptions import ValidationError
            try:
                with transaction.atomic():
                    product = form.save()
                    pricing_form.save(product)
            except ValidationError as e:
                pricing_form.add_error(None, ' '.join(e.messages))
            else:
                messages.success(request, f'Product "{product.name}" added with its prices.')
                return redirect('products_page')
        messages.error(request, 'Please correct the errors below.')
    else:
        form = ProductForm()

    # If there are errors, return to the products page with the form
    return render(request, 'products/products.html', products_page_context(request, form, pricing_form))

@login_required
def edit_product_view(request, product_id):
    product = get_product_by_id(product_id)

    if request.method == "POST":
        edit_form = ProductForm(request.POST, instance=product)
        
        if edit_form.is_valid():
            edit_form.save()
            messages.success(request, f'Product "{product.name}" has been updated successfully.')
            return redirect('product_details_page', _product_id=product.id)
        else:
            messages.error(request, 'Please correct the errors below.')
            # Render form with errors
            context = {
                'edit_form': edit_form,
                'product': product,
            }
            return render(request, 'products/edit_product.html', context)
    
    # GET request - show edit form
    edit_form = ProductForm(instance=product)
    
    context = {
        'edit_form': edit_form,
        'product': product,
    }
    return render(request, 'products/edit_product.html', context)


@login_required
def delete_product_view(request, product_id):
    """Delete a product - only accessible to superusers and admins"""
    if not (request.user.is_superuser or request.user.groups.filter(name='Admin').exists()):
        messages.error(request, 'You do not have permission to delete products.')
        return redirect('products_page')
    
    product = get_object_or_404(Product, id=product_id)
    
    if request.method == 'POST':
        product_name = product.name
        product.delete()
        messages.success(request, f'Product "{product_name}" has been deleted successfully.')
        return redirect('products_page')
    
    # If GET request, show confirmation (handled by modal in template)
    return redirect('products_page')


@login_required
def add_category_view(request):
    if request.method == "POST":
        form = CategoryForm(request.POST)

        if form.is_valid():
            form.save()
            messages.success(request, 'Category added successfully.')
            return redirect(add_category_view)
        else:
            messages.error(request, 'There was an error adding the category.')
    else:
        form = CategoryForm()
        categories = get_all_categories()

    context = {
        'form':form,
        'categories': categories
    }

    return render(request, 'products/add_category.html', context)

@login_required
def edit_category_view(request, category_id):
    category = get_object_or_404(Category, id=category_id)
    if request.method == 'POST':
        form = CategoryForm(request.POST, instance=category)
        if form.is_valid():
            form.save()
            messages.success(request, "Store updated successfully.")
            return redirect(add_category_view)
        else:
            messages.error(request, "Please correct the errors below.")
    else:
        form = CategoryForm(instance=category)
    return redirect(add_category_view)


@login_required
def delete_category_view(request, category_id):
    category = get_category_by_id(category_id)
    category.delete()
    messages.success(request, 'Category deleted successfully.')
    return redirect(manage_product_view)

@login_required
def unit_of_measure_view(request):

    if request.method == 'POST':
        form = UnitOfMeasureForm(request.POST)

        if form.is_valid():
            form.save()
            messages.success(request, 'Unit of measure added successfully.')
        else:
            messages.error(request, 'There was an error adding the unit of measure.')
    else:
        form = UnitOfMeasureForm()

    units_of_measurement = get_all_units_of_measurement()
    
    context = {
        'form':form,
        'units_of_measurement':units_of_measurement
    }
    
    return render(request, 'products/unit_of_measure.html', context)

@login_required
def edit_unit_of_measure_view(request, unit_id):
    unit = get_object_or_404(UnitOfMeasure, id=unit_id)
    if request.method == 'POST':
        form = UnitOfMeasureForm(request.POST, instance=unit)
        if form.is_valid():
            form.save()
            messages.success(request, "Unit of Measure updated successfully.")
            return redirect(unit_of_measure_view)
        else:
            messages.error(request, "Please correct the errors below.")
    else:
        form = CategoryForm(instance=unit)
    return redirect(unit_of_measure_view)


@login_required
def get_product_units_json(request, product_id):
    """API endpoint to get product units for modal display"""
    try:
        product = get_product_by_id(product_id=product_id)
        units = product.unit_prices.all().order_by('conversion_factor')
        
        units_data = []
        for unit in units:
            # Determine if this is the base unit (conversion_factor == 1)
            is_base_unit = unit.conversion_factor == 1
            
            units_data.append({
                'id': unit.id,
                'unit_name': unit.unit.name if unit.unit else 'N/A',
                'abbreviation': unit.unit.abbreviation if unit.unit else 'N/A',
                'conversion_factor': float(unit.conversion_factor),  # Convert to float for JSON
                'price': float(unit.price),  # Convert to float
                'is_base_unit': is_base_unit,  # Calculated based on conversion_factor
                'unit': {
                    'name': unit.unit.name if unit.unit else '',
                    'abbreviation': unit.unit.abbreviation if unit.unit else ''
                }
            })
        
        return JsonResponse({
            'success': True,
            'product': {
                'id': product.id,
                'name': product.name,
                'sku': product.sku
            },
            'units': units_data,
            'total_units': len(units_data)
        })
        
    except Exception as e:
        import traceback
        traceback.print_exc()  # This will print the full traceback to console
        return JsonResponse({
            'success': False,
            'error': str(e)
        })

@login_required
def product_details_view(request, _product_id):
    from app.models.products import StoreLocation
    from app.services.stock_movements import describe_movements, stock_chart_data

    item = get_product_by_id(product_id=_product_id)
    product_form = ProductForm(instance=item)
    product_unit_price_form = ProductUnitPriceForm(initial={'product': item})
    product_unit_prices = list(item.unit_prices.select_related('unit').all())
    inventories = list(item.inventories.select_related('store', 'store__branch').all())

    # "Add to a Store": the product is this one, and only stores that don't
    # hold it yet are offered
    from django.forms import HiddenInput
    inventory_form = InventoryForm(initial={'product': item})
    inventory_form.fields['product'].widget = HiddenInput()
    inventory_form.fields['store'].queryset = StoreLocation.objects.filter(is_active=True).exclude(
        id__in=[inv.store_id for inv in inventories])
    base_unit = next((up.unit for up in product_unit_prices if up.conversion_factor == 1), None)

    # Price per base unit, so Retail / Wholesale and big / small units compare
    for up in product_unit_prices:
        up.is_base = up.conversion_factor == 1
        up.base_unit_price = (up.price / up.conversion_factor) if up.conversion_factor else None

    # Transaction History filters: store and date range
    stores = StoreLocation.objects.filter(is_active=True)
    selected_store = None
    if request.GET.get('store'):
        selected_store = StoreLocation.objects.filter(id=request.GET['store']).first()
    date_from = parse_date(request.GET.get('date_from') or '') if request.GET.get('date_from') else None
    date_to = parse_date(request.GET.get('date_to') or '') if request.GET.get('date_to') else None

    stock_movements = item.stock_movements.select_related('store').order_by('-timestamp', '-id')
    if selected_store:
        stock_movements = stock_movements.filter(store=selected_store)
    if date_from:
        stock_movements = stock_movements.filter(timestamp__date__gte=date_from)
    if date_to:
        stock_movements = stock_movements.filter(timestamp__date__lte=date_to)
    stock_movements = describe_movements(stock_movements)

    # Committed stock (in pending / in-transit transfers) per store, one query
    committed_by_store = dict(
        StockTransferItem.objects.filter(
            product=item, stock_transfer__status__in=['pending', 'in_transit']
        ).values_list('stock_transfer__from_store').annotate(committed=Sum('base_quantity'))
    )
    # Stock broken down into the product's units (app/services/stock_levels.py)
    from app.services.stock_levels import level as stock_level, product_units
    units_biggest_first = product_units(item)
    inventory_data = []
    for inventory in inventories:
        committed_stock = committed_by_store.get(inventory.store_id, 0) or 0
        available_stock = max(0, inventory.quantity_in_stock - committed_stock)
        inventory_data.append({
            'inventory': inventory,
            'committed_stock': committed_stock,
            'available_stock': available_stock,
            'level': stock_level(inventory.quantity_in_stock, units_biggest_first),
            'status': 'out_of_stock' if available_stock == 0 else
                     'low_stock' if available_stock <= (inventory.reorder_level or 0) else
                     'in_stock'
        })

    context = {
        'fits_groups': compatibility.grouped(item.compatible_with.select_related('type').order_by('type__name', 'name')),
        'compatibility_enabled': compatibility.enabled(),
        'product_form': product_form,
        'product_unit_price_form': product_unit_price_form,
        'inventory_form': inventory_form,
        'product': item,
        'base_unit': base_unit,
        'unit_prices': product_unit_prices,
        'inventories': inventory_data,
        'stock_movements': stock_movements,
        'units': get_all_units_of_measurement(),
        'total_physical_stock': sum(inv.quantity_in_stock for inv in inventories),
        'stock_level': stock_level(sum(inv.quantity_in_stock for inv in inventories), units_biggest_first),
        'total_committed_stock': sum(data['committed_stock'] for data in inventory_data),
        'total_available_stock': sum(data['available_stock'] for data in inventory_data),
        'stores_with_stock': sum(1 for inv in inventories if inv.quantity_in_stock > 0),
        'low_stock_stores': sum(1 for data in inventory_data if data['status'] != 'in_stock'),
        'stores': stores,
        'selected_store': selected_store,
        'date_from': request.GET.get('date_from', ''),
        'date_to': request.GET.get('date_to', ''),
        'stock_chart': stock_chart_data(item, selected_store, date_from, date_to),
    }
    return render(request, 'products/product_details.html', context)


def _product_tab_redirect(product_id, tab):
    """Back to the product details page, on the tab the change was made from."""
    return redirect(reverse('product_details_page', args=[product_id]) + f'#{tab}')

@login_required
def add_product_unit_price_view(request):
    if request.method == 'POST':
        form = ProductUnitPriceForm(request.POST)
        if form.is_valid():
            form.save()
            messages.success(request, 'Product unit price added successfully.')
            return _product_tab_redirect(request.POST.get('product'), 'prices')
        else:
            messages.error(request, form.errors)
            return _product_tab_redirect(request.POST.get('product'), 'prices')
    else:
        pass

def update_product_unit_price_view(request, pup_id):
    pup = get_object_or_404(ProductUnitPrice, id=pup_id)
    
    if request.method == 'POST':
        # Create a mutable copy of POST data
        post_data = request.POST.copy()
        
        # Make sure the product field is set to pup.product.id
        # This ensures it's always in the POST data even if hidden field wasn't submitted
        post_data['product'] = str(pup.product.id)
        
        form = ProductUnitPriceForm(post_data, instance=pup)
        
        if form.is_valid():
            form.save()
            messages.success(request, 'Product unit price updated successfully.')
            return _product_tab_redirect(pup.product.id, 'prices')
        else:
            # Format errors for display
            error_messages = []
            for field, errors in form.errors.items():
                for error in errors:
                    error_messages.append(f"{field}: {error}")
            messages.error(request, ' | '.join(error_messages))
            return _product_tab_redirect(pup.product.id, 'prices')
    else:
        # Handle GET requests - redirect to product details page
        # Or render an edit form if you have one
        return redirect(product_details_view, pup.product.id)

@login_required
@require_POST
def delete_product_unit_price_view(request, pup_id):
    pup = get_object_or_404(ProductUnitPrice, id=pup_id)
    product_id = pup.product_id
    other_base_rows = ProductUnitPrice.objects.filter(
        product_id=product_id, conversion_factor=1
    ).exclude(pk=pup.pk).exists()
    if pup.conversion_factor == 1 and not other_base_rows and pup.product.unit_prices.count() > 1:
        messages.error(
            request,
            f'"{pup.unit.name}" is the base unit (conversion factor 1) that the other units are counted in. '
            'Delete the other units first, or give another unit a conversion factor of 1.'
        )
    else:
        pup.delete()
        messages.success(request, f'Unit "{pup.unit.name}" removed.')
    return _product_tab_redirect(product_id, 'prices')


@login_required
def add_inventory_view(request):
    product_id = request.POST.get('product')
    if request.method == 'POST':
        form = InventoryForm(request.POST)
        if form.is_valid():
            from app.services.batches import add_stock_batch
            inventory = form.save()
            # Opening stock needs a batch so batch totals match stock
            add_stock_batch(inventory.product, inventory.store, inventory.quantity_in_stock)
            messages.success(request, f'Inventory added for {inventory.store.name}.')
        else:
            errors = [f"{field}: {err}" if field != '__all__' else err
                      for field, errs in form.errors.items() for err in errs]
            messages.error(request, ' | '.join(errors))
    if not product_id:
        return redirect('products_page')
    return _product_tab_redirect(product_id, 'inventory')

@login_required
def store_view(request):
    
    if request.method == "POST":
        form = StoreLocationForm(request.POST)

        if form.is_valid():
            form.save()
            messages.success(request, 'Store location added successfully.')
        else:
            messages.error(request, 'There was an error adding the store location.')
    form = StoreLocationForm()
    stores = StoreLocation.objects.all()

    context = {
        'store_form':form,
        'stores': stores
        
    }
    return render(request, 'products/store.html', context)

@login_required
def edit_store_view(request, store_id):
    store = get_object_or_404(StoreLocation, id=store_id)
    if request.method == 'POST':
        old_float = store.opening_float
        form = StoreLocationForm(request.POST, instance=store)
        if form.is_valid():
            store = form.save()
            if store.opening_float != old_float:
                # The first closed day opens with the float: carry the change through
                from datetime import date
                from app.services.daily_cash import roll_forward
                roll_forward(store, date.min)
            messages.success(request, "Store updated successfully.")
            return redirect(store_view)
        else:
            messages.error(request, "Please correct the errors below.")
    else:
        form = StoreLocationForm(instance=store)
    return redirect(store_view)


@login_required
def bulk_add_categories_view(request):
    """
    Allows bulk creation of categories via CSV upload (columns: name, description).
    """
    if request.method == 'POST' and request.FILES.get('csv_file'):
        csv_file = request.FILES['csv_file']
        decoded_file = csv_file.read().decode('utf-8').splitlines()
        reader = csv.DictReader(decoded_file)
        created, errors = 0, []
        for row in reader:
            name = row.get('name')
            description = row.get('description', '')
            if name:
                Category.objects.get_or_create(name=name, defaults={'description': description})
                created += 1
            else:
                errors.append(row)
        if errors:
            messages.warning(request, f"Some rows were skipped due to missing name: {errors}")
        messages.success(request, f"{created} categories added successfully.")
        return redirect(add_category_view)
    return render(request, 'products/bulk_add_categories.html')

@login_required
def download_category_template_view(request):
    """
    Provides a CSV template for bulk category upload.
    """
    response = HttpResponse(content_type='text/csv')
    response['Content-Disposition'] = 'attachment; filename="category_template.csv"'
    writer = csv.writer(response)
    writer.writerow(['name', 'description'])
    writer.writerow(['Example Category', 'Optional description'])
    return response

@login_required
@require_POST
def bulk_add_products_view(request):
    """Bulk add / update products from a CSV (see app/services/product_import.py)."""
    from app.services.product_import import import_products

    upload = request.FILES.get('csv_file')
    if not upload:
        messages.error(request, 'Choose a CSV file to upload.')
        return redirect(manage_product_view)
    result = import_products(upload.read())
    if result.ok:
        msg = f'Products imported: {result.created} added, {result.updated} updated.'
        if result.new_values:
            shown = ', '.join(result.new_values[:10]) + (' ...' if len(result.new_values) > 10 else '')
            msg += f' New compatibility values: {shown}.'
        messages.success(request, msg)
    else:
        shown = '; '.join(f'line {line}: {msg}' for line, msg in result.errors[:8])
        more = f' (and {len(result.errors) - 8} more)' if len(result.errors) > 8 else ''
        messages.error(request, f'Nothing was imported. Fix these rows and upload again: {shown}{more}.')
    return redirect(manage_product_view)


@login_required
def download_product_template_view(request):
    """CSV template for the product bulk upload."""
    response = HttpResponse(content_type='text/csv')
    response['Content-Disposition'] = 'attachment; filename="product_template.csv"'
    writer = csv.writer(response)
    writer.writerow(['name', 'sku', 'brand', 'description', 'barcode', 'category', 'is_active', 'compatible_with'])
    writer.writerow(['Brake Shoe AX100', '', 'Bosch', 'Rear brake shoe', '', 'CategoryName', 'True',
                     'Vehicle: Suzuki AX100; Vehicle: Bajaj Boxer'])
    writer.writerow(['PVC Elbow 1/2"', '', '', '', '', 'CategoryName', 'True', 'Pipe size: 1/2 inch'])
    return response

def product_autocomplete(request):
    q = request.GET.get('q', '')
    products = Product.objects.filter(name__icontains=q)[:20]
    results = [
        {'id': p.pk, 'text': p.name} for p in products
    ]
    return JsonResponse({'results': results})

@login_required
@require_POST
def bulk_add_product_unit_prices_view(request):
    """Bulk upload of unit prices from a CSV (see app/services/unit_price_import.py)."""
    from app.services.unit_price_import import import_unit_prices

    product = Product.objects.filter(pk=request.POST.get('product') or None).first()
    if request.POST.get('next') == 'price_list':
        back = redirect('price_list')
    else:
        back = _product_tab_redirect(product.pk, 'prices') if product else redirect(manage_product_view)
    upload = request.FILES.get('csv_file')
    if not upload:
        messages.error(request, 'Choose a CSV file to upload.')
        return back

    result = import_unit_prices(upload.read(), default_product=product)
    if result.ok:
        messages.success(request, f'Unit prices imported: {result.created} added, {result.updated} updated.')
    else:
        shown = '; '.join(f'line {line}: {msg}' for line, msg in result.errors[:8])
        more = f' (and {len(result.errors) - 8} more)' if len(result.errors) > 8 else ''
        messages.error(request, f'Nothing was imported. Fix these rows and upload again: {shown}{more}.')
    return back


@login_required
def download_product_unit_price_template_view(request):
    """Provide a CSV template for product unit prices bulk upload."""
    response = HttpResponse(content_type='text/csv')
    response['Content-Disposition'] = 'attachment; filename="product_unit_price_template.csv"'
    writer = csv.writer(response)
    writer.writerow(['product_sku', 'unit', 'conversion_factor', 'price', 'price_level'])
    writer.writerow(['PRD-0001', 'Piece', '1', '3500', 'Retail'])
    writer.writerow(['PRD-0001', 'Piece', '1', '3200', 'Wholesale'])
    writer.writerow(['PRD-0001', 'Carton', '24', '80000', 'Retail'])
    writer.writerow(['PRD-0001', 'Carton', '24', '76000', 'Wholesale'])
    return response

@login_required
def product_unit_prices_api(request, product_id):
    """Return JSON list of unit prices for a product.
    Response format: { results: [{unit_id, unit_name, price, conversion_factor}, ...] }
    """
    from django.shortcuts import get_object_or_404
    prod = get_object_or_404(Product, pk=product_id)
    unit_prices = prod.unit_prices.select_related('unit').all()
    results = []
    for up in unit_prices:
        results.append({
            'unit_id': up.unit.id,
            'unit_name': str(up.unit),
            'price': float(up.price),
            'conversion_factor': float(up.conversion_factor),
        })
    return JsonResponse({'results': results})







@login_required
def store_inventory_export_view(request, store_id):
    """
    Export store inventory to CSV format with InventoryBatch-based valuation.
    """
    
    store = get_object_or_404(StoreLocation, id=store_id)
    
    # Get all inventory (including zero stock for export)
    inventory_queryset = get_product_quantities_by_store(
        store_id=store_id, 
        include_zero_stock=True
    )
    
    # Create CSV response
    response = HttpResponse(content_type='text/csv')
    filename = f"store_{store.name}_inventory_{timezone.now().strftime('%Y%m%d_%H%M%S')}.csv"
    response['Content-Disposition'] = f'attachment; filename="{filename}"'
    
    writer = csv.writer(response)
    
    # Write header
    writer.writerow([
        'Product Name',
        'SKU',
        'Brand',
        'Category',
        'Current Stock',
        'Reorder Level',
        'Average Unit Cost',
        'Total Value',
        'Batch Count',
        'Status'
    ])
    
    # Write data with InventoryBatch-based calculations
    for item in inventory_queryset:
        # Get detailed inventory value from batches
        product_value_data = get_product_inventory_value_by_store(
            store_id=store_id, 
            product_id=item.product.id
        )
        
        average_cost = product_value_data['average_cost']
        total_value = product_value_data['total_value']
        batch_count = product_value_data['batch_count']
        
        if item.quantity_in_stock == 0:
            status = 'Out of Stock'
        elif item.quantity_in_stock <= (item.reorder_level or 0):
            status = 'Low Stock'
        else:
            status = 'In Stock'
        
        writer.writerow([
            item.product.name,
            item.product.sku,
            item.product.brand or '',
            item.product.category.name if item.product.category else '',
            item.quantity_in_stock,
            item.reorder_level or '',
            f"{average_cost:.2f}",
            f"{total_value:.2f}",
            batch_count,
            status
        ])
    
    return response


@login_required
def store_inventory_view(request, store_id):
    """
    Display inventory/product quantities for a specific store.
    """
    
    store = get_object_or_404(StoreLocation, id=store_id)
    
    # Get query parameters
    search_query = request.GET.get('search', '').strip()
    show_zero_stock = request.GET.get('show_zero_stock', 'false').lower() == 'true'
    category_filter = request.GET.get('category', '')
    sort_by = request.GET.get('sort', 'product__name')
    
    # Get base inventory queryset
    inventory_queryset = Inventory.objects.filter(store_id=store_id).select_related('product', 'product__category')
    
    # Apply zero stock filter
    if not show_zero_stock:
        inventory_queryset = inventory_queryset.filter(quantity_in_stock__gt=0)
    
    # Apply search filter
    if search_query:
        inventory_queryset = inventory_queryset.filter(
            Q(product__name__icontains=search_query) |
            Q(product__sku__icontains=search_query) |
            Q(product__brand__icontains=search_query)
        )
    
    # Apply category filter
    if category_filter:
        inventory_queryset = inventory_queryset.filter(
            product__category_id=category_filter
        )
    
    # Apply sorting
    valid_sort_fields = [
        'product__name', '-product__name',
        'quantity_in_stock', '-quantity_in_stock',
        'reorder_level', '-reorder_level',
        'product__category__name', '-product__category__name'
    ]
    if sort_by in valid_sort_fields:
        inventory_queryset = inventory_queryset.order_by(sort_by)
    else:
        inventory_queryset = inventory_queryset.order_by('product__name')
    
    # Get categories for filter dropdown
    categories = Category.objects.filter(
        products__inventories__store_id=store_id
    ).distinct().order_by('name')
    
    # Pagination
    paginator = Paginator(inventory_queryset, 25)
    page_number = request.GET.get('page')
    inventory_page = paginator.get_page(page_number)
    
    # USE THE UPDATED OPTIMIZED FUNCTION
    inventory_summary = get_store_inventory_summary_optimized(store_id)
    
    context = {
        'store': store,
        'inventory_page': inventory_page,
        'inventory_summary': inventory_summary,
        'categories': categories,
        'search_query': search_query,
        'show_zero_stock': show_zero_stock,
        'category_filter': category_filter,
        'sort_by': sort_by,
        'total_items': paginator.count,
    }
    
    return render(request, 'products/store_inventory.html', context)


@login_required
def all_stores_inventory_view(request):
    """
    Overview of inventory across all stores with InventoryBatch-based calculations.
    Useful for managers to see stock levels across locations.
    """
   
    stores = StoreLocation.objects.all().order_by('name')
    stores_data = []
    
    for store in stores:
        summary = get_store_inventory_summary_optimized(store.id)
        summary['store'] = store
        stores_data.append(summary)
    
    # Calculate totals across all stores
    total_products = sum(data['total_products'] for data in stores_data)
    total_low_stock = sum(data['low_stock_count'] for data in stores_data)
    total_out_of_stock = sum(data['out_of_stock_count'] for data in stores_data)
    total_value = sum(data['total_inventory_value'] for data in stores_data)
    
    from app.services import blends as blend_service, display
    context = {
        'stores_data': stores_data,
        # Poured into blend displays: out of stock, but still worth something
        'display_value': display.total_value() if blend_service.blends_enabled() else 0,
        'totals': {
            'total_products': total_products,
            'total_low_stock': total_low_stock,
            'total_out_of_stock': total_out_of_stock,
            'total_value': total_value,
        }
    }
    
    return render(request, 'products/all_stores_inventory.html', context)





@login_required
def product_inventory_detail_view(request, store_id, product_id):
    """
    Detailed view of a specific product's inventory in a store.
    Shows batch-level details and valuation breakdown.
    """
    
    store = get_object_or_404(StoreLocation, id=store_id)
    product = get_object_or_404(Product, id=product_id)
    
    # Get detailed inventory information
    inventory_data = get_product_inventory_value_by_store(store_id, product_id)
    
    context = {
        'store': store,
        'product': product,
        'inventory_data': inventory_data,
    }
    
    return render(request, 'products/product_inventory_detail.html', context)


@login_required
def store_inventory_aging_report_view(request, store_id):
    """
    Show aging inventory report for a specific store.
    Helps identify slow-moving stock that may need attention.
    """
    
    store = get_object_or_404(StoreLocation, id=store_id)
    
    # Get aging threshold from query parameter (default 90 days)
    aging_days = int(request.GET.get('days', 90))
    
    # Get aging inventory
    aging_batches = get_inventory_aging_report(store_id, aging_days)
    
    # Pagination
    paginator = Paginator(aging_batches, 25)
    page_number = request.GET.get('page')
    aging_page = paginator.get_page(page_number)
    
    # Calculate totals
    total_aging_value = sum([
        batch.quantity_remaining * batch.unit_cost 
        for batch in aging_batches
    ])
    
    context = {
        'store': store,
        'aging_page': aging_page,
        'aging_days': aging_days,
        'total_aging_value': total_aging_value,
        'total_aging_items': paginator.count,
    }
    
    return render(request, 'products/store_inventory_aging.html', context)


@login_required 
def store_inventory_batch_api(request, store_id, product_id):
    """
    API endpoint to get batch details for a specific product in a store.
    Returns JSON data with batch information for inventory management.
    """
    
    store = get_object_or_404(StoreLocation, id=store_id)
    product = get_object_or_404(Product, id=product_id)
    
    inventory_data = get_product_inventory_value_by_store(store_id, product_id)
    
    return JsonResponse({
        'store_id': store_id,
        'store_name': store.name,
        'product_id': product_id,
        'product_name': product.name,
        'total_quantity': inventory_data['quantity_in_stock'],
        'total_value': inventory_data['total_value'],
        'average_cost': inventory_data['average_cost'],
        'batch_count': inventory_data['batch_count'],
        'batches': inventory_data['batches']
    })


@login_required
def store_low_stock_api(request, store_id):
    """
    Enhanced API endpoint to get low stock products for a specific store.
    Now includes batch-based valuation data.
    """
    
    store = get_object_or_404(StoreLocation, id=store_id)
    limit = int(request.GET.get('limit', 10))
    include_values = request.GET.get('include_values', 'false').lower() == 'true'
    
    # Get low stock products for this store
    low_stock_items = get_low_stock_products(limit=limit).filter(store_id=store_id)
    
    results = []
    for item in low_stock_items:
        result_data = {
            'product_id': item.product.id,
            'product_name': item.product.name,
            'sku': item.product.sku,
            'current_stock': item.quantity_in_stock,
            'reorder_level': item.reorder_level or 0,
            'category': item.product.category.name if item.product.category else '',
            'status': 'out_of_stock' if item.quantity_in_stock == 0 else 'low_stock'
        }
        
        # Include valuation data if requested
        if include_values:
            value_data = get_product_inventory_value_by_store(store_id, item.product.id)
            result_data.update({
                'total_value': value_data['total_value'],
                'average_cost': value_data['average_cost'],
                'batch_count': value_data['batch_count']
            })
        
        results.append(result_data)
    
    return JsonResponse({
        'store_id': store_id,
        'store_name': store.name,
        'low_stock_count': len(results),
        'results': results
    })


@login_required
def products_api(request):
    """
    API endpoint to get products with their basic information.
    Now includes real-time available stock calculations.
    """
    # Get query parameters
    search_query = request.GET.get('q', '').strip()
    category_id = request.GET.get('category')
    active_only = request.GET.get('active_only', 'true').lower() == 'true'
    limit = int(request.GET.get('limit', 10000))
    store_id = request.GET.get('store_id')
    
    # Base queryset
    products = Product.objects.select_related('category')
    
    # Apply filters
    if active_only:
        products = products.filter(is_active=True)
    
    if category_id:
        products = products.filter(category_id=category_id)
    
    # Apply search filter
    if search_query:
        products = products.filter(
            Q(name__icontains=search_query) |
            Q(sku__icontains=search_query) |
            Q(brand__icontains=search_query) |
            Q(description__icontains=search_query)
        )
    
    # Order and limit
    products = products.order_by('name')[:limit]
    
    # Build response data with real-time stock
    results = []
    for product in products:
        product_data = {
            'id': product.id,
            'name': product.name,
            'sku': product.sku,
            'brand': product.brand or '',
            'description': product.description or '',
            'category': product.category.name if product.category else '',
            'category_id': product.category.id if product.category else None,
            'is_active': product.is_active,
        }
        
        # Add real-time stock information if store_id is provided
        if store_id:
            try:
                inventory = Inventory.objects.get(
                    product=product,
                    store_id=store_id
                )
                
                # Calculate committed stock for real-time availability
                committed_stock = StockTransferItem.objects.filter(
                    product=product,
                    stock_transfer__from_store_id=store_id,
                    stock_transfer__status__in=['pending', 'in_transit']
                ).aggregate(committed=Sum('base_quantity'))['committed'] or 0
                
                available_stock = max(0, inventory.quantity_in_stock - committed_stock)
                
                product_data.update({
                    'physical_stock': inventory.quantity_in_stock,
                    'committed_stock': committed_stock,
                    'available_stock': available_stock,
                    'reorder_level': inventory.reorder_level or 0,
                    'stock_status': 'out_of_stock' if available_stock == 0 else 
                                   'low_stock' if available_stock <= (inventory.reorder_level or 0) else 
                                   'in_stock'
                })
            except Inventory.DoesNotExist:
                product_data.update({
                    'physical_stock': 0,
                    'committed_stock': 0,
                    'available_stock': 0,
                    'reorder_level': 0,
                    'stock_status': 'not_tracked'
                })
        
        # Add unit prices if available
        unit_prices = []
        for unit_price in product.unit_prices.select_related('unit').all():
            unit_prices.append({
                'unit_id': unit_price.unit.id,
                'unit_name': str(unit_price.unit),
                'price': float(unit_price.price),
                'conversion_factor': float(unit_price.conversion_factor),
            })
        
        if unit_prices:
            product_data['unit_prices'] = unit_prices
        
        results.append(product_data)
    
    # Response metadata
    response_data = {
        'success': True,
        'count': len(results),
        'total_available': Product.objects.filter(is_active=True).count() if active_only else Product.objects.count(),
        'filters_applied': {
            'search': search_query,
            'category_id': category_id,
            'active_only': active_only,
            'store_id': store_id,
        },
        'products': results
    }
    
    return JsonResponse(response_data)



@login_required
def products_search_api(request):
    """
    Simplified product search API for autocomplete/select2 widgets.
    Returns minimal product info for dropdown population.
    """
    
    search_query = request.GET.get('q', '').strip()
    limit = int(request.GET.get('limit', 20))
    
    if not search_query:
        return JsonResponse({'results': []})
    
    # Search products
    products = Product.objects.filter(
        Q(name__icontains=search_query) |
        Q(sku__icontains=search_query) |
        Q(brand__icontains=search_query) |
        Q(compatible_with__name__icontains=search_query),
        is_active=True
    ).distinct().order_by('name')[:limit]
    
    results = []
    for product in products:
        results.append({
            'id': product.id,
            'text': f"{product.name} ({product.sku})",
            'name': product.name,
            'sku': product.sku,
            'brand': product.brand or '',
            'cost_price': float(product.cost_price or 0),
        })
    
    return JsonResponse({'results': results})


@login_required
def product_stock_api(request, product_id):
    """
    Get stock levels for a specific product across all stores or a specific store.
    Enhanced with real-time available stock calculations.
    """
    product = get_object_or_404(Product, id=product_id)
    store_id = request.GET.get('store_id')

    if store_id:
        # Get stock for specific store with real-time calculations
        try:
            inventory = Inventory.objects.get(
                product=product,
                store_id=store_id
            )
            
            # Calculate committed stock for real-time availability
            committed_stock = StockTransferItem.objects.filter(
                product=product,
                stock_transfer__from_store_id=store_id,
                stock_transfer__status__in=['pending', 'in_transit']
            ).aggregate(committed=Sum('base_quantity'))['committed'] or 0
            
            available_stock = max(0, inventory.quantity_in_stock - committed_stock)
            
            stock_data = {
                'store_id': int(store_id),
                'store_name': inventory.store.name,
                'physical_stock': inventory.quantity_in_stock,
                'committed_stock': committed_stock,
                'available_stock': available_stock,
                'reorder_level': inventory.reorder_level or 0,
            }
            
            # Add stock status based on available stock
            if available_stock == 0:
                stock_data['status'] = 'out_of_stock'
            elif available_stock <= (inventory.reorder_level or 0):
                stock_data['status'] = 'low_stock'
            else:
                stock_data['status'] = 'in_stock'
            
        except Inventory.DoesNotExist:
            stock_data = {
                'store_id': int(store_id),
                'physical_stock': 0,
                'committed_stock': 0,
                'available_stock': 0,
                'status': 'not_tracked',
                'error': 'Product not tracked in this store'
            }
    
    else:
        # Get stock across all stores with real-time calculations
        inventories = Inventory.objects.filter(product=product).select_related('store')
        
        stores_data = []
        total_physical = 0
        total_committed = 0
        total_available = 0
        
        for inventory in inventories:
            # Calculate committed stock for each store
            committed_stock = StockTransferItem.objects.filter(
                product=product,
                stock_transfer__from_store=inventory.store,
                stock_transfer__status__in=['pending', 'in_transit']
            ).aggregate(committed=Sum('base_quantity'))['committed'] or 0
            
            available_stock = max(0, inventory.quantity_in_stock - committed_stock)
            
            store_stock = {
                'store_id': inventory.store.id,
                'store_name': inventory.store.name,
                'physical_stock': inventory.quantity_in_stock,
                'committed_stock': committed_stock,
                'available_stock': available_stock,
                'reorder_level': inventory.reorder_level or 0,
            }
            
            if available_stock == 0:
                store_stock['status'] = 'out_of_stock'
            elif available_stock <= (inventory.reorder_level or 0):
                store_stock['status'] = 'low_stock'
            else:
                store_stock['status'] = 'in_stock'
            
            stores_data.append(store_stock)
            total_physical += inventory.quantity_in_stock
            total_committed += committed_stock
            total_available += available_stock
        
        stock_data = {
            'total_physical_stock': total_physical,
            'total_committed_stock': total_committed,
            'total_available_stock': total_available,
            'stores': stores_data
        }
    
    response_data = {
        'success': True,
        'product': {
            'id': product.id,
            'name': product.name,
            'sku': product.sku,
            'default_price': float(product.default_price or 0),
        },
        'stock': stock_data
    }
    
    return JsonResponse(response_data)



@login_required
def products_by_category_api(request, category_id):
    """
    Get all products in a specific category.
    Useful for filtering products by category in forms.
    """
    
    category = get_object_or_404(Category, id=category_id)
    active_only = request.GET.get('active_only', 'true').lower() == 'true'
    
    products = Product.objects.filter(category=category)
    if active_only:
        products = products.filter(is_active=True)
    
    products = products.order_by('name')
    
    results = []
    for product in products:
        results.append({
            'id': product.id,
            'name': product.name,
            'sku': product.sku,
            'brand': product.brand or '',
            'cost_price': float(product.cost_price or 0),
            'selling_price': float(product.selling_price or 0),
            'unit': product.unit or 'Piece',
        })
    
    return JsonResponse({
        'success': True,
        'category': {
            'id': category.id,
            'name': category.name,
        },
        'products': results,
        'count': len(results)
    })


@login_required
def product_suggestions_api(request):
    """
    Get product suggestions based on various criteria.
    Useful for recommendation systems or quick access.
    """
    
    suggestion_type = request.GET.get('type', 'recent')
    limit = int(request.GET.get('limit', 10))
    store_id = request.GET.get('store_id')
    
    if suggestion_type == 'low_stock' and store_id:
        # Products with low stock in specific store
        products = Product.objects.filter(
            inventories__store_id=store_id,
            inventories__quantity_in_stock__lte=models.F('inventories__reorder_level'),
            is_active=True
        ).distinct().order_by('name')[:limit]
        
    elif suggestion_type == 'popular':
        # Most frequently used products (you might track this in stock movements)
        products = Product.objects.filter(
            is_active=True
        ).order_by('-created_at')[:limit]  # Placeholder - implement based on usage tracking
        
    elif suggestion_type == 'recent':
        # Recently added products
        products = Product.objects.filter(
            is_active=True
        ).order_by('-created_at')[:limit]
        
    else:
        # Default to alphabetical
        products = Product.objects.filter(
            is_active=True
        ).order_by('name')[:limit]
    
    results = []
    for product in products:
        product_data = {
            'id': product.id,
            'name': product.name,
            'sku': product.sku,
            'brand': product.brand or '',
            'category': product.category.name if product.category else '',
            'cost_price': float(product.cost_price or 0),
            'unit': product.unit or 'Piece',
        }
        
        # Add stock info if store specified
        if store_id:
            try:
                from app.models.products import Inventory
                inventory = Inventory.objects.get(
                    product=product,
                    store_id=store_id
                )
                product_data['available_stock'] = inventory.quantity_in_stock
            except Inventory.DoesNotExist:
                product_data['available_stock'] = 0
        
        results.append(product_data)
    
    return JsonResponse({
        'success': True,
        'suggestion_type': suggestion_type,
        'products': results,
        'count': len(results)
    })
    

    
    
    
    
    
    
    
    
    
    
    
    
    
    
    


def _price_text(prices):
    return '; '.join(
        f"{p.unit}{f' (x{p.conversion_factor:,})' if p.conversion_factor != 1 else ''}: {p.price:,}" for p in prices)


@login_required
def products_export_view(request, format):
    """The products on the products page (its filters applied) as Excel or CSV. Admins only."""
    from django.core.exceptions import PermissionDenied
    from django.http import Http404
    from app.models.organization import OrganizationSetting

    if not can_export_products(request.user):
        raise PermissionDenied('Only admins can export products.')
    if format not in ('csv', 'xlsx'):
        raise Http404

    products = _filter_products(_products_with_stock(), request.GET).order_by('name')
    blends = OrganizationSetting.load().enable_blends
    header = ['Product', 'SKU', 'Barcode', 'Category', 'Brand', 'Description', 'Fits', 'Status', 'VAT exempt',
              'Base unit', 'Base retail price', 'Retail prices', 'Wholesale prices',
              'Physical stock', 'Committed (transfers)', 'Available stock']
    if blends:
        header += ['Blend bottle size', 'Blend retail price', 'Blend wholesale price']

    rows = []
    for p in products:
        prices = p.ordered_unit_prices
        retail = sorted((x for x in prices if x.price_level == ProductUnitPrice.RETAIL), key=lambda x: x.conversion_factor)
        wholesale = sorted((x for x in prices if x.price_level == ProductUnitPrice.WHOLESALE), key=lambda x: x.conversion_factor)
        base = next((x for x in retail if x.conversion_factor == 1), retail[0] if retail else None)
        row = [p.name, p.sku or '', p.barcode or '', p.category.name if p.category else '', p.brand or '',
               p.description or '', compatibility.fits_text(p), 'Active' if p.is_active else 'Inactive',
               'Yes' if p.vat_exempt else 'No',
               str(base.unit) if base else '', int(base.price) if base else '',
               _price_text(retail), _price_text(wholesale),
               p.stock_physical, p.stock_committed, max(0, p.stock_physical - p.stock_committed)]
        if blends:
            row += [p.blend_capacity or '', p.blend_price or '', p.blend_wholesale_price or '']
        rows.append(row)

    filename = f'products_{timezone.localdate().isoformat()}'
    if format == 'csv':
        response = HttpResponse(content_type='text/csv')
        response['Content-Disposition'] = f'attachment; filename="{filename}.csv"'
        writer = csv.writer(response)
        writer.writerow(header)
        writer.writerows(rows)
        return response

    import io
    import openpyxl
    from openpyxl.styles import Font, PatternFill
    from openpyxl.utils import get_column_letter

    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = 'Products'
    ws.append(['Products'])
    ws['A1'].font = Font(bold=True, size=14)
    ws.append([f'As at {timezone.localtime().strftime("%d %b %Y %H:%M")}; {len(rows)} products'])
    ws.append([])
    ws.append(header)
    for cell in ws[ws.max_row]:
        cell.font = Font(bold=True, color='FFFFFF')
        cell.fill = PatternFill('solid', fgColor='1F4E78')
    for values in rows:
        ws.append(values)
    money_cols = [header.index('Base retail price') + 1] + (
        [header.index('Blend retail price') + 1, header.index('Blend wholesale price') + 1] if blends else [])
    for col in money_cols + [header.index(h) + 1 for h in ('Physical stock', 'Committed (transfers)', 'Available stock')]:
        for (cell,) in ws.iter_rows(min_row=5, min_col=col, max_col=col):
            cell.number_format = '#,##0'
    ws.freeze_panes = 'B5'
    ws.auto_filter.ref = f'A4:{get_column_letter(len(header))}{ws.max_row}'
    for i, title in enumerate(header, start=1):
        width = max([len(str(title))] + [len(str(r[i - 1])) for r in rows]) + 2
        ws.column_dimensions[get_column_letter(i)].width = min(width, 50)
    out = io.BytesIO()
    wb.save(out)
    response = HttpResponse(out.getvalue(),
                            content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')
    response['Content-Disposition'] = f'attachment; filename="{filename}.xlsx"'
    return response
