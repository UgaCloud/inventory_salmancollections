from django.utils import timezone
from django import forms
from app.constants import BANK_MONEY_SOURCES
from app.models.finance import BankAccount, BankTransaction

class BankAccountForm(forms.ModelForm):
    class Meta:
        model = BankAccount
        fields = ['name', 'account_number', 'bank_name', 'opening_balance', 'is_active', 'note']

class BankTransactionForm(forms.ModelForm):
    # Asked every time: it decides whether a deposit / withdrawal moves cash
    # out of / into a store's till (see app/services/cash_flows.py)
    money_source = forms.ChoiceField(
        label='Money from / to',
        choices=[('', 'Select where the money came from or went to')] + BANK_MONEY_SOURCES,
        required=False,
        help_text="Deposits and withdrawals only. 'Till' moves cash between a store's till and the bank.")

    class Meta:
        model = BankTransaction
        fields = [
            'bank_account', 'store', 'date', 'transaction_type', 'money_source', 'account', 'amount',
            'reference', 'user', 'note',
        ]
        widgets = {'date': forms.DateInput(attrs={'type': 'date'}, format='%Y-%m-%d')}

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        if not self.instance.pk:
            self.initial.pop('money_source', None)
            self.fields['money_source'].initial = ''
        from django.db.models import Q
        from app.models.accounting import Account
        # Any account but the money accounts themselves and customer / supplier
        # balances (use the customer and supplier payment pages for those)
        self.fields['account'].queryset = (
            Account.objects.filter(is_active=True, payment_method__isnull=True, bank_account__isnull=True)
            .exclude(system_key__in=['receivables', 'payables', 'transfers_clearing', 'cash_unrecorded'])
            .order_by('code'))
        self.fields['account'].empty_label = 'Not sure yet (goes to Suspense)'
        # Transfers between accounts are recorded with Transfer Between Accounts
        if self.instance.pk and self.instance.transfer_peer_id:
            self.fields['transaction_type'].disabled = True
            self.fields['bank_account'].disabled = True
        # Defaults to today; fill it in to backdate a transaction
        self.fields['date'].required = False
        self.fields['date'].initial = timezone.localdate

    def clean_date(self):
        return self.cleaned_data.get('date') or timezone.localdate()

    def clean_amount(self):
        amount = self.cleaned_data.get('amount')
        if amount is not None and amount <= 0:
            raise forms.ValidationError('Enter the amount as a positive number; the type says which way it went.')
        return amount

    def clean(self):
        cleaned = super().clean()
        kind = cleaned.get('transaction_type')
        if kind in ('DEPOSIT', 'WITHDRAWAL'):
            if not cleaned.get('money_source'):
                self.add_error('money_source', 'Say whether this money came from / went to a store till, or from / out of the business.')
        else:
            cleaned['money_source'] = 'EXTERNAL'
        if kind not in ('PAYMENT', 'RECEIPT'):
            cleaned['account'] = None
        return cleaned


class BankTransferForm(forms.Form):
    """Money moved from one of the business's accounts to another (app/services/bank.py)."""
    from_account = forms.ModelChoiceField(queryset=BankAccount.objects.filter(is_active=True), label='From')
    to_account = forms.ModelChoiceField(queryset=BankAccount.objects.filter(is_active=True), label='To')
    amount = forms.DecimalField(max_digits=12, decimal_places=0, min_value=1)
    date = forms.DateField(required=False, widget=forms.DateInput(attrs={'type': 'date'}))
    store = forms.ModelChoiceField(queryset=None)
    reference = forms.CharField(max_length=100, required=False)
    note = forms.CharField(required=False, widget=forms.Textarea(attrs={'rows': 2}))

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        from app.models.products import StoreLocation
        self.fields['store'].queryset = StoreLocation.objects.order_by('name')
        self.fields['date'].initial = timezone.localdate

    def clean(self):
        cleaned = super().clean()
        if cleaned.get('from_account') and cleaned.get('from_account') == cleaned.get('to_account'):
            self.add_error('to_account', 'Choose a different account to move the money to.')
        cleaned['date'] = cleaned.get('date') or timezone.localdate()
        return cleaned
        
