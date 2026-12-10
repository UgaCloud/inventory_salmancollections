from django.shortcuts import render, get_object_or_404, redirect
from django.contrib import messages
from app.models.finance import BankAccount, BankTransaction, DailyCashSummary, CashFlow
from app.forms.finance_forms import BankAccountForm, BankTransactionForm
from app.selectors.finance_selectors import get_bank_accounts, get_bank_accounts_with_balance, get_bank_transactions, get_cashflows, get_cashflow_total
from app.models.products import StoreLocation
from app.constants import CASHFLOW_TYPES
from django.views.decorators.http import require_POST
from django.http import JsonResponse
from django.utils import timezone
from django.db.models import Q, Sum

# BankAccount Views

def bankaccount_list_view(request):
    accounts = list(get_bank_accounts_with_balance(active_only=True))
    for account in accounts:
        account.balance = (account.opening_balance or 0) + account.movement
    form = BankAccountForm()

    context = {
        'accounts': accounts,
        'total_balance': sum(a.balance for a in accounts),
        'form': form,
    }
    
    return render(request, 'finance/bankaccount_list.html', context)

def _form_errors(form):
    return '; '.join(f"{form.fields[f].label if f in form.fields else 'Error'}: {' '.join(errs)}"
                     if f != '__all__' else ' '.join(errs)
                     for f, errs in form.errors.items())


def add_bankaccount_view(request):
    if request.method == 'POST':
        form = BankAccountForm(request.POST)
        if form.is_valid():
            form.save()
            messages.success(request, 'Bank account added successfully.')
        else:
            messages.error(request, f'Bank account not saved. {_form_errors(form)}')
    return redirect('bankaccount_list')


def update_bankaccount_view(request, pk):
    account = get_object_or_404(BankAccount, pk=pk)
    if request.method == 'POST':
        form = BankAccountForm(request.POST, instance=account)
        if form.is_valid():
            form.save()
            messages.success(request, 'Bank account updated successfully.')
        else:
            messages.error(request, f'Bank account not updated. {_form_errors(form)}')
    return redirect('bankaccount_list')


@require_POST
def delete_bankaccount_view(request, pk):
    account = get_object_or_404(BankAccount, pk=pk)
    account.delete()
    messages.success(request, 'Bank account deleted successfully.')
    return redirect('bankaccount_list')

# BankTransaction Views

def banktransaction_list_view(request):
    from app.forms.finance_forms import BankTransferForm
    transactions = (get_bank_transactions()
                    .select_related('bank_account', 'store', 'account', 'reconciliation',
                                    'transfer_peer__bank_account', 'transfer_peer__reconciliation')
                    .order_by('-date', '-id'))
    form = BankTransactionForm()

    context = {
        'transactions': transactions,
        'form': form,
        'transfer_form': BankTransferForm(),
    }

    return render(request, 'finance/banktransaction_list.html', context)

def add_banktransaction_view(request):
    if request.method == 'POST':
        form = BankTransactionForm(request.POST)
        if form.is_valid():
            form.save()
            messages.success(request, 'Bank transaction added successfully.')
        else:
            messages.error(request, f'Bank transaction not saved. {_form_errors(form)}')
    return redirect('banktransaction_list')

def update_banktransaction_view(request, pk):
    from django.core.exceptions import ValidationError
    from django.db import transaction as db_transaction
    from app.services import bank
    tx = get_object_or_404(BankTransaction, pk=pk)
    if request.method == 'POST':
        try:
            bank.check_editable(tx)
        except ValidationError as e:
            messages.error(request, ' '.join(e.messages))
            return redirect('banktransaction_list')
        form = BankTransactionForm(request.POST, instance=tx)
        if form.is_valid():
            try:
                with db_transaction.atomic():
                    bank.sync_peer(form.save())
                messages.success(request, 'Bank transaction updated successfully.'
                                 + (' The other side of the transfer was updated too.' if tx.transfer_peer_id else ''))
            except ValidationError as e:
                messages.error(request, ' '.join(e.messages))
        else:
            messages.error(request, f'Bank transaction not updated. {_form_errors(form)}')
    return redirect('banktransaction_list')

@require_POST
def delete_banktransaction_view(request, pk):
    from django.core.exceptions import ValidationError
    from app.services import bank
    tx = get_object_or_404(BankTransaction, pk=pk)
    linked = tx.transfer_peer_id is not None
    try:
        bank.delete_transaction(tx)
    except ValidationError as e:
        messages.error(request, ' '.join(e.messages))
        return redirect('banktransaction_list')
    messages.success(request, 'Transfer deleted from both accounts.' if linked else 'Bank transaction deleted successfully.')
    return redirect('banktransaction_list')


@require_POST
def bank_transfer_view(request):
    from django.core.exceptions import ValidationError
    from app.forms.finance_forms import BankTransferForm
    from app.services import bank
    form = BankTransferForm(request.POST)
    if not form.is_valid():
        messages.error(request, f'Transfer not saved. {_form_errors(form)}')
        return redirect('banktransaction_list')
    d = form.cleaned_data
    try:
        bank.record_transfer(d['from_account'], d['to_account'], d['amount'], d['date'], d['store'],
                             user=request.user.username, reference=d['reference'], note=d['note'])
    except ValidationError as e:
        messages.error(request, ' '.join(e.messages))
        return redirect('banktransaction_list')
    messages.success(request, f"Moved {d['amount']:,.0f} from {d['from_account'].name} to {d['to_account'].name}.")
    return redirect('banktransaction_list')


def _day(value, default):
    from datetime import date
    try:
        return date.fromisoformat(value) if value else default
    except ValueError:
        return default


def bank_statement_view(request, pk):
    from app.services import bank
    account = get_object_or_404(BankAccount, pk=pk)
    today = timezone.localdate()
    start = _day(request.GET.get('start'), today.replace(day=1))
    end = _day(request.GET.get('end'), today)
    data = bank.statement(account, start, end)
    for r in data['rows']:
        r['description'] = bank.describe(r['tx'])
    if request.GET.get('export') in ('csv', 'excel', 'pdf'):
        from app.views.accounting_views import _export
        rows = [['Opening balance', f'{start:%d %b %Y}', '', '', '', round(data['opening'])]]
        rows += [[r['description'], f"{r['tx'].date:%d %b %Y}", r['tx'].reference or '',
                  round(r['money_in']) if r['money_in'] else '', round(r['money_out']) if r['money_out'] else '',
                  round(r['balance'])] for r in data['rows']]
        rows.append(['Closing balance', f'{end:%d %b %Y}', '', round(data['money_in']), round(data['money_out']),
                     round(data['closing'])])
        report = dict(title=f'Bank Statement: {account.name}', subtitle=f'{account} | {start:%d %b %Y} to {end:%d %b %Y}',
                      filename=f'bank-statement-{account.pk}-{start}-{end}', sheet='Statement', notes=[],
                      sections=[dict(title='Transactions', rows=rows, emphasis={'Opening balance', 'Closing balance'},
                                     columns=['Details', 'Date', 'Reference', 'Money in', 'Money out', 'Balance'])])
        return _export(request, report)
    params = request.GET.copy()
    params.pop('export', None)
    return render(request, 'finance/bank_statement.html', dict(data, query=params.urlencode(),
                                                                accounts=get_bank_accounts(active_only=False)))


def bank_reconcile_view(request, pk):
    from decimal import Decimal, InvalidOperation
    from django.core.exceptions import ValidationError
    from app.services import bank
    account = get_object_or_404(BankAccount, pk=pk)
    source = request.POST if request.method == 'POST' else request.GET
    statement_date = _day(source.get('statement_date'), None)
    try:
        statement_balance = Decimal(str(source.get('statement_balance', '')).replace(',', '')) \
            if source.get('statement_balance') not in (None, '') else None
    except InvalidOperation:
        statement_balance = None
        messages.error(request, 'Enter the statement balance as a number.')
    ticked = [int(i) for i in request.POST.getlist('tx') if i.isdigit()]

    if request.method == 'POST' and statement_date and statement_balance is not None:
        try:
            rec = bank.reconcile(account, statement_date, statement_balance, ticked, user=request.user.username)
        except ValidationError as e:
            messages.error(request, ' '.join(e.messages))
        else:
            messages.success(request, f'{account.name} reconciled to {rec.statement_date:%d %b %Y}: '
                                      f'{len(ticked)} transaction(s) ticked off.')
            return redirect('bank_reconcile', pk=account.pk)

    last = bank.last_reconciliation(account)
    context = {
        'account': account, 'last': last, 'start_balance': bank.reconciled_balance(account),
        'statement_date': statement_date, 'statement_balance': statement_balance,
        'open': list(bank.open_transactions(account, statement_date)) if statement_date else [],
        'ticked': set(ticked), 'book_balance': bank.balance(account),
        'history': account.reconciliations.all()[:12],
    }
    for tx in context['open']:
        tx.description = bank.describe(tx)
    return render(request, 'finance/bank_reconcile.html', context)


@require_POST
def bank_reconcile_undo_view(request, pk):
    from django.core.exceptions import ValidationError
    from app.models.finance import BankReconciliation
    from app.services import bank
    rec = get_object_or_404(BankReconciliation, pk=pk)
    try:
        bank.undo_reconciliation(rec)
    except ValidationError as e:
        messages.error(request, ' '.join(e.messages))
    else:
        messages.success(request, f'Reconciliation to {rec.statement_date:%d %b %Y} undone; its transactions are open again.')
    return redirect('bank_reconcile', pk=rec.bank_account_id)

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
        'float': as_int(summary.store.opening_float),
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

