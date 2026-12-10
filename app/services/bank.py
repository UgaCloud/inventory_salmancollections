"""
Bank tools: statements, transfers between accounts, and reconciliation.

Transfers: moving money from one of the business's accounts to another is
one action that records a TRANSFER_OUT on the first and a TRANSFER_IN on
the second, linked by transfer_peer. Editing one keeps the other in step
(amount, date, store, reference, note); deleting one deletes both. In the
journal both go through "Bank transfers clearing", which nets to zero.

Reconciliation: staff enter the bank statement's date and closing balance
and tick the transactions that appear on it. It can be saved only when
    last reconciled balance + ticked transactions = statement balance
(the first time, the account's opening balance stands in for the last
reconciled balance). Ticked transactions are then locked: they can't be
edited or deleted until that reconciliation is undone (latest first).
"""
from decimal import Decimal

from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import Case, DecimalField, F, Sum, When
from django.db.models.functions import Coalesce
from django.db.models import Value

from app.selectors.finance_selectors import BANK_IN_TYPES

D0 = Decimal(0)

SIGNED = Case(When(transaction_type__in=BANK_IN_TYPES, then=F('amount')), default=-F('amount'),
              output_field=DecimalField(max_digits=14, decimal_places=0))


def _sum(qs):
    return Decimal(qs.aggregate(s=Coalesce(Sum(SIGNED), Value(0), output_field=DecimalField()))['s'] or 0)


def balance(account, before=None, as_of=None):
    """Opening balance + transactions (before a date, or up to and including one)."""
    qs = account.transactions.all()
    if before is not None:
        qs = qs.filter(date__lt=before)
    if as_of is not None:
        qs = qs.filter(date__lte=as_of)
    return Decimal(account.opening_balance or 0) + _sum(qs)


# ── Statement ────────────────────────────────────────────────────────────

def statement(account, start, end):
    """Opening balance on `start`, the period's transactions with a running balance, closing balance."""
    opening = balance(account, before=start)
    rows, running = [], opening
    money_in = money_out = D0
    for tx in (account.transactions.filter(date__gte=start, date__lte=end)
               .select_related('store', 'account', 'reconciliation', 'transfer_peer__bank_account')
               .order_by('date', 'id')):
        amount = tx.signed_amount
        running += amount
        if amount > 0:
            money_in += amount
        else:
            money_out -= amount
        rows.append(dict(tx=tx, money_in=amount if amount > 0 else None,
                         money_out=-amount if amount < 0 else None, balance=running))
    return {'account': account, 'start': start, 'end': end, 'opening': opening, 'rows': rows,
            'money_in': money_in, 'money_out': money_out, 'closing': running}


def describe(tx):
    """What a transaction was, in words (for statements)."""
    if tx.transfer_peer_id:
        other = tx.transfer_peer.bank_account
        return f'Transfer {"from" if tx.transaction_type == "TRANSFER_IN" else "to"} {other.name}'
    kind = tx.get_transaction_type_display()
    if tx.transaction_type in ('DEPOSIT', 'WITHDRAWAL'):
        if tx.money_source == 'TILL':
            return f'{kind} {"from" if tx.transaction_type == "DEPOSIT" else "to"} {tx.store.name} till'
        return f'{kind} ({"new money in" if tx.transaction_type == "DEPOSIT" else "taken out of the business"})'
    if tx.account_id:
        return f'{kind}: {tx.account.name}'
    return kind


# ── Transfers ────────────────────────────────────────────────────────────

@transaction.atomic
def record_transfer(from_account, to_account, amount, date, store, user='', reference='', note=''):
    from app.models.finance import BankTransaction
    if from_account == to_account:
        raise ValidationError('Choose two different accounts.')
    amount = Decimal(amount or 0)
    if amount <= 0:
        raise ValidationError('Enter an amount above 0.')
    common = dict(amount=amount, date=date, store=store, user=user, reference=reference or '', note=note or '')
    out = BankTransaction.objects.create(bank_account=from_account, transaction_type='TRANSFER_OUT', **common)
    into = BankTransaction.objects.create(bank_account=to_account, transaction_type='TRANSFER_IN', **common)
    BankTransaction.objects.filter(pk=out.pk).update(transfer_peer=into)
    BankTransaction.objects.filter(pk=into.pk).update(transfer_peer=out)
    out.transfer_peer, into.transfer_peer = into, out
    return out, into


def sync_peer(tx):
    """After editing one side of a transfer, copy the shared details to the other side."""
    peer = tx.transfer_peer
    if peer is None:
        return
    if peer.reconciliation_id:
        raise ValidationError(f'The other side of this transfer ({peer.bank_account.name}) is reconciled '
                              'and can no longer change.')
    for name in ('amount', 'date', 'store_id', 'reference', 'note'):
        setattr(peer, name, getattr(tx, name))
    peer.save()


def check_editable(tx):
    """Refuse changes to a reconciled transaction (or to a transfer whose other side is reconciled)."""
    if tx.reconciliation_id:
        raise ValidationError(f'This transaction was reconciled with the bank statement of '
                              f'{tx.reconciliation.statement_date:%d %b %Y}. Undo that reconciliation to change it.')
    if tx.transfer_peer_id and tx.transfer_peer.reconciliation_id:
        raise ValidationError('The other side of this transfer is reconciled. Undo that reconciliation to change it.')


@transaction.atomic
def delete_transaction(tx):
    check_editable(tx)
    peer = tx.transfer_peer
    tx.delete()
    if peer is not None:
        peer.delete()


# ── Reconciliation ───────────────────────────────────────────────────────

def last_reconciliation(account):
    return account.reconciliations.order_by('-statement_date', '-id').first()


def reconciled_balance(account):
    """The balance the bank has agreed to so far."""
    last = last_reconciliation(account)
    return Decimal(last.statement_balance) if last else Decimal(account.opening_balance or 0)


def open_transactions(account, up_to=None):
    qs = account.transactions.filter(reconciliation__isnull=True)
    if up_to is not None:
        qs = qs.filter(date__lte=up_to)
    return qs.select_related('store', 'account', 'transfer_peer__bank_account').order_by('date', 'id')


@transaction.atomic
def reconcile(account, statement_date, statement_balance, transaction_ids, user=''):
    from app.models.finance import BankReconciliation
    last = last_reconciliation(account)
    if last and statement_date <= last.statement_date:
        raise ValidationError(f'This account is already reconciled to {last.statement_date:%d %b %Y}: '
                              'use a later statement date.')
    candidates = open_transactions(account, statement_date)
    chosen = list(candidates.filter(pk__in=transaction_ids))
    if len(chosen) != len(set(transaction_ids)):
        raise ValidationError('Some ticked transactions are not open on this account up to the statement date.')
    cleared = reconciled_balance(account) + sum((tx.signed_amount for tx in chosen), D0)
    difference = Decimal(statement_balance) - cleared
    if difference:
        raise ValidationError(f'The ticked transactions leave a difference of {difference:,.0f} '
                              'with the statement balance. Tick or untick until it is 0.')
    rec = BankReconciliation.objects.create(bank_account=account, statement_date=statement_date,
                                            statement_balance=statement_balance, reconciled_by=str(user or ''))
    account.transactions.filter(pk__in=[tx.pk for tx in chosen]).update(reconciliation=rec)
    return rec


@transaction.atomic
def undo_reconciliation(rec):
    last = last_reconciliation(rec.bank_account)
    if last is None or last.pk != rec.pk:
        raise ValidationError('Only the latest reconciliation can be undone.')
    rec.transactions.update(reconciliation=None)
    rec.delete()
