"""
Cashier approval of sales (app/services/sale_flow.py): the cashier's queue
and payment panel, and the dispatch queue for handing items over.

Both queues are cards that refresh themselves (?part=queue returns just the
cards; core/static/assets/js/sales-queue.js). Payment is taken in a side
panel (?panel=1 returns the panel) and dispatching happens in place: those
requests get JSON back. The same views still work as plain pages.
"""
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied
from django.db.models import Count, Q, Sum
from django.http import JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.template.loader import render_to_string
from django.utils import timezone
from django.views.decorators.http import require_POST

from app.models.finance import PaymentMethod
from app.models.transactions import Sales
from app.services import receipts, sale_flow
from app.services.notifications import user_stores
from app.views.sales_views import _override_offer, credit_refusal

ITEM_COUNT = Count('items', filter=Q(items__blend_parent__isnull=True, items__is_cancelled=False))


def _amount(value):
    text = str(value or '').replace(',', '').strip()
    try:
        return int(float(text)) if text else 0
    except ValueError:
        return None


def _own_sale(request, pk):
    """A sale at one of the person's stores."""
    return get_object_or_404(Sales, pk=pk, store__in=user_stores(request.user))


def _in_page(request):
    """Asked for by the queue page's script (it wants JSON or a fragment back)."""
    return request.headers.get('X-Requested-With') == 'XMLHttpRequest'


def _cashier_context(request):
    stores = user_stores(request.user)
    today = timezone.localdate()
    return {
        'waiting': sale_flow.with_waiting_time(sale_flow.awaiting(stores).annotate(item_count=ITEM_COUNT)),
        'approved_today': (Sales.objects.filter(store__in=stores, approved_at__date=today, approved_by=request.user)
                           .select_related('customer', 'store').order_by('-approved_at')[:20]),
        'approval_on': sale_flow.approval_on(),
        'can_dispatch': sale_flow.can_dispatch(request.user),
    }


@login_required
def cashier_view(request):
    """Sales waiting for the customer to pay, oldest first."""
    context = _cashier_context(request)
    if request.GET.get('part') == 'queue':
        return render(request, 'sales/_cashier_queue.html', context)
    return render(request, 'sales/cashier.html', context)


def _payment_context(request, sale, credit_refused=False):
    return {
        'sale': sale,
        'items': sale.items.filter(blend_parent__isnull=True).select_related('product', 'unit').order_by('id'),
        'methods': PaymentMethod.objects.all().order_by('name'),
        'credit_refused': credit_refused,
        'posted': request.POST if request.method == 'POST' else None,
    }


@login_required
def take_payment_view(request, pk):
    """Receive the money and approve (the sale goes to dispatch), or reject it."""
    sale = _own_sale(request, pk)
    if not sale_flow.can_take_payment(request.user):
        raise PermissionDenied('Only cashiers can take payment for sales.')
    methods = PaymentMethod.objects.all()
    credit_refused = False
    errors, done = [], None

    if request.method == 'POST' and sale.stage == Sales.AWAITING_PAYMENT and not sale.is_cancelled:
        if request.POST.get('action') == 'reject':
            reason = request.POST.get('reason', '').strip()
            if not reason:
                errors.append('Say why the sale is rejected (for example: customer left without paying).')
            else:
                try:
                    sale_flow.reject(sale, request.user, reason)
                    done = f'Sale #{sale.receipt_no} rejected: its items are back in stock.'
                except ValueError as e:
                    errors.append(str(e))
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
                errors.append(problem)
            else:
                try:
                    sale = sale_flow.take_payment(sale, request.user, paid, received, method)
                    note = f' {sale.balance:,} left on {sale.customer.name}\'s account.' if sale.balance else ''
                    change = f' Give change: {sale.change:,}.' if sale.change else ''
                    done = (f'Sale #{sale.receipt_no} approved: {sale.amount_paid:,} received.'
                            f'{change}{note} The items can now be handed over.')
                except ValueError as e:
                    errors.append(str(e))

    if _in_page(request):
        if done:
            # credit_refusal may have queued an "allowed over the limit" note
            for m in messages.get_messages(request):
                done = f'{m} {done}'
            return JsonResponse({'ok': True, 'message': done,
                                 'print_url': receipts.auto_url(sale) if sale.stage == Sales.READY else None})
        # Notes from credit_refusal belong in the panel, not the next page
        warnings = [str(m) for m in messages.get_messages(request)]
        context = _payment_context(request, sale, credit_refused)
        context.update(errors=errors + warnings, in_panel=True)
        return JsonResponse({'ok': False, 'html': render_to_string('sales/_payment_panel.html', context, request)})

    if done:
        messages.success(request, done)
        if sale.stage == Sales.READY:
            receipts.print_next_page(request, sale)
        return redirect('sales_cashier')
    for e in errors:
        messages.error(request, e)
    return render(request, 'sales/take_payment.html', _payment_context(request, sale, credit_refused))


@login_required
def dispatch_list_view(request):
    """Paid sales whose items are still to be handed over."""
    stores = user_stores(request.user)
    today = timezone.localdate()
    context = {
        'ready': sale_flow.with_waiting_time(
            sale_flow.ready(stores).prefetch_related('items__product', 'items__unit'), since='approved_at'),
        'waiting_count': sale_flow.awaiting(stores).count(),
        'dispatched_today': (Sales.objects.filter(store__in=stores, dispatched_at__date=today)
                             .select_related('customer', 'store', 'dispatched_by').order_by('-dispatched_at')[:20]),
    }
    if request.GET.get('part') == 'queue':
        return render(request, 'sales/_dispatch_queue.html', context)
    return render(request, 'sales/dispatch.html', context)


BOARD_DISPATCHED_SHOWN = 20


@login_required
def board_view(request):
    """Today's sales by stage: awaiting payment, ready to dispatch, dispatched."""
    stores = user_stores(request.user).order_by('name')
    chosen = stores.filter(pk=request.GET['store']).first() if request.GET.get('store', '').isdigit() else None
    within = [chosen] if chosen else stores
    sees_all = sale_flow.sees_all_sales(request.user)

    def column(sales):
        sales = sales if sees_all else sales.filter(recorded_by=request.user)
        totals = sales.aggregate(count=Count('pk'), amount=Sum('total_amount'))
        return sales.annotate(item_count=ITEM_COUNT), {'count': totals['count'], 'amount': totals['amount'] or 0}

    waiting, waiting_totals = column(sale_flow.awaiting(within))
    ready, ready_totals = column(sale_flow.ready(within))
    done, done_totals = column(sale_flow.dispatched_today(within))
    context = {
        'columns': [
            {'key': 'waiting', 'title': 'Awaiting payment', 'empty': 'No one is waiting to pay.',
             'sales': sale_flow.with_waiting_time(waiting), **waiting_totals},
            {'key': 'ready', 'title': 'Ready to dispatch', 'empty': 'Nothing to hand over.',
             'sales': sale_flow.with_waiting_time(ready, since='approved_at'), **ready_totals},
            {'key': 'done', 'title': 'Dispatched today', 'empty': 'Nothing handed over yet today.',
             'sales': done[:BOARD_DISPATCHED_SHOWN],
             'more': max(0, done_totals['count'] - BOARD_DISPATCHED_SHOWN), **done_totals},
        ],
        'stores': stores,
        'chosen': chosen,
        'own_sales_only': not sees_all,
        'can_take_payment': sale_flow.can_take_payment(request.user),
        'can_dispatch': sale_flow.can_dispatch(request.user),
        'approval_on': sale_flow.approval_on(),
    }
    if request.GET.get('part') == 'queue':
        return render(request, 'sales/_board_columns.html', context)
    return render(request, 'sales/board.html', context)


@login_required
@require_POST
def dispatch_view(request, pk):
    sale = _own_sale(request, pk)
    if not sale_flow.can_dispatch(request.user):
        raise PermissionDenied('Only dispatch staff can hand over the items.')
    try:
        sale_flow.dispatch(sale, request.user)
        ok, message = True, f'Sale #{sale.receipt_no} dispatched: items handed over.'
    except ValueError as e:
        ok, message = False, str(e)
    if _in_page(request):
        return JsonResponse({'ok': ok, 'message': message})
    (messages.success if ok else messages.error)(request, message)
    back = request.POST.get('next')
    return redirect('sales_detail', pk=sale.pk) if back == 'detail' else redirect('sales_dispatch')
