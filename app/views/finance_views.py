from django.shortcuts import render, get_object_or_404, redirect
from django.contrib import messages
from app.models.finance import BankAccount, BankTransaction, DailyCashSummary, CashFlow
from app.forms.finance_forms import BankAccountForm, BankTransactionForm
from app.selectors.finance_selectors import get_bank_accounts, get_bank_transactions, get_cashflows, get_cashflow_total
from app.models.products import StoreLocation
from app.constants import CASHFLOW_TYPES
from django.views.decorators.http import require_POST
from django.http import JsonResponse
from django.utils import timezone
from django.db.models import Q, Sum

# BankAccount Views

def bankaccount_list_view(request):
    accounts = get_bank_accounts(active_only=True)
    form = BankAccountForm()

    context = {
        'accounts': accounts,
        'form': form,
    }
    
    return render(request, 'finance/bankaccount_list.html', context)

def add_bankaccount_view(request):
    if request.method == 'POST':
        form = BankAccountForm(request.POST)
        if form.is_valid():
            form.save()
            messages.success(request, 'Bank account added successfully.')
            
        return redirect(bankaccount_list_view)


def update_bankaccount_view(request, pk):
    account = get_object_or_404(BankAccount, pk=pk)
    
    if request.method == 'POST':
        form = BankAccountForm(request.POST, instance=account)
        
        if form.is_valid():
            form.save()
            messages.success(request, 'Bank account updated successfully.')
            return redirect('bankaccount_list')
    else:
        form = BankAccountForm(instance=account)
    
    return render(request, 'finance/bankaccount_form.html', {'form': form, 'account': account})

def delete_bankaccount_view(request, pk):
    account = get_object_or_404(BankAccount, pk=pk)
    
    if request.method == 'POST':
        account.delete()
        messages.success(request, 'Bank account deleted successfully.')
        return redirect('bankaccount_list')
    
    return render(request, 'finance/bankaccount_confirm_delete.html', {'account': account})

# BankTransaction Views

def banktransaction_list_view(request):
    transactions = get_bank_transactions()
    form = BankTransactionForm()

    context = {
        'transactions': transactions,
        'form': form,
    }
    
    return render(request, 'finance/banktransaction_list.html', context)

def add_banktransaction_view(request):
    if request.method == 'POST':
        form = BankTransactionForm(request.POST)
        if form.is_valid():
            form.save()
            messages.success(request, 'Bank transaction added successfully.')
            
        return redirect('banktransaction_list')

def update_banktransaction_view(request, pk):
    transaction = get_object_or_404(BankTransaction, pk=pk)
    if request.method == 'POST':
        form = BankTransactionForm(request.POST, instance=transaction)
        if form.is_valid():
            form.save()
            messages.success(request, 'Bank transaction updated successfully.')
            return redirect('banktransaction_list')
    else:
        form = BankTransactionForm(instance=transaction)
    return render(request, 'finance/banktransaction_form.html', {'form': form, 'transaction': transaction})

def delete_banktransaction_view(request, pk):
    transaction = get_object_or_404(BankTransaction, pk=pk)
    if request.method == 'POST':
        transaction.delete()
        messages.success(request, 'Bank transaction deleted successfully.')
        return redirect('banktransaction_list')
    return render(request, 'finance/banktransaction_confirm_delete.html', {'transaction': transaction})

# Cashflow Views

def cashflow_list_view(request):
    """Money actually received / paid (see app/services/cash_flows.py)."""
    from app.models.finance import PaymentMethod
    from app.models.products import StoreLocation

    store = request.GET.get('store')
    start_date = request.GET.get('start_date')
    end_date = request.GET.get('end_date')
    transaction_type = request.GET.get('transaction_type')
    method = request.GET.get('payment_method')

    cashflows = get_cashflows(
        store=store or None,
        start_date=start_date or None,
        end_date=end_date or None,
        transaction_type=transaction_type or None
    ).select_related('store', 'payment_method')
    if method:
        cashflows = cashflows.filter(payment_method_id=method)

    totals = cashflows.aggregate(money_in=Sum('amount', filter=Q(amount__gt=0)),
                                 money_out=Sum('amount', filter=Q(amount__lt=0)))
    money_in = totals['money_in'] or 0
    money_out = -(totals['money_out'] or 0)
    by_method = (cashflows.values('payment_method__name').annotate(net=Sum('amount'))
                 .order_by('payment_method__name'))
    context = {
        'cashflows': cashflows,
        'cashflow_types': CASHFLOW_TYPES,
        'stores': StoreLocation.objects.order_by('name'),
        'payment_methods': PaymentMethod.objects.order_by('name'),
        'selected_store': store,
        'selected_start_date': start_date,
        'selected_end_date': end_date,
        'selected_transaction_type': transaction_type,
        'selected_payment_method': method,
        'money_in': money_in,
        'money_out': money_out,
        'net': money_in - money_out,
        'by_method': by_method,
        'unassigned_count': cashflows.filter(store__isnull=True).count(),
    }
    return render(request, 'finance/cashflows.html', context)

def _admin_only(view):
    """Closing the day and the daily cash page are for admins only."""
    from functools import wraps
    from django.contrib.auth.decorators import login_required
    from django.http import HttpResponseForbidden
    from app.services.daily_cash import is_admin_user

    @login_required
    @wraps(view)
    def wrapped(request, *args, **kwargs):
        if not is_admin_user(request.user):
            if request.method == 'POST':
                return JsonResponse({'success': False, 'error': 'Only admins can close the day.'}, status=403)
            return HttpResponseForbidden('Only admins can view daily cash summaries.')
        return view(request, *args, **kwargs)
    return wrapped


def _summary_json(summary, figures):
    as_int = lambda v: int(v or 0)
    return {
        'store': summary.store.name,
        'date': summary.date.isoformat(),
        'opening': as_int(figures.opening),
        'cash_sales': as_int(figures.cash_sales),
        'customer_payments': as_int(figures.customer_payments),
        'refunds': as_int(figures.refunds),
        'expenses': as_int(figures.expenses),
        'purchases': as_int(figures.purchases),
        'from_bank': as_int(figures.from_bank),
        'to_bank': as_int(figures.to_bank),
        'expected': as_int(figures.expected),
        'counted': as_int(summary.closing_balance) if summary.cash_counted else None,
        'difference': as_int(summary.closing_balance - summary.calculated_balance) if summary.cash_counted else None,
        'unassigned_payments': [
            {'id': p.id, 'customer': str(p.customer), 'amount': as_int(p.amount)}
            for p in figures.unassigned_payments
        ],
    }


@require_POST
@_admin_only
def close_day_view(request):
    """
    Close one store's day: count the cash in the till against what the
    records say should be there (cash only). See app/services/daily_cash.py.
    """
    from decimal import Decimal, InvalidOperation
    from app.services.daily_cash import close_day

    store = StoreLocation.objects.filter(id=request.POST.get('store_id') or None).first()
    try:
        day = timezone.datetime.strptime(request.POST.get('date', ''), '%Y-%m-%d').date()
    except ValueError:
        day = None
    if not store or not day:
        return JsonResponse({'success': False, 'error': 'Choose a store and a date.'}, status=400)
    if day > timezone.localdate():
        return JsonResponse({'success': False, 'error': "You can't close a day that hasn't happened yet."}, status=400)
    try:
        counted = Decimal(str(request.POST.get('counted_cash', '')).replace(',', '').strip())
    except InvalidOperation:
        return JsonResponse({'success': False, 'error': 'Enter the cash counted in the till.'}, status=400)
    if counted < 0:
        return JsonResponse({'success': False, 'error': 'Counted cash cannot be negative.'}, status=400)

    existing = DailyCashSummary.objects.filter(store=store, date=day, cash_counted=True).first()
    if existing and request.POST.get('confirm_overwrite') != '1':
        return JsonResponse({
            'success': False,
            'needs_confirmation': True,
            'error': (f"{store.name} on {day:%d %b %Y} was already closed by {existing.closed_by or 'someone'} "
                      f"with UGX {int(existing.closing_balance):,} counted. Close it again to replace that count."),
        }, status=409)

    summary, figures = close_day(store, day, user=request.user, counted=counted,
                                 note=(request.POST.get('note') or '').strip())
    return JsonResponse({'success': True, 'summary': _summary_json(summary, figures)})


@_admin_only
def daily_cash_list_view(request):
    """Past daily cash summaries, newest first, with store and date filters."""
    from django.utils.dateparse import parse_date

    summaries = DailyCashSummary.objects.select_related('store').order_by('-date', 'store__name')
    store_id = request.GET.get('store', '')
    start = parse_date(request.GET.get('start_date') or '') if request.GET.get('start_date') else None
    end = parse_date(request.GET.get('end_date') or '') if request.GET.get('end_date') else None
    if store_id:
        summaries = summaries.filter(store_id=store_id)
    if start:
        summaries = summaries.filter(date__gte=start)
    if end:
        summaries = summaries.filter(date__lte=end)
    return render(request, 'finance/daily_cash.html', {
        'summaries': summaries,
        'stores': StoreLocation.objects.filter(is_active=True).order_by('name'),
        'selected_store': store_id,
        'selected_start_date': request.GET.get('start_date', ''),
        'selected_end_date': request.GET.get('end_date', ''),
    })

