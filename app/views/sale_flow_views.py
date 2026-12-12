"""
Cashier approval of sales (app/services/sale_flow.py): the cashier's queue
and payment page, and the dispatch list for handing items over.
"""
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.views.decorators.http import require_POST

from app.models.finance import PaymentMethod
from app.models.transactions import Sales
from app.services import sale_flow
from app.services.notifications import user_stores
from app.views.sales_views import _override_offer, credit_refusal


def _amount(value):
    text = str(value or '').replace(',', '').strip()
    try:
        return int(float(text)) if text else 0
    except ValueError:
        return None


def _own_sale(request, pk):
    """A sale at one of the person's stores."""
    return get_object_or_404(Sales, pk=pk, store__in=user_stores(request.user))


@login_required
def cashier_view(request):
    """Sales waiting for the customer to pay, oldest first."""
    stores = user_stores(request.user)
    today = timezone.localdate()
    return render(request, 'sales/cashier.html', {
        'waiting': sale_flow.awaiting(stores),
        'approved_today': (Sales.objects.filter(store__in=stores, approved_at__date=today, approved_by=request.user)
                           .select_related('customer', 'store').order_by('-approved_at')[:20]),
        'approval_on': sale_flow.approval_on(),
        'can_dispatch': sale_flow.can_dispatch(request.user),
    })


@login_required
def take_payment_view(request, pk):
    """Receive the money and approve (the sale goes to dispatch), or reject it."""
    sale = _own_sale(request, pk)
    if not sale_flow.can_take_payment(request.user):
        raise PermissionDenied('Only cashiers can take payment for sales.')
    methods = PaymentMethod.objects.all().order_by('name')
    credit_refused = False

    if request.method == 'POST' and sale.stage == Sales.AWAITING_PAYMENT and not sale.is_cancelled:
        if request.POST.get('action') == 'reject':
            reason = request.POST.get('reason', '').strip()
            if not reason:
                messages.error(request, 'Say why the sale is rejected (for example: customer left without paying).')
            else:
                try:
                    sale_flow.reject(sale, request.user, reason)
                    messages.success(request, f'Sale #{sale.receipt_no} rejected: its items are back in stock.')
                    return redirect('sales_cashier')
                except ValueError as e:
                    messages.error(request, str(e))
        else:
            paid = _amount(request.POST.get('amount_paid'))
            received = _amount(request.POST.get('amount_received'))
            method = methods.filter(pk=request.POST.get('payment_method') or 0).first()
            problem = 'Enter the amounts as whole numbers.' if paid is None or received is None \
                else sale_flow.payment_problem(sale, min(paid, sale.total_amount), method)
            if problem is None and sale.customer_id:
                # The unpaid part goes on the customer's account (the whole
                # sale is already there from when it was recorded)
                problem = credit_refusal(request, sale.customer, sale.total_amount - min(paid, sale.total_amount),
                                         replacing=sale.balance)
                credit_refused = _override_offer(request) if problem else False
            if problem:
                messages.error(request, problem)
            else:
                try:
                    sale = sale_flow.take_payment(sale, request.user, paid, received, method)
                    note = f' {sale.balance:,} left on {sale.customer.name}\'s account.' if sale.balance else ''
                    change = f' Change: {sale.change:,}.' if sale.change else ''
                    messages.success(request, f'Sale #{sale.receipt_no} approved: {sale.amount_paid:,} received.'
                                              f'{change}{note} The items can now be handed over.')
                    return redirect('sales_cashier')
                except ValueError as e:
                    messages.error(request, str(e))

    return render(request, 'sales/take_payment.html', {
        'sale': sale,
        'items': sale.items.filter(blend_parent__isnull=True).select_related('product', 'unit').order_by('id'),
        'methods': methods,
        'credit_refused': credit_refused,
        'posted': request.POST if request.method == 'POST' else None,
    })


@login_required
def dispatch_list_view(request):
    """Paid sales whose items are still to be handed over."""
    stores = user_stores(request.user)
    today = timezone.localdate()
    return render(request, 'sales/dispatch.html', {
        'ready': sale_flow.ready(stores).prefetch_related('items__product', 'items__unit'),
        'waiting_count': sale_flow.awaiting(stores).count(),
        'dispatched_today': (Sales.objects.filter(store__in=stores, dispatched_at__date=today)
                             .select_related('customer', 'store', 'dispatched_by').order_by('-dispatched_at')[:20]),
    })


@login_required
@require_POST
def dispatch_view(request, pk):
    sale = _own_sale(request, pk)
    if not sale_flow.can_dispatch(request.user):
        raise PermissionDenied('Only dispatch staff can hand over the items.')
    try:
        sale_flow.dispatch(sale, request.user)
        messages.success(request, f'Sale #{sale.receipt_no} dispatched: items handed over.')
    except ValueError as e:
        messages.error(request, str(e))
    back = request.POST.get('next')
    return redirect('sales_detail', pk=sale.pk) if back == 'detail' else redirect('sales_dispatch')
