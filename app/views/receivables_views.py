"""Debtor aging (receivables) and customer statements. Logic: app/services/receivables.py."""
from datetime import date

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.shortcuts import get_object_or_404, render

from app.models.customers import Customer
from app.models.products import StoreLocation
from app.services import receivables


def _date_param(request, name):
    value = request.GET.get(name) or ''
    try:
        return (date.fromisoformat(value) if value else None), value
    except ValueError:
        messages.error(request, f'"{value}" is not a date (use YYYY-MM-DD).')
        return None, ''


@login_required
def receivables_view(request):
    store_id = request.GET.get('store') or ''
    store = StoreLocation.objects.filter(pk=store_id).first() if store_id.isdigit() else None
    aging = receivables.receivables_aging(store=store)
    return render(request, 'customers/receivables.html', dict(
        aging, stores=StoreLocation.objects.filter(is_active=True).order_by('name'),
        store=store, store_id=store_id))


@login_required
def customer_statement_view(request, pk):
    customer = get_object_or_404(Customer, pk=pk)
    start, start_s = _date_param(request, 'start')
    end, end_s = _date_param(request, 'end')
    aging = receivables.receivables_aging(customer=customer)
    row = aging['rows'][0] if aging['rows'] else None
    context = {
        'customer': customer,
        'statement': receivables.customer_statement(customer, start, end),
        'aging_cards': [dict(key=k, label=label, amount=row['buckets'][k]) for k, label in aging['buckets']]
                       if row and row['owed_on_sales'] else [],
        'open_sales': aging['sales'],
        'credit': row['credit'] if row else 0,
        'filters': {'start': start_s, 'end': end_s},
        'today': aging['today'],
    }
    return render(request, 'customers/customer_statement.html', context)
