"""Supplier payments, supplier statements and the payables (creditors) page.
The money logic lives in app/services/payables.py."""
from datetime import date

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import ValidationError
from django.db.models import Prefetch, Sum
from django.shortcuts import get_object_or_404, redirect, render
from django.views.decorators.http import require_POST

from app.forms.suppliers_form import SupplierPaymentForm
from app.models.products import StoreLocation
from app.models.suppliers import Supplier, SupplierPayment, SupplierPaymentAllocation
from app.services import payables


def _date_param(request, name):
    value = request.GET.get(name) or ''
    try:
        return date.fromisoformat(value) if value else None, value
    except ValueError:
        messages.error(request, f'"{value}" is not a date (use YYYY-MM-DD).')
        return None, ''


def _open_orders_for_form():
    """Every received order with something left to pay, for the payment form's order list."""
    from app.models.transactions import PurchaseOrder
    return (payables.orders_with_payments(PurchaseOrder.objects.filter(status='RECEIVED'))
            .filter(balance_due__gt=0).select_related('supplier').order_by('supplier__name', 'purchase_date', 'id'))


@login_required
def supplier_payment_list_view(request):
    if request.method == 'POST':
        form = SupplierPaymentForm(request.POST)
        if form.is_valid():
            d = form.cleaned_data
            try:
                payment = payables.record_supplier_payment(
                    d['supplier'], d['amount'], d['payment_method'], store=d['store'], date=d['date'],
                    user=request.user.get_username(), reference=d['reference'], note=d['note'],
                    purchase_order=d['purchase_order'])
            except ValidationError as e:
                messages.error(request, 'Payment not saved. ' + ' '.join(e.messages))
            else:
                parts = ', '.join(f'PO-{a.purchase_order_id}' for a in payment.allocations.all())
                left = payment.unallocated
                msg = f'Paid UGX {payment.amount:,.0f} to {payment.supplier.name}'
                msg += f' against {parts}.' if parts else '.'
                if left > 0:
                    msg += f' UGX {left:,.0f} is kept as an advance with the supplier.'
                messages.success(request, msg)
            return redirect('supplier_payment_list')
        errors = '; '.join(f"{form.fields[f].label or f}: {' '.join(v)}" if f != '__all__' else ' '.join(v)
                           for f, v in form.errors.items())
        messages.error(request, f'Payment not saved. {errors}')
        return redirect('supplier_payment_list')

    start, start_s = _date_param(request, 'start')
    end, end_s = _date_param(request, 'end')
    supplier_id = request.GET.get('supplier') or ''
    payments = (SupplierPayment.objects.select_related('supplier', 'payment_method', 'store')
                .prefetch_related(Prefetch('allocations', queryset=SupplierPaymentAllocation.objects.order_by('id'))))
    if start:
        payments = payments.filter(date__gte=start)
    if end:
        payments = payments.filter(date__lte=end)
    if supplier_id:
        payments = payments.filter(supplier_id=supplier_id)

    initial = {}
    if 'pay' in request.GET:                # "Record payment" links from statements / payables
        initial['supplier'] = request.GET.get('pay') or ''
        initial['purchase_order'] = request.GET.get('po') or None
    context = {
        'payments': payments,
        'total': payments.aggregate(t=Sum('amount'))['t'] or 0,
        'form': SupplierPaymentForm(initial=initial),
        'open_orders': _open_orders_for_form(),
        'suppliers': Supplier.objects.order_by('name'),
        'filters': {'start': start_s, 'end': end_s, 'supplier': supplier_id},
        'open_form': 'pay' in request.GET,
        'preselect': initial,
    }
    return render(request, 'finance/supplier_payments.html', context)


@login_required
@require_POST
def delete_supplier_payment_view(request, pk):
    payment = get_object_or_404(SupplierPayment.objects.select_related('supplier'), pk=pk)
    who, amount = payment.supplier.name, payment.amount
    payment.delete()
    messages.success(request, f'Deleted the UGX {amount:,.0f} payment to {who}; its purchase orders owe that again.')
    return redirect(request.POST.get('next') or 'supplier_payment_list')


@login_required
def supplier_statement_view(request, supplier_id):
    supplier = get_object_or_404(Supplier, pk=supplier_id)
    start, start_s = _date_param(request, 'start')
    end, end_s = _date_param(request, 'end')
    statement = payables.supplier_statement(supplier, start, end)
    aging = payables.payables_aging(supplier=supplier)
    row = aging['rows'][0] if aging['rows'] else None
    context = {
        'supplier': supplier,
        'statement': statement,
        'aging_cards': [dict(key=k, label=label, amount=row['buckets'][k]) for k, label in aging['buckets']]
                       if row and row['owed_on_orders'] else [],
        'open_orders': aging['orders'],
        'terms_days': payables.terms_days(supplier.payment_terms),
        'filters': {'start': start_s, 'end': end_s},
    }
    return render(request, 'finance/supplier_statement.html', context)


@login_required
def payables_view(request):
    as_of, as_of_s = _date_param(request, 'as_of')
    aging = payables.payables_aging(as_of=as_of)
    return render(request, 'finance/payables.html', dict(aging, as_of_s=as_of_s))
