"""
Daily cash summary ("close the day") for one store: CASH ONLY.

The figures are the store's cash flow entries in the "Cash" payment method
for the day (see app/services/cash_flows.py for how each entry is made):

  cash in   + what was paid in cash at sales made on the day
            + customers' later cash payments (credited to the store of the
              sale(s) they paid off)
            + cash withdrawn from the bank into the till
  cash out  - refunds of cash sales cancelled on the day
            - cash expenses
            - cash paid to suppliers on purchase orders
            - cash taken from the till to the bank

A later customer payment that isn't allocated to any sale can't be placed in a
store; it is reported as "unassigned" and left out.

opening  = closing of the store's latest earlier summary (the store's till
           opening float if there is none)
expected = opening + cash in - cash out
closing  = counted cash when an admin counted it, else expected
"""
from dataclasses import dataclass, field
from decimal import Decimal

from django.db import transaction
from django.utils import timezone


def is_admin_user(user):
    """Superusers, or users holding a role marked as superuser (the Admin role)."""
    if not (user and user.is_authenticated):
        return False
    if user.is_superuser:
        return True
    profile = getattr(user, 'profile', None)
    if profile is None:
        return False
    roles = list(profile.roles.all()) if hasattr(profile, 'roles') else []
    if getattr(profile, 'role', None):
        roles.append(profile.role)
    return any(r.is_superuser or r.name.strip().lower() == 'admin' for r in roles)


@dataclass
class DayCash:
    store: object
    day: object
    opening: Decimal = Decimal(0)
    cash_sales: Decimal = Decimal(0)
    customer_payments: Decimal = Decimal(0)
    refunds: Decimal = Decimal(0)
    expenses: Decimal = Decimal(0)
    purchases: Decimal = Decimal(0)
    from_bank: Decimal = Decimal(0)
    to_bank: Decimal = Decimal(0)
    unassigned_payments: list = field(default_factory=list)

    @property
    def cash_in(self):
        return self.cash_sales + self.customer_payments + self.from_bank

    @property
    def cash_out(self):
        return self.refunds + self.expenses + self.purchases + self.to_bank

    @property
    def expected(self):
        return self.opening + self.cash_in - self.cash_out


def opening_balance(store, day):
    from app.models.finance import DailyCashSummary
    prev = DailyCashSummary.objects.filter(store=store, date__lt=day).order_by('-date').first()
    return Decimal(prev.closing_balance) if prev else Decimal(store.opening_float or 0)


def _cash_entries():
    from app.models.finance import CashFlow
    return CashFlow.objects.filter(payment_method__name__iexact='cash')


def compute_day(store, day):
    """Cash movements for one store and day (does not save anything)."""
    from app.models.customers import Payment

    result = DayCash(store=store, day=day, opening=opening_balance(store, day))
    for entry in _cash_entries().filter(store=store, date=day):
        amount = Decimal(entry.amount)
        if entry.source == 'sale':
            result.cash_sales += amount
        elif entry.source == 'payment':
            result.customer_payments += amount
        elif entry.source == 'bank':
            if amount > 0:
                result.from_bank += amount
            else:
                result.to_bank -= amount
        elif entry.source == 'sale_cancel':
            result.refunds -= amount
        elif entry.source == 'purchase':
            result.purchases -= amount
        elif amount < 0:  # expenses (and anything else paid out)
            result.expenses -= amount
        else:
            result.cash_sales += amount

    unassigned = _cash_entries().filter(store__isnull=True, source='payment', date=day)
    result.unassigned_payments = list(Payment.objects.filter(
        pk__in=unassigned.values('source_id')).select_related('customer'))
    return result


def _apply(summary, figures, counted=None):
    summary.opening_balance = figures.opening
    summary.cash_in = figures.cash_in
    summary.cash_out = figures.cash_out
    summary.calculated_balance = figures.expected
    if counted is not None:
        summary.cash_counted = True
        summary.closing_balance = counted
    elif not summary.cash_counted:
        summary.closing_balance = figures.expected


def roll_forward(store, after_day):
    """Recompute the opening (and expected) figures of later summaries."""
    from app.models.finance import DailyCashSummary
    for summary in DailyCashSummary.objects.filter(store=store, date__gt=after_day).order_by('date'):
        _apply(summary, compute_day(store, summary.date))
        summary.save()


@transaction.atomic
def close_day(store, day, user=None, counted=None, note=''):
    """
    Create or update the store's summary for `day`, then carry the new closing
    balance forward. `counted` is the cash counted in the till (None for the
    automatic nightly summary, which never overwrites a counted day).
    Returns (summary, figures).
    """
    from app.models.finance import DailyCashSummary

    figures = compute_day(store, day)
    summary = DailyCashSummary.objects.select_for_update().filter(store=store, date=day).first()
    if summary is None:
        summary = DailyCashSummary(store=store, date=day)
    _apply(summary, figures, counted=None if counted is None else Decimal(counted))
    if counted is not None or summary.pk is None:
        summary.closed_by = str(user) if user else 'system'
        summary.closed_at = timezone.now()
    if note or counted is not None:
        summary.note = note
    summary.save()
    roll_forward(store, day)
    return summary, figures
