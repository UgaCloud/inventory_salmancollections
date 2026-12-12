"""
Acting on low stock reminders (app/services/restock.py): managers reorder
from suppliers, everyone else asks another store for stock; anyone can
snooze a store's reminders.
"""
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied
from django.db.models import Sum
from django.shortcuts import redirect, render
from django.urls import reverse
from django.utils.http import url_has_allowed_host_and_scheme
from django.views.decorators.http import require_POST

from app.models.products import Inventory, StoreLocation
from app.models.suppliers import Supplier
from app.services import restock
from app.services.notifications import user_stores


def _store(request, stores):
    """The store asked for (one of the person's), else the first with low stock, else the first."""
    wanted = request.POST.get('store') or request.GET.get('store')
    if wanted and str(wanted).isdigit():
        store = stores.filter(pk=wanted).first()
        if store:
            return store
    low = restock.low_stock([s.pk for s in stores]).values_list('store_id', flat=True).first()
    return stores.filter(pk=low).first() if low else stores.order_by('name').first()


def _whole(value):
    text = str(value or '').replace(',', '').strip()
    return int(text) if text.isdigit() else None


def _picked(request, lines):
    """The ticked lines with their quantity and unit; errors as messages."""
    picks, errors = [], []
    for line in lines:
        key = line.inventory.pk
        if not request.POST.get(f'pick-{key}'):
            continue
        qty = _whole(request.POST.get(f'qty-{key}'))
        units = {str(u.pk): u for u, _ in line.units}
        unit = units.get(request.POST.get(f'unit-{key}', ''))
        if not qty:
            errors.append(f'{line.product.name}: enter a quantity of 1 or more.')
        elif unit is None:
            errors.append(f'{line.product.name}: choose one of its units.')
        else:
            picks.append((line, unit, qty))
    return picks, errors


def _prepare(lines, post=None, suppliers=None):
    """Ticked by default unless already on order; after a failed submit, what was typed."""
    for line in lines:
        line.picked = not line.on_order
        if post is None:
            continue
        key = line.inventory.pk
        line.picked = bool(post.get(f'pick-{key}'))
        line.quantity = _whole(post.get(f'qty-{key}')) or line.quantity
        unit = {str(u.pk): (u, f) for u, f in line.units}.get(post.get(f'unit-{key}', ''))
        if unit:
            line.unit, line.factor = unit
        cost = _whole(post.get(f'cost-{key}'))
        if cost is not None:
            line.unit_cost = cost
        if suppliers is not None:
            line.supplier = suppliers.get(post.get(f'supplier-{key}', ''), line.supplier)
    return lines


@login_required
def reorder_view(request):
    """Managers: draft purchase orders for low stock, one per supplier."""
    if not restock.is_manager(request.user):
        raise PermissionDenied('Only managers can reorder from suppliers.')
    stores = user_stores(request.user)
    store = _store(request, stores)
    lines = restock.lines_for(store) if store else []

    if request.method == 'POST' and store:
        picks, errors = _picked(request, lines)
        suppliers = {str(s.pk): s for s in Supplier.objects.filter(is_active=True)}
        orders_in = []
        for line, unit, qty in picks:
            key = line.inventory.pk
            supplier = suppliers.get(request.POST.get(f'supplier-{key}', ''))
            cost = _whole(request.POST.get(f'cost-{key}'))
            if supplier is None:
                errors.append(f'{line.product.name}: choose the supplier to order from.')
            elif cost is None:
                errors.append(f'{line.product.name}: enter the cost per {unit.name} (0 if not known yet).')
            else:
                orders_in.append((line.product, unit, qty, cost, supplier))
        if not picks and not errors:
            errors.append('Tick the products to reorder.')
        if errors:
            for e in errors[:8]:
                messages.error(request, e)
        else:
            orders = restock.create_purchase_orders(store, orders_in, request.user)
            names = ', '.join(f'PO-{o.pk} ({o.supplier.name})' for o in orders)
            messages.success(request, f'Draft purchase order{"s" if len(orders) != 1 else ""} created: {names}. '
                                      'Check the quantities and costs, then mark them received when the stock arrives.')
            return redirect('purchase_order_detail', order_id=orders[0].pk) if len(orders) == 1 \
                else redirect('purchase_order_list')

    posted = request.POST if request.method == 'POST' else None
    _prepare(lines, posted, {str(s.pk): s for s in Supplier.objects.filter(is_active=True)})
    return render(request, 'stock/restock.html', {
        'mode': 'reorder', 'store': store, 'stores': stores, 'lines': lines,
        'suppliers': Supplier.objects.filter(is_active=True).order_by('name'),
        'config': restock.settings(),
    })


@login_required
def request_view(request):
    """Everyone: ask another store for the low stock (a transfer request, approved as usual)."""
    stores = user_stores(request.user)
    store = _store(request, stores)
    lines = restock.lines_for(store) if store else []
    sources = StoreLocation.objects.filter(is_active=True).exclude(pk=getattr(store, 'pk', None)).order_by('name')
    # Suggest the store holding most of these products
    held = (Inventory.objects.filter(store__in=sources, product_id__in=[l.product.pk for l in lines])
            .values('store_id').annotate(total=Sum('quantity_in_stock')).order_by('-total').first())
    default_source = held['store_id'] if held and held['total'] else getattr(sources.filter(is_default=True).first(), 'pk', None)

    if request.method == 'POST' and store:
        picks, errors = _picked(request, lines)
        source = sources.filter(pk=request.POST.get('from_store') or 0).first()
        if source is None:
            errors.append('Choose the store to ask for the stock.')
        if not picks and not errors:
            errors.append('Tick the products to ask for.')
        if errors:
            for e in errors[:8]:
                messages.error(request, e)
        else:
            tr = restock.create_transfer_request(store, source, [(l.product, u, q) for l, u, q in picks],
                                                 request.user, request.POST.get('note', '').strip())
            messages.success(request, f'Transfer request #{tr.pk} sent to {source.name}. '
                                      'You will be notified when it is approved and the stock is on its way.')
            return redirect(f"{reverse('restock_request')}?store={store.pk}")

    _prepare(lines, request.POST if request.method == 'POST' else None)
    if request.method == 'POST' and request.POST.get('from_store', '').isdigit():
        default_source = int(request.POST['from_store'])
    return render(request, 'stock/restock.html', {
        'mode': 'request', 'store': store, 'stores': stores, 'lines': lines, 'sources': sources,
        'default_source': default_source, 'config': restock.settings(),
        'can_reorder': restock.is_manager(request.user),
    })


@login_required
@require_POST
def snooze_view(request):
    """Hide low stock reminders for one store (or all of the person's) for 1 or 3 days."""
    stores = user_stores(request.user)
    if request.POST.get('store'):
        stores = stores.filter(pk=request.POST['store'])
    days = 3 if request.POST.get('days') == '3' else 1
    restock.snooze(request.user, list(stores), days)
    messages.info(request, 'Low stock reminders hidden until ' + ('tomorrow.' if days == 1 else '3 days from now.'))
    back = request.POST.get('next') or reverse('notifications')
    if not url_has_allowed_host_and_scheme(back, allowed_hosts={request.get_host()}):
        back = reverse('notifications')
    return redirect(back)
