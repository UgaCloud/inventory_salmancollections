"""Pour into Display and the Blend Sales report. See app/services/display.py."""
from datetime import timedelta

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import ValidationError
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.utils.dateparse import parse_date
from django.views.decorators.http import require_POST

from app.models.blends import DisplayPour
from app.models.products import Product, StoreLocation, UnitOfMeasure
from app.services import display
from app.services.daily_cash import is_admin_user
from app.views.blend_views import _blends_off


@login_required
def display_view(request):
    if (off := _blends_off(request)):
        return off
    stores = StoreLocation.objects.filter(is_active=True).order_by('-is_default', 'name')
    if request.method == 'POST':
        store = StoreLocation.objects.filter(pk=request.POST.get('store') or 0, is_active=True).first()
        product = Product.objects.filter(pk=request.POST.get('product') or 0, is_active=True).first()
        unit = UnitOfMeasure.objects.filter(pk=request.POST.get('unit') or 0).first()
        bottles = request.POST.get('bottles', '').strip()
        if not (store and product and unit):
            messages.error(request, 'Choose the store, the product and the bottle size.')
        elif not bottles.isdigit():
            messages.error(request, 'Enter how many whole bottles were poured.')
        else:
            try:
                pour = display.record_pour(store, product, unit, int(bottles), user=request.user,
                                           note=request.POST.get('note', '').strip()[:255])
                messages.success(request, f'{pour.bottles} x {pour.unit} {product.name} poured into the '
                                          f'display at {store.name}: {pour.quantity} {product.get_base_unit() or ""} added.')
            except ValidationError as e:
                messages.error(request, ' '.join(e.messages))
        return redirect(f"{request.path}?store={request.POST.get('store', '')}")

    selected = request.GET.get('store', '')
    pours = DisplayPour.objects.select_related('store', 'product', 'unit', 'recorded_by')
    if selected.isdigit():
        pours = pours.filter(store_id=int(selected))
    default_store = stores.filter(pk=selected).first() if selected.isdigit() else stores.first()
    return render(request, 'sales/display.html', {
        'stores': stores, 'selected_store': selected, 'default_store': default_store,
        'displays': display.displays(stores), 'pours': pours[:100],
        'products': display.pourable_products(), 'can_undo': is_admin_user(request.user),
    })


@login_required
@require_POST
def display_pour_undo_view(request, pour_id):
    pour = get_object_or_404(DisplayPour, pk=pour_id)
    if not is_admin_user(request.user):
        messages.error(request, 'Only an admin can undo a pour.')
    else:
        try:
            label = f'{pour.bottles} x {pour.unit} {pour.product.name} poured at {pour.store.name}'
            display.undo_pour(pour)
            messages.success(request, f'Undone: {label}. The bottles are back in stock.')
        except ValidationError as e:
            messages.error(request, ' '.join(e.messages))
    return redirect('display_pours')


@login_required
def blend_sales_report_view(request):
    if (off := _blends_off(request)):
        return off
    today = timezone.localdate()
    period = request.GET.get('period') if request.GET.get('period') in display.PERIODS else 'day'
    default_start = {'day': today - timedelta(days=13), 'week': today - timedelta(weeks=11),
                     'month': today.replace(month=1, day=1)}[period]
    start = parse_date(request.GET.get('start', '') or '') or default_start
    end = parse_date(request.GET.get('end', '') or '') or today
    store_id = request.GET.get('store', '')
    report = display.blend_sales(start, end, int(store_id) if store_id.isdigit() else None, period)
    stores = StoreLocation.objects.filter(is_active=True).order_by('name')
    return render(request, 'reports/blend_sales.html', dict(
        report, start=start, end=end, period=period, stores=stores, selected_store=store_id,
        displays=display.displays(stores.filter(pk=int(store_id)) if store_id.isdigit() else stores)))
