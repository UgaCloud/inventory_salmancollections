"""
Finance controls: the closing date (period lock) and the audit trail.

Closing date: once the books are closed up to a date (BooksLock), nothing
whose accounting falls on or before it can be added, changed or deleted.
Each money record has a rule (LOCK_RULES) naming the date it posts on and
the fields that change its accounting, so ordinary later activity still
works: paying an old invoice today, cancelling an old sale today (the
reversal posts today) or receiving an old order today.

Audit trail: creating, changing or deleting a money record writes an
AuditLog row with who did it and each field's old and new value.

Both run from pre_save / pre_delete / post_save signals
(app/signals/control_signals.py); FinanceControlsMiddleware records the
signed-in user for them and turns a PeriodLocked error into a message.
"""
import threading
from datetime import date, datetime
from decimal import Decimal

from django.core.exceptions import ValidationError
from django.utils import timezone

_local = threading.local()


def set_current_user(user):
    _local.user = user


def current_user():
    user = getattr(_local, 'user', None)
    return user if user is not None and getattr(user, 'is_authenticated', False) else None


# ── Closing date ─────────────────────────────────────────────────────────

class PeriodLocked(ValidationError):
    pass


def lock_date():
    from app.models.accounting import BooksLock
    return BooksLock.objects.filter(pk=1).values_list('lock_date', flat=True).first()


def set_lock_date(day, user='', note=''):
    from app.models.accounting import BooksLock
    lock, _ = BooksLock.objects.get_or_create(pk=1)
    lock.lock_date, lock.note, lock.updated_by = day, note, str(user or '')
    lock.save()
    return lock


def _day(value):
    if isinstance(value, datetime):
        return timezone.localtime(value).date() if timezone.is_aware(value) else value.date()
    return value


def check(day, what):
    """Raise PeriodLocked if `day` is on or before the closing date."""
    day = _day(day)
    if not day:
        return
    closed = lock_date()
    if closed and day <= closed:
        raise PeriodLocked(
            f'{what} is dated {day:%d %b %Y}, and the books are closed up to {closed:%d %b %Y}. '
            f'Record a correction in the open period instead, or ask an admin to move the closing date.')


def _changed(old, new, fields):
    return any(getattr(old, f) != getattr(new, f) for f in fields)


def _simple(date_attr, fields, what):
    """Locked when created, deleted, or when one of `fields` / the date changes, on the old or new date."""
    def rule(old, new):
        if old is None:
            check(getattr(new, date_attr), what(new))
        elif new is None:
            check(getattr(old, date_attr), what(old))
        elif _changed(old, new, fields + [date_attr]):
            check(getattr(old, date_attr), what(old))
            check(getattr(new, date_attr), what(new))
    return rule


def _sale_item(old, new):
    item = new or old
    if old is not None and new is not None and not _changed(old, new, ['quantity', 'sale_price', 'product_id',
                                                                          'unit_id']):
        return
    from app.models.transactions import Sales
    sale = Sales.objects.filter(pk=item.order_id).values('sale_date', 'receipt_no').first()
    if sale:
        check(sale['sale_date'], f"Sale {sale['receipt_no']}")


def _purchase(old, new):
    from app.services.accounting import receipt_date
    order = new or old
    what = f'Purchase order PO-{order.pk}'
    if old is None:
        check(new.purchase_date, what)
        return
    paid_fields = ['amount_paid', 'payment_method_id', 'supplier_id']
    if new is None or _changed(old, new, paid_fields):
        check(old.purchase_date, what)
    if old.status == 'RECEIVED' and (new is None or new.status != 'RECEIVED'
                                     or _changed(old, new, ['total_cost', 'supplier_id'])):
        check(receipt_date(old), f'{what} (goods received)')


def _bank_account(old, new):
    if old is None or (new is not None and old.opening_balance == new.opening_balance):
        return
    first = old.transactions.order_by('date').values_list('date', flat=True).first()
    check(first, f"{old}'s opening balance")


def _manual_entry(old, new):
    entry = new or old
    if entry.source != 'manual':
        return
    what = f'Journal entry {entry.reference or ""}'.strip()
    for e in (old, new):
        if e is not None:
            check(e.date, what)


LOCK_RULES = {
    'Sales': _simple('sale_date', ['total_amount', 'customer_id', 'payment_method_id', 'store_id'],
                     lambda o: f'Sale {o.receipt_no}'),
    'SalesItem': _sale_item,
    'Payment': _simple('payment_date', ['amount', 'customer_id', 'payment_method_id'],
                       lambda o: f'Payment {o.reference or o.pk}'),
    'SalesReturn': _simple('date', ['total', 'refund_amount', 'refund_method_id'],
                           lambda o: f'Sales return {o.reference}'),
    'PurchaseOrder': _purchase,
    'SupplierPayment': _simple('date', ['amount', 'supplier_id', 'payment_method_id'],
                               lambda o: f'Supplier payment {o.reference or o.pk}'),
    'Expense': _simple('date', ['amount', 'category_id', 'payment_method_id'],
                       lambda o: f'Expense {o.reference or o.pk}'),
    'BankTransaction': _simple('date', ['amount', 'transaction_type', 'bank_account_id', 'money_source'],
                               lambda o: f'Bank transaction {o.reference or o.pk}'),
    'BankAccount': _bank_account,
    'StockAdjustment': _simple('created_at', ['status', 'quantity_change', 'unit_cost', 'product_id'],
                               lambda o: f'Stock adjustment {o.reference or o.pk}'),
    'DisplayPour': _simple('date', ['bottles', 'product_id', 'store_id', 'unit_id'],
                           lambda o: f'Pour into display {o.pk}'),
    'JournalEntry': _manual_entry,
}


# ── Audit trail ──────────────────────────────────────────────────────────

AUDITED = {
    'Sales': 'Sale', 'Payment': 'Customer payment', 'SalesReturn': 'Sales return',
    'PurchaseOrder': 'Purchase order', 'SupplierPayment': 'Supplier payment', 'Expense': 'Expense',
    'BankTransaction': 'Bank transaction', 'BankAccount': 'Bank account', 'StockAdjustment': 'Stock adjustment',
    'PaymentMethod': 'Payment method', 'ExpenseCategory': 'Expense category', 'Account': 'Ledger account',
    'BooksLock': 'Closing date', 'JournalEntry': 'Journal entry', 'DisplayPour': 'Pour into display',
}


# Links the system fills in itself (cash flow rows, ledger rows): not changes anyone made
INTERNAL_LINKS = {'CashFlow', 'CustomerLedger', 'JournalEntry'}


def snapshot(obj):
    """{attname: value} of the fields worth comparing."""
    data = {}
    for f in obj._meta.concrete_fields:
        if f.primary_key or getattr(f, 'auto_now', False) or getattr(f, 'auto_now_add', False):
            continue
        if f.is_relation and f.related_model.__name__ in INTERNAL_LINKS:
            continue
        data[f.attname] = getattr(obj, f.attname)
    if obj.__class__.__name__ == 'JournalEntry' and obj.pk:
        data['lines'] = '; '.join(
            f"{l.account.code} {'Dr' if l.debit else 'Cr'} {l.debit or l.credit:,}"
            for l in obj.lines.select_related('account').order_by('id'))
    return data


def _plain(value):
    if isinstance(value, Decimal):
        return format(value.normalize(), 'f') if value == value.to_integral() else str(value)
    if isinstance(value, datetime):
        return timezone.localtime(value).strftime('%Y-%m-%d %H:%M') if timezone.is_aware(value) else str(value)
    if isinstance(value, date):
        return value.isoformat()
    if value is None or isinstance(value, (bool, str)):
        return value
    if isinstance(value, (int, float)):
        return str(value)
    return str(value)


def _render(model, attname, value):
    """A field value as people read it: related records by name."""
    if attname == 'lines':
        return value
    field = next((f for f in model._meta.concrete_fields if f.attname == attname), None)
    if field is not None and field.is_relation and value is not None:
        obj = field.related_model._base_manager.filter(pk=value).first()
        return str(obj) if obj is not None else f'#{value}'
    if field is not None and field.choices and value is not None:
        return dict(field.flatchoices).get(value, value)
    return _plain(value)


def _label(model, attname):
    if attname == 'lines':
        return 'Lines'
    field = next((f for f in model._meta.concrete_fields if f.attname == attname), None)
    return str(field.verbose_name).capitalize() if field is not None else attname


def diff(model, old, new):
    changes = {}
    for key in list(new) + [k for k in old if k not in new]:
        a, b = old.get(key), new.get(key)
        if a != b and not (a in (None, '') and b in (None, '')):
            changes[_label(model, key)] = [_render(model, key, a), _render(model, key, b)]
    return changes


def log(instance, action, changes):
    from app.models.accounting import AuditLog
    user = current_user()
    AuditLog.objects.create(
        user=user, username=user.get_username() if user else 'system', action=action,
        model=AUDITED.get(instance.__class__.__name__, instance.__class__.__name__),
        object_id=str(instance.pk), object_repr=str(instance)[:255], changes=changes)
