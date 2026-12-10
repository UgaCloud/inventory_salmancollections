from app.models.finance import CashFlow, DailyCashSummary, BankAccount, BankTransaction
from app.models.transactions import PurchaseOrder, Sales
from app.models.expense import Expense
from django.db.models import Sum, Q
from datetime import date

def get_cashflows(store=None, start_date=None, end_date=None, transaction_type=None):
    qs = CashFlow.objects.all()
    if store:
        qs = qs.filter(store=store)
    if start_date:
        qs = qs.filter(date__gte=start_date)
    if end_date:
        qs = qs.filter(date__lte=end_date)
    if transaction_type:
        qs = qs.filter(transaction_type=transaction_type)
    return qs

def get_cashflow_total(store=None, start_date=None, end_date=None, transaction_type=None):
    qs = get_cashflows(store, start_date, end_date, transaction_type)
    return qs.aggregate(total=Sum('amount'))['total'] or 0

def get_daily_cash_summaries(store=None, start_date=None, end_date=None):
    qs = DailyCashSummary.objects.all()
    if store:
        qs = qs.filter(store=store)
    if start_date:
        qs = qs.filter(date__gte=start_date)
    if end_date:
        qs = qs.filter(date__lte=end_date)
    return qs

def get_bank_accounts(active_only=True):
    qs = BankAccount.objects.all()
    if active_only:
        qs = qs.filter(is_active=True)
    return qs

def get_bank_account(account_id):
    return BankAccount.objects.get(id=account_id)

def get_bank_transactions(bank_account=None, store=None, start_date=None, end_date=None, transaction_type=None):
    qs = BankTransaction.objects.all()
    if bank_account:
        qs = qs.filter(bank_account=bank_account)
    if store:
        qs = qs.filter(store=store)
    if start_date:
        qs = qs.filter(date__gte=start_date)
    if end_date:
        qs = qs.filter(date__lte=end_date)
    if transaction_type:
        qs = qs.filter(transaction_type=transaction_type)
    return qs

def get_bank_transaction(transaction_id):
    return BankTransaction.objects.get(id=transaction_id)

# Bank transaction amounts are stored positive; the type says which way the
# money went (same split as app/services/cash_flows.py).
BANK_IN_TYPES = ('DEPOSIT', 'TRANSFER_IN', 'RECEIPT', 'INTEREST')


def _bank_movement():
    """Sum expression: money into the account minus money out of it."""
    from django.db.models import Case, DecimalField, F, Value, When
    return Sum(Case(When(transactions__transaction_type__in=BANK_IN_TYPES, then=F('transactions__amount')),
                    default=-F('transactions__amount'), output_field=DecimalField(max_digits=14, decimal_places=0)))


def get_bank_accounts_with_balance(active_only=True):
    """Bank accounts with .balance = opening balance + money in - money out."""
    from django.db.models import DecimalField, Value
    from django.db.models.functions import Coalesce
    return get_bank_accounts(active_only).annotate(
        movement=Coalesce(_bank_movement(), Value(0), output_field=DecimalField(max_digits=14, decimal_places=0)),
    ).order_by('name')


def get_bank_balance(bank_account):
    ins = bank_account.transactions.filter(transaction_type__in=BANK_IN_TYPES).aggregate(t=Sum('amount'))['t'] or 0
    outs = bank_account.transactions.exclude(transaction_type__in=BANK_IN_TYPES).aggregate(t=Sum('amount'))['t'] or 0
    return (bank_account.opening_balance or 0) + ins - outs

def get_cashflow_for_bank_transaction(bank_transaction):
    return bank_transaction.related_cashflow