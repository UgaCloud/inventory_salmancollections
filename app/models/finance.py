from django.db import models
from datetime import date, timedelta

from django.utils import timezone

from app.constants import BANK_MONEY_SOURCES, CASHFLOW_SOURCES, CASHFLOW_TYPES, TRANSACTION_TYPES

class CashFlow(models.Model):
    """
    Money actually received or paid, by any payment method (each entry is
    tagged with its method). See app/services/cash_flows.py for how each
    kind of entry is kept in step with its source record.
    """
    # Null for a customer payment that isn't allocated to any sale (its
    # store is unknown)
    store = models.ForeignKey('app.StoreLocation', on_delete=models.CASCADE, null=True, blank=True)
    # The day the money moved (the sale / payment / purchase date), not the
    # day the entry was written
    date = models.DateField(default=timezone.localdate)
    amount = models.DecimalField(max_digits=12, decimal_places=0)
    transaction_type = models.CharField(max_length=20, choices=CASHFLOW_TYPES)
    reference = models.CharField(max_length=100, blank=True, null=True)
    user = models.CharField(max_length=50)
    note = models.TextField(blank=True, null=True)
    payment_method = models.ForeignKey('app.PaymentMethod', on_delete=models.SET_NULL, null=True, blank=True)
    # The record this entry was generated from; entries are rewritten when
    # it changes and deleted with it
    source = models.CharField(max_length=20, choices=CASHFLOW_SOURCES, blank=True, default='')
    source_id = models.PositiveIntegerField(null=True, blank=True)

    class Meta:
        indexes = [models.Index(fields=['source', 'source_id'])]
        ordering = ['-date', '-id']

    @property
    def is_inflow(self):
        return self.amount > 0

    @property
    def is_outflow(self):
        return self.amount < 0

    @property
    def abs_amount(self):
        return abs(self.amount)

    def __str__(self):
        return f"CashFlow: {self.get_transaction_type_display()} {self.amount} on {self.date} ({self.store})"

class DailyCashSummary(models.Model):
    store = models.ForeignKey('app.StoreLocation', on_delete=models.CASCADE)
    date = models.DateField()
    opening_balance = models.DecimalField(max_digits=12, decimal_places=0)
    closing_balance = models.DecimalField(max_digits=12, decimal_places=0)
    calculated_balance = models.DecimalField(max_digits=12, decimal_places=0)
    note = models.TextField(blank=True, null=True)
    # Cash only (payment method "Cash"); see app/services/daily_cash.py
    cash_in = models.DecimalField(max_digits=12, decimal_places=0, default=0)
    cash_out = models.DecimalField(max_digits=12, decimal_places=0, default=0)
    # True when an admin counted the till: closing_balance is then the counted
    # cash. False for automatic summaries: closing_balance = calculated_balance.
    cash_counted = models.BooleanField(default=False)
    closed_by = models.CharField(max_length=150, blank=True, default='')
    closed_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        unique_together = ("store", "date")

    @property
    def net_flow(self):
        return self.closing_balance - self.opening_balance

    @property
    def discrepancy(self):
        return self.closing_balance - self.calculated_balance

    def __str__(self):
        return f"DailyCashSummary: {self.store} {self.date} | Opening: {self.opening_balance} | Closing: {self.closing_balance}"

class BankAccount(models.Model):
    name = models.CharField(max_length=100)
    account_number = models.CharField(max_length=50, unique=True)
    bank_name = models.CharField(max_length=100)
    opening_balance = models.DecimalField(max_digits=12, decimal_places=0,  default=0)
    is_active = models.BooleanField(default=True)
    note = models.TextField(blank=True, null=True)

    def __str__(self):
        return f"{self.bank_name} - {self.account_number} ({self.name})"

class BankTransaction(models.Model):
    bank_account = models.ForeignKey(BankAccount, on_delete=models.CASCADE, related_name='transactions')
    store = models.ForeignKey('app.StoreLocation', on_delete=models.CASCADE)
    # The day the money moved (defaults to today; can be backdated)
    date = models.DateField(default=timezone.localdate)
    amount = models.DecimalField(max_digits=12, decimal_places=0)
    transaction_type = models.CharField(max_length=20, choices=TRANSACTION_TYPES)
    # Deposits / withdrawals: moved from / to a store's till (cash), or new
    # money in / money taken out of the business
    money_source = models.CharField(max_length=10, choices=BANK_MONEY_SOURCES, default='EXTERNAL',
                                    help_text='Where the money came from (deposit) or went to (withdrawal)')
    reference = models.CharField(max_length=100, blank=True, null=True)
    user = models.CharField(max_length=50)
    note = models.TextField(blank=True, null=True)
    related_cashflow = models.ForeignKey('CashFlow', on_delete=models.SET_NULL, null=True, blank=True, related_name='bank_transactions')
    # Payments and receipts: what the money was for (the journal posts the
    # other side here; without it, to Suspense)
    account = models.ForeignKey('app.Account', on_delete=models.PROTECT, null=True, blank=True,
                                related_name='bank_transactions', verbose_name='What it was for',
                                help_text='Payments and receipts only: the account it belongs to, e.g. VAT payable, '
                                          'an expense, a loan.')
    # A transfer between two of the business's accounts is recorded as a
    # TRANSFER_OUT and a TRANSFER_IN pointing at each other (app/services/bank.py)
    transfer_peer = models.OneToOneField('self', on_delete=models.SET_NULL, null=True, blank=True,
                                         related_name='+', editable=False)
    # Set when the transaction is ticked off against a bank statement
    reconciliation = models.ForeignKey('app.BankReconciliation', on_delete=models.SET_NULL, null=True, blank=True,
                                       related_name='transactions', editable=False)

    @property
    def is_inflow(self):
        return self.amount > 0

    @property
    def is_outflow(self):
        return self.amount < 0

    @property
    def abs_amount(self):
        return abs(self.amount)

    @property
    def signed_amount(self):
        """+ money into the account, - money out (amounts are stored positive)."""
        from app.selectors.finance_selectors import BANK_IN_TYPES
        return self.amount if self.transaction_type in BANK_IN_TYPES else -self.amount

    def __str__(self):
        return f"{self.get_transaction_type_display()} {self.amount} on {self.date} ({self.bank_account})"


class BankReconciliation(models.Model):
    """A bank statement agreed with the books: its closing balance on statement_date
    equals the account's opening balance plus every transaction ticked off so far."""
    bank_account = models.ForeignKey(BankAccount, on_delete=models.CASCADE, related_name='reconciliations')
    statement_date = models.DateField()
    statement_balance = models.DecimalField(max_digits=14, decimal_places=0)
    reconciled_by = models.CharField(max_length=150, blank=True, default='')
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-statement_date', '-id']

    def __str__(self):
        return f'{self.bank_account} reconciled to {self.statement_date}'

class PaymentMethod(models.Model):
    name = models.CharField(max_length=50, unique=True)
    description = models.TextField(blank=True, null=True)
    is_active = models.BooleanField(default=True)
    is_default = models.BooleanField(default=False)

    def __str__(self):
        return self.name


