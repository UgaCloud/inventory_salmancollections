"""
Double-entry accounting: chart of accounts and the journal.

Journal entries are generated from the business records (sales, payments,
purchases, expenses, bank transactions, returns, stock adjustments,
opening stock) by app/services/accounting.py, the same way cash flow
entries are; only manual entries (source 'manual') are typed in.
"""
from django.db import models
from django.utils import timezone

__all__ = ['Account', 'JournalEntry', 'JournalLine', 'BooksLock', 'AuditLog']

ACCOUNT_TYPES = [
    ('ASSET', 'Asset'),
    ('LIABILITY', 'Liability'),
    ('EQUITY', 'Equity'),
    ('INCOME', 'Income'),
    ('EXPENSE', 'Expense'),
]
DEBIT_NORMAL = {'ASSET', 'EXPENSE'}

JOURNAL_SOURCES = [
    ('manual', 'Manual entry'),
    ('sale', 'Sale'),
    ('sale_cancel', 'Cancelled sale'),
    ('payment', 'Customer payment'),
    ('sales_return', 'Sales return'),
    ('purchase', 'Purchase order'),
    ('supplier_payment', 'Supplier payment'),
    ('expense', 'Expense'),
    ('bank', 'Bank transaction'),
    ('bank_opening', 'Bank opening balance'),
    ('stock_adjustment', 'Stock adjustment'),
    ('opening_stock', 'Opening stock'),
    ('till_float', 'Till opening float'),
    ('display_pour', 'Poured into display'),
]


class Account(models.Model):
    code = models.CharField(max_length=10, unique=True)
    name = models.CharField(max_length=120)
    type = models.CharField(max_length=10, choices=ACCOUNT_TYPES)
    description = models.CharField(max_length=255, blank=True, default='')
    is_active = models.BooleanField(default=True)
    # Accounts the system posts to: found by key, can't be deleted
    system_key = models.CharField(max_length=40, unique=True, null=True, blank=True)
    payment_method = models.OneToOneField('app.PaymentMethod', on_delete=models.SET_NULL, null=True, blank=True,
                                          related_name='ledger_account')
    bank_account = models.OneToOneField('app.BankAccount', on_delete=models.SET_NULL, null=True, blank=True,
                                        related_name='ledger_account')
    expense_category = models.OneToOneField('app.ExpenseCategory', on_delete=models.SET_NULL, null=True, blank=True,
                                            related_name='ledger_account')

    class Meta:
        ordering = ['code']
        db_table = 'app_ledger_account'

    def __str__(self):
        return f'{self.code} {self.name}'

    @property
    def debit_normal(self):
        return self.type in DEBIT_NORMAL

    @property
    def is_linked(self):
        return bool(self.system_key or self.payment_method_id or self.bank_account_id or self.expense_category_id)


class JournalEntry(models.Model):
    date = models.DateField(default=timezone.localdate, db_index=True)
    reference = models.CharField(max_length=100, blank=True, default='')
    description = models.CharField(max_length=255, blank=True, default='')
    source = models.CharField(max_length=20, choices=JOURNAL_SOURCES, default='manual', db_index=True)
    source_id = models.PositiveBigIntegerField(null=True, blank=True)
    store = models.ForeignKey('app.StoreLocation', on_delete=models.SET_NULL, null=True, blank=True)
    user = models.CharField(max_length=150, blank=True, default='')
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-date', '-id']
        db_table = 'app_journal_entry'
        indexes = [models.Index(fields=['source', 'source_id'])]

    def __str__(self):
        return f'{self.date} {self.reference or self.get_source_display()}'

    @property
    def is_manual(self):
        return self.source == 'manual'


class JournalLine(models.Model):
    entry = models.ForeignKey(JournalEntry, on_delete=models.CASCADE, related_name='lines')
    account = models.ForeignKey(Account, on_delete=models.PROTECT, related_name='lines')
    debit = models.DecimalField(max_digits=16, decimal_places=0, default=0)
    credit = models.DecimalField(max_digits=16, decimal_places=0, default=0)
    memo = models.CharField(max_length=255, blank=True, default='')
    # Who a receivable / payable line is with
    customer = models.ForeignKey('app.Customer', on_delete=models.SET_NULL, null=True, blank=True)
    supplier = models.ForeignKey('app.Supplier', on_delete=models.SET_NULL, null=True, blank=True)

    class Meta:
        ordering = ['id']
        db_table = 'app_journal_line'

    def __str__(self):
        return f'{self.account}: Dr {self.debit} Cr {self.credit}'


class BooksLock(models.Model):
    """The closing date: nothing dated on or before lock_date can be added, changed or deleted.
    One row (pk 1); see app/services/controls.py."""
    lock_date = models.DateField(null=True, blank=True)
    note = models.CharField(max_length=255, blank=True, default='')
    updated_by = models.CharField(max_length=150, blank=True, default='')
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = 'app_books_lock'

    def __str__(self):
        return f'Books closed up to {self.lock_date}' if self.lock_date else 'Books open'


class AuditLog(models.Model):
    """Who created, changed or deleted a money record, and what changed."""
    ACTIONS = [('create', 'Created'), ('update', 'Changed'), ('delete', 'Deleted')]
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)
    user = models.ForeignKey('auth.User', on_delete=models.SET_NULL, null=True, blank=True)
    username = models.CharField(max_length=150, blank=True, default='')
    action = models.CharField(max_length=10, choices=ACTIONS)
    model = models.CharField(max_length=40, db_index=True)
    object_id = models.CharField(max_length=40, db_index=True)
    object_repr = models.CharField(max_length=255, blank=True, default='')
    changes = models.JSONField(default=dict, blank=True)   # {field label: [old, new]}

    class Meta:
        ordering = ['-created_at', '-id']
        db_table = 'app_audit_log'
        indexes = [models.Index(fields=['model', 'object_id'])]

    def __str__(self):
        return f'{self.created_at:%Y-%m-%d %H:%M} {self.username} {self.action} {self.model} {self.object_repr}'
