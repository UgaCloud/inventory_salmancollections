"""Sales returns pages. The logic is in app/services/sales_returns.py."""
from datetime import date

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import ValidationError
from django.db.models import Prefetch, Sum
from django.shortcuts import get_object_or_404, redirect, render
from django.views.decorators.http import require_POST

from app.models.finance import PaymentMethod
from app.models.products import StoreLocation
from app.models.transactions import Sales, SalesReturn, SalesReturnItem
from app.services import sales_returns


def _date(value):
    try:
        return date.fromisoformat(value) if value else None
    except ValueError:
        return None


@login_required
def sales_return_list_view(request):
    receipt = (request.GET.get('receipt') or '').strip()
    if receipt:                                   # "New return": find the sale by receipt number
        sale = Sales.objects.filter(receipt_no__iexact=receipt).first()
        if sale:
            return redirect('sales_return_create', sale_id=sale.pk)
        messages.error(request, f'No sale with receipt number "{receipt}".')
        return redirect('sales_return_list')

    start_s, end_s, store_id = request.GET.get('start', ''), request.GET.get('end', ''), request.GET.get('store', '')
    returns = (SalesReturn.objects.select_related('sale__customer', 'sale__store', 'refund_method')
               .prefetch_related(Prefetch('items', queryset=SalesReturnItem.objects.select_related(
                   'product', 'sale_item__unit'))))
    if _date(start_s):
        returns = returns.filter(date__gte=_date(start_s))
    if _date(end_s):
        returns = returns.filter(date__lte=_date(end_s))
    if store_id:
        returns = returns.filter(sale__store_id=store_id)
    totals = returns.aggregate(total=Sum('total'), refunded=Sum('refund_amount'))
    return render(request, 'sales/sales_returns.html', {
        'returns': returns,
        'totals': totals,
        'stores': StoreLocation.objects.filter(is_active=True).order_by('name'),
        'filters': {'start': start_s, 'end': end_s, 'store': store_id},
    })


@login_required
def sales_return_create_view(request, sale_id):
    sale = get_object_or_404(Sales.objects.select_related('customer', 'store'), pk=sale_id)
    if sale.is_cancelled:
        messages.error(request, f'Sale {sale.receipt_no} is cancelled: nothing to return.')
        return redirect('sales_detail', pk=sale.pk)
    lines = sales_returns.returnable_lines(sale)
    methods = PaymentMethod.objects.filter(is_active=True).order_by('name')

    if request.method == 'POST':
        chosen = []
        for line in lines:
            item = line['item']
            raw = (request.POST.get(f'qty_{item.pk}') or '').strip()
            if not raw:
                continue
            try:
                qty = int(raw)
            except ValueError:
                messages.error(request, f'"{raw}" is not a whole number ({item.product}).')
                return redirect('sales_return_create', sale_id=sale.pk)
            chosen.append((item, qty, request.POST.get(f'restock_{item.pk}') == 'on'))
        method = methods.filter(pk=request.POST.get('refund_method') or 0).first()
        try:
            ret = sales_returns.create_return(
                sale, chosen, user=request.user.get_username(), date=_date(request.POST.get('date')),
                reason=request.POST.get('reason', '').strip(), settle=request.POST.get('settle', 'refund'),
                refund_method=method)
        except ValidationError as e:
            messages.error(request, 'Return not saved. ' + ' '.join(e.messages))
            return redirect('sales_return_create', sale_id=sale.pk)
        parts = [f'Return {ret.reference} recorded: UGX {ret.total:,.0f} of goods.']
        if ret.applied_to_sale:
            parts.append(f'UGX {ret.applied_to_sale:,.0f} taken off what the sale owed.')
        if ret.refund_amount:
            parts.append(f'Refund UGX {ret.refund_amount:,.0f} by {ret.refund_method}.')
        if ret.credit_amount:
            parts.append(f'UGX {ret.credit_amount:,.0f} kept as credit for {sale.customer}.')
        messages.success(request, ' '.join(parts))
        return redirect('sales_detail', pk=sale.pk)

    return render(request, 'sales/sales_return_form.html', {
        'sale': sale,
        'lines': lines,
        'methods': methods,
        'default_method': methods.filter(is_default=True).first() or sale.payment_method,
        'can_return': any(l['returnable'] for l in lines),
    })


@login_required
@require_POST
def sales_return_delete_view(request, pk):
    ret = get_object_or_404(SalesReturn.objects.select_related('sale'), pk=pk)
    reference, sale = ret.reference, ret.sale
    sales_returns.delete_return(ret, user=request.user.get_username())
    messages.success(request, f'Return {reference} deleted: stock taken back out and the sale restored.')
    return redirect(request.POST.get('next') or 'sales_return_list')
