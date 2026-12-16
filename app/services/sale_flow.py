"""
Cashier approval of sales (Settings > Sales > "Cashier approves sales before
dispatch").

    sales person records the sale  ->  awaiting payment   (stock held)
    cashier takes the money        ->  ready to dispatch  (or rejects: the
                                                           sale is cancelled
                                                           and stock returns)
    dispatch staff hand over       ->  dispatched

A sale recorded with the step switched off has a blank stage: paid and
handed over at the counter, as before. Taking payment works like editing a
sale's payment: the sale's Payment, customer ledger, cash flow and journal
entries are brought in line (sync_sale_finance and the Sales signals).
"""
from django.db import transaction
from django.urls import reverse
from django.utils import timezone

from app.models.transactions import Sales


def approval_on():
    from app.models.organization import OrganizationSetting
    return bool(OrganizationSetting.load().sales_approval)


def can_take_payment(user):
    """Cashiers: roles with the Cashier module (managers and admins have it too)."""
    from app.utils.module_mapping import user_has_module_access
    return user.is_authenticated and user_has_module_access(user, 17)


def can_dispatch(user):
    """Roles with the Dispatch module hand the items over (managers and admins have it too)."""
    from app.utils.module_mapping import user_has_module_access
    return user.is_authenticated and user_has_module_access(user, 18)


def awaiting(stores):
    return (Sales.objects.filter(stage=Sales.AWAITING_PAYMENT, is_cancelled=False, store__in=stores)
            .select_related('customer', 'store', 'recorded_by').order_by('created_at'))


def ready(stores):
    return (Sales.objects.filter(stage=Sales.READY, is_cancelled=False, store__in=stores)
            .select_related('customer', 'store', 'recorded_by', 'approved_by').order_by('approved_at', 'created_at'))


def dispatched_today(stores):
    return (Sales.objects.filter(stage=Sales.DISPATCHED, is_cancelled=False, store__in=stores,
                                 dispatched_at__date=timezone.localdate())
            .select_related('customer', 'store', 'recorded_by', 'dispatched_by').order_by('-dispatched_at'))


def sees_all_sales(user):
    """On the board: the whole store's sales for those who work on them, else only one's own."""
    from app.services.restock import is_manager
    return is_manager(user) or can_take_payment(user) or can_dispatch(user)


def with_waiting_time(sales, since='created_at', now=None):
    """
    Each sale with how long it has waited (wait_text, e.g. "12 min") and how
    urgent that is (wait_level: ok under 5 minutes, warn under 15, late).
    """
    now = now or timezone.now()
    sales = list(sales)
    for sale in sales:
        start = getattr(sale, since) or sale.created_at
        minutes = max(0, int((now - start).total_seconds() // 60))
        sale.wait_minutes = minutes
        sale.wait_level = 'ok' if minutes < 5 else 'warn' if minutes < 15 else 'late'
        if minutes < 1:
            sale.wait_text = 'just now'
        elif minutes < 60:
            sale.wait_text = f'{minutes} min'
        else:
            sale.wait_text = f'{minutes // 60} h {minutes % 60} min'
    return sales


def payment_problem(sale, amount_paid, method):
    """Why this payment can't approve the sale (credit limits are checked by the view), else None."""
    if sale.is_cancelled:
        return f'Sale #{sale.receipt_no} is cancelled.'
    if sale.stage != Sales.AWAITING_PAYMENT:
        return f'Sale #{sale.receipt_no} is not awaiting payment.'
    if amount_paid < 0:
        return 'The amount paid cannot be negative.'
    if amount_paid > 0 and method is None:
        return 'Choose how the customer paid.'
    if not sale.customer_id and amount_paid < sale.total_amount:
        return (f'A walk-in customer must pay the full {sale.total_amount:,}. '
                'Only a named customer can leave a balance on their account.')
    return None


def take_payment(sale, user, amount_paid, amount_received, method):
    """Record what the cashier received and release the sale for dispatch."""
    from app.views.salehelp import sync_sale_finance
    with transaction.atomic():
        sale = Sales.objects.select_for_update().get(pk=sale.pk)
        problem = payment_problem(sale, amount_paid, method)
        if problem:
            raise ValueError(problem)
        sale.payment_method = method
        sale.stage = Sales.READY
        sale.approved_by = user
        sale.approved_at = timezone.now()
        sale.apply_payment(amount_paid, amount_received)     # saves; totals from the lines
        sync_sale_finance(sale)                              # Payment, ledger, cash flow
    _tell_seller(sale, user, 'approved', f'Sale #{sale.receipt_no} paid: ready to dispatch',
                 f'{user.get_full_name() or user.username} received {sale.amount_paid:,}'
                 + (f' ({sale.balance:,} on account)' if sale.balance else '') + '.')
    return sale


def reject(sale, user, reason):
    """Cancel a sale the customer did not pay for: its stock goes back."""
    if sale.stage != Sales.AWAITING_PAYMENT:
        raise ValueError(f'Sale #{sale.receipt_no} is not awaiting payment.')
    ok, message = sale.cancel_sale(user, f'Rejected at the cashier: {reason}')
    if not ok:
        raise ValueError(message)
    _tell_seller(sale, user, 'rejected', f'Sale #{sale.receipt_no} rejected at the cashier', reason)
    return sale


def dispatch(sale, user):
    """The items were handed over."""
    with transaction.atomic():
        sale = Sales.objects.select_for_update().get(pk=sale.pk)
        if sale.is_cancelled or sale.stage != Sales.READY:
            raise ValueError(f'Sale #{sale.receipt_no} is not ready to dispatch.')
        sale.stage = Sales.DISPATCHED
        sale.dispatched_by = user
        sale.dispatched_at = timezone.now()
        sale.save(update_fields=['stage', 'dispatched_by', 'dispatched_at', 'updated_at'])
    return sale


def _tell_seller(sale, actor, what, title, message):
    from app.models.notifications import Notification
    from app.services.notifications import notify
    notify([sale.recorded_by], Notification.SALE, f'sale-{sale.pk}-{what}', title, message,
           reverse('sales_detail', args=[sale.pk]))
