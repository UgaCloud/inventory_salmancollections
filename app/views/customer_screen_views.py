"""The customer screen (app/services/customer_screen.py) and the page with each store's address."""
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_safe

from app.models.products import StoreLocation
from app.services import customer_screen, sale_flow
from app.services.notifications import user_stores
from app.services.restock import is_manager


@never_cache
@require_safe
def screen_view(request, key):
    """Public: what the TV shows. ?part=numbers returns just the numbers, for refreshing."""
    store = get_object_or_404(StoreLocation, screen_key=key, is_active=True)
    context = {'store': store, **customer_screen.content(store)}
    part = request.GET.get('part') == 'numbers'
    return render(request, 'sales/_customer_screen_numbers.html' if part else 'sales/customer_screen.html', context)


@login_required
def screens_view(request):
    stores = user_stores(request.user).order_by('name')
    can_change = is_manager(request.user)
    if request.method == 'POST':
        if not can_change:
            raise PermissionDenied('Only managers can change the customer screens.')
        store = get_object_or_404(stores, pk=request.POST.get('store') or 0)
        if request.POST.get('action') == 'off':
            customer_screen.switch_off(store)
            messages.success(request, f'The customer screen of {store.name} is off.')
        else:
            replaced = bool(store.screen_key)
            customer_screen.new_key(store)
            messages.success(request, f'{store.name} has a new screen address. '
                             + ('The old one no longer works.' if replaced else 'Open it on the TV.'))
        return redirect('customer_screens')
    stores = list(stores)
    for store in stores:
        store.screen_url = (request.build_absolute_uri(reverse('customer_screen', args=[store.screen_key]))
                            if store.screen_key else None)
    return render(request, 'sales/customer_screens.html', {
        'stores': stores, 'can_change': can_change, 'approval_on': sale_flow.approval_on()})
