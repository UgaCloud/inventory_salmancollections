from django.shortcuts import render, get_object_or_404, redirect
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from app.models.customers import Customer, CustomerLedger, Payment
from app.forms.customer_forms import CustomerForm
from app.forms.customer_forms import PaymentForm
from app.selectors.customer_selectors import *
from app.services.customer_transactions import allocate_bulk_payment_to_sales
from django.http import JsonResponse, HttpResponseBadRequest
from django.views.decorators.http import require_POST
from app.forms.customer_forms import QuickCustomerForm

@login_required
def customer_list_view(request):
    customers = Customer.objects.all()
    return render(request, 'customers/customer_list.html', {'customers': customers})

@login_required
def customer_detail_view(request, pk):
    customer = get_object_or_404(Customer, pk=pk)
    ledger_entries = customer.ledger_entries.order_by('-date')
    payments = customer.payments.order_by('-payment_date')

    form = CustomerForm(instance=customer)
    payment_form = PaymentForm(initial={'customer': customer, 'store': _default_payment_store(customer)})
    
    context = {
        'customer': customer,
        'ledger_entries': ledger_entries,
        'payments': payments,
        'form': form,
        'payment_form': payment_form,
    }
    return render(request, 'customers/customer_detail.html', context)

@login_required
def customer_create_view(request):
    if request.method == 'POST':
        form = CustomerForm(request.POST)
        if form.is_valid():
            form.save()
            messages.success(request, 'Customer created successfully.')
        else:
            messages.error(request, f'Please correct the errors below.\n{form.errors}')
    return redirect(customer_list_view)

@login_required
def customer_update_view(request, pk):
    customer = get_object_or_404(Customer, pk=pk)
    
    if request.method == 'POST':
        form = CustomerForm(request.POST, instance=customer)
        
        if form.is_valid():
            form.save()
            messages.success(request, 'Customer updated successfully.')
        else:
            messages.error(request, 'Please correct the errors below.')
        
        return redirect('customer_detail', pk=customer.pk)

@login_required
def customer_delete_view(request, pk):
    customer = get_object_or_404(Customer, pk=pk)
    if request.method == 'POST':
        customer.delete()
        messages.success(request, 'Customer deleted successfully.')
        return redirect('customer_list')
    return render(request, 'customers/customer_confirm_delete.html', {'customer': customer})

@login_required
def customer_ledger_list_view(request):
    """
    Lists all customer ledger entries for all customers.
    """
    ledger_entries = get_all_customer_ledgers()

    context = {
        'ledger_entries': ledger_entries,
    }
    
    return render(request, 'customers/customer_ledgers.html', context)

@login_required
def customer_payment_list_view(request):
    """Every customer payment, newest first, with the sales it paid off."""
    from datetime import date
    from django.db.models import Prefetch, Sum
    from app.models.customers import Payment, PaymentAllocation
    from app.models.products import StoreLocation

    payments = (Payment.objects
                .select_related('customer', 'payment_method', 'store')
                .prefetch_related(Prefetch('allocations',
                                           queryset=PaymentAllocation.objects.select_related('sale')))
                .order_by('-payment_date', '-id'))

    start = request.GET.get('start') or ''
    end = request.GET.get('end') or ''
    store = request.GET.get('store') or ''
    try:
        if start:
            payments = payments.filter(payment_date__date__gte=date.fromisoformat(start))
        if end:
            payments = payments.filter(payment_date__date__lte=date.fromisoformat(end))
    except ValueError:
        messages.error(request, 'Dates must be in YYYY-MM-DD format.')
    if store:
        payments = payments.filter(store_id=store)

    context = {
        'payments': payments,
        'total': payments.aggregate(t=Sum('amount'))['t'] or 0,
        'stores': StoreLocation.objects.filter(is_active=True).order_by('name'),
        'filters': {'start': start, 'end': end, 'store': store},
    }
    return render(request, 'customers/customer_payments.html', context)

@login_required
def customer_ledger_detail_view(request, ledger_id):
    import re
    from django.db.models import Q, Sum
    from app.models.customers import Payment
    from app.models.transactions import Sales

    ledger_entry = get_object_or_404(CustomerLedger.objects.select_related('customer'), pk=ledger_id)
    customer = ledger_entry.customer

    # Ledger descriptions carry the receipt/reference: "Sale (Receipt: X)",
    # "Payment received (Ref: X)", "Sale cancelled (Receipt: X)", ...
    match = re.search(r'\((?:Receipt|Ref): ([^)]+)\)', ledger_entry.description or '')
    reference = match.group(1).strip() if match else None
    if reference == 'None':
        reference = None

    sale = Sales.objects.filter(customer=customer, receipt_no=reference).first() if reference else None

    payment = None
    if ledger_entry.transaction_type == 'PAYMENT':
        payments = Payment.objects.filter(customer=customer, amount=ledger_entry.credit)
        payments = payments.filter(reference=reference) if reference else payments.filter(
            Q(reference__isnull=True) | Q(reference=''))
        payment = (payments.filter(payment_date__date=ledger_entry.date.date()).first()
                   or payments.first())

    # Customer balance right after this entry (entries in date order)
    upto = customer.ledger_entries.filter(
        Q(date__lt=ledger_entry.date) | Q(date=ledger_entry.date, pk__lte=ledger_entry.pk))
    totals = upto.aggregate(debit=Sum('debit'), credit=Sum('credit'))
    balance_after = (totals['debit'] or 0) - (totals['credit'] or 0)

    context = {
        'ledger_entry': ledger_entry,
        'customer': customer,
        'sale': sale,
        'payment': payment,
        'allocations': payment.allocations.select_related('sale') if payment else [],
        'balance_after': balance_after,
    }

    return render(request, 'customers/customer_ledger_detail.html', context)

def _default_payment_store(customer):
    """Where the payment goes first: the store of the oldest unpaid sale (or the only store)."""
    from app.models.products import StoreLocation
    from app.models.transactions import Sales
    oldest = (Sales.objects.filter(customer=customer, is_cancelled=False).exclude(balance=0)
              .order_by('sale_date', 'id').first())
    if oldest:
        return oldest.store_id
    stores = list(StoreLocation.objects.values_list('id', flat=True)[:2])
    return stores[0] if len(stores) == 1 else None


@login_required
def record_customer_payment_view(request, pk):
    customer = get_object_or_404(Customer, pk=pk)
    if request.method == 'POST':
        form = PaymentForm(request.POST)
        if form.is_valid():
            payment_amount = form.cleaned_data['amount']
            payment_method = form.cleaned_data['payment_method']
            reference = form.cleaned_data.get('reference', '')
            note = form.cleaned_data.get('note', '')

            allocate_bulk_payment_to_sales(
                customer=customer,
                payment_amount=payment_amount,
                payment_method=payment_method,
                reference=reference,
                note=note,
                store=form.cleaned_data['store'],
            )
            messages.success(request, 'Payment recorded and allocated to outstanding receipts.')
        else:
            errors = '; '.join(f"{form.fields[f].label if f in form.fields else ''} {' '.join(e)}".strip()
                               for f, e in form.errors.items())
            messages.error(request, f'Payment not recorded: {errors}')
        return redirect('customer_detail', pk=customer.pk)

@login_required
@require_POST
def create_customer_ajax(request):
    # Expect JSON body
    try:
        data = request.body.decode('utf-8')
        import json
        payload = json.loads(data) if data else {}
    except Exception:
        return HttpResponseBadRequest('Invalid JSON')

    form = QuickCustomerForm(payload)
    if form.is_valid():
        customer = form.save()
        return JsonResponse({'id': customer.pk, 'name': str(customer)})
    else:
        # return form errors
        return JsonResponse(form.errors, status=400)

