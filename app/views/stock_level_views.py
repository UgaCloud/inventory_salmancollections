"""Stock Levels: each product's stock broken down into its units. See app/services/stock_levels.py."""
import csv
import io
from urllib.parse import urlencode

from django.contrib.auth.decorators import login_required
from django.core.paginator import Paginator
from django.db.models import F, IntegerField, OuterRef, Q, Subquery, Sum
from django.db.models.functions import Coalesce
from django.http import Http404, HttpResponse
from django.shortcuts import render
from django.utils import timezone

from app.models.products import Category, Inventory, Product, StoreLocation
from app.services.stock_levels import product_levels

SHOW = {
    'all': 'All products',
    'in_stock': 'In stock',
    'low': 'Low stock (at or below reorder level)',
    'out': 'Out of stock',
}


def _scope(request):
    """The products (stock annotated for the chosen stores) and the filters, for the page and the export."""
    q = request.GET.get('q', '').strip()
    category = request.GET.get('category', '')
    store_id = request.GET.get('store', '')
    show = request.GET.get('show') if request.GET.get('show') in SHOW else 'all'

    all_stores = StoreLocation.objects.filter(is_active=True).select_related('branch').order_by('name')
    store = all_stores.filter(pk=store_id).first() if store_id.isdigit() else None
    stores = [store] if store else list(all_stores)

    in_stores = Inventory.objects.filter(product=OuterRef('pk'), store__in=stores).values('product')
    products = (Product.objects.filter(is_active=True).select_related('category')
                .annotate(stock=Coalesce(Subquery(in_stores.annotate(t=Sum('quantity_in_stock')).values('t'),
                                                  output_field=IntegerField()), 0),
                          reorder=Coalesce(Subquery(in_stores.annotate(t=Sum('reorder_level')).values('t'),
                                                    output_field=IntegerField()), 0))
                .order_by('name'))
    if q:
        products = products.filter(Q(name__icontains=q) | Q(sku__icontains=q) | Q(brand__icontains=q)
                                   | Q(barcode__icontains=q))
    if category.isdigit():
        products = products.filter(category_id=int(category))
    if show == 'in_stock':
        products = products.filter(stock__gt=0)
    elif show == 'out':
        products = products.filter(stock=0)
    elif show == 'low':
        products = products.filter(stock__lte=F('reorder'))

    filters = {'q': q, 'category': category, 'store': store_id, 'show': show}
    return products, stores, store, all_stores, filters


@login_required
def stock_levels_view(request):
    products, stores, store, all_stores, filters = _scope(request)
    page = Paginator(products, 50).get_page(request.GET.get('page'))
    query = urlencode([(k, v) for k, v in filters.items() if v and not (k == 'show' and v == 'all')])
    return render(request, 'products/stock_levels.html', {
        'page': page,
        'levels': product_levels(Product.objects.filter(pk__in=[p.pk for p in page.object_list])
                                 .select_related('category').order_by('name'), stores),
        'filters': filters, 'show_options': SHOW, 'categories': Category.objects.order_by('name'),
        'stores': all_stores, 'store': store, 'query': query,
    })


def _status(row):
    return 'Out of stock' if row.is_out else 'Low' if row.is_low else 'In stock'


@login_required
def stock_levels_export_view(request, format):
    """The listed products' stock levels as CSV or Excel (all pages)."""
    if format not in ('csv', 'xlsx'):
        raise Http404
    products, stores, store, _, filters = _scope(request)
    levels = product_levels(Product.objects.filter(pk__in=products.values('pk'))
                            .select_related('category').order_by('name'), stores)
    # All stores: each store's stock in its own columns, after the total
    per_store = [] if store else stores
    header = (['Product', 'SKU', 'Category', 'In stock', 'Base unit', 'In whole units', 'Also counted as',
               'Reorder level', 'Status']
              + [f'{s.name}: in stock' for s in per_store] + [f'{s.name}: in whole units' for s in per_store])
    rows = []
    for row in levels:
        by_store = {s.pk: lvl for s, lvl, _ in row.stores}
        rows.append(
            [row.product.name, row.product.sku, row.product.category.name if row.product.category else '',
             row.total.quantity, row.total.base_name, row.total.breakdown_text,
             '; '.join(text for _, text in row.total.other_units), row.reorder_level, _status(row)]
            + [by_store[s.pk].quantity if s.pk in by_store else 0 for s in per_store]
            + [by_store[s.pk].breakdown_text if s.pk in by_store else '' for s in per_store])

    filename = f'stock_levels_{timezone.localdate().isoformat()}'
    if format == 'csv':
        response = HttpResponse(content_type='text/csv')
        response['Content-Disposition'] = f'attachment; filename="{filename}.csv"'
        writer = csv.writer(response)
        writer.writerow(header)
        writer.writerows(rows)
        return response

    import openpyxl
    from openpyxl.styles import Font, PatternFill
    from openpyxl.utils import get_column_letter

    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = 'Stock levels'
    ws.append([f'Stock levels: {store.name if store else "All stores"}'])
    ws['A1'].font = Font(bold=True, size=14)
    ws.append([f'As at {timezone.localtime().strftime("%d %b %Y %H:%M")}'
               + (f'; {SHOW[filters["show"]]}' if filters['show'] != 'all' else '')])
    ws.append([])
    ws.append(header)
    for cell in ws[ws.max_row]:
        cell.font = Font(bold=True, color='FFFFFF')
        cell.fill = PatternFill('solid', fgColor='1F4E78')
    for values in rows:
        ws.append(values)
    ws.freeze_panes = 'B5'
    for i, title in enumerate(header, start=1):
        width = max([len(str(title))] + [len(str(r[i - 1])) for r in rows]) + 2
        ws.column_dimensions[get_column_letter(i)].width = min(width, 50)
    out = io.BytesIO()
    wb.save(out)
    response = HttpResponse(out.getvalue(),
                            content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')
    response['Content-Disposition'] = f'attachment; filename="{filename}.xlsx"'
    return response
