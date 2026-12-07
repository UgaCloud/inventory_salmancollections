from django import forms
from app.models.expense import Expense, ExpenseCategory

class ExpenseCategoryForm(forms.ModelForm):
    class Meta:
        model = ExpenseCategory
        fields = ['name', 'description']

class ExpenseForm(forms.ModelForm):
    class Meta:
        model = Expense
        # related_cashflow is not editable: the expense signals create and
        # keep its own CashFlow entry (and delete it with the expense), so
        # pointing it at another entry would overwrite or delete that one.
        # 'user' (recorded by) is set by the view from the logged-in user
        fields = [
            'store', 'date', 'category', 'amount', 'payment_method', 'description', 'reference',
            'related_purchase', 'related_sale', 'attachment'
        ]
        widgets = {
            'date': forms.DateInput(attrs={'type': 'date'}, format='%Y-%m-%d'),
            'description': forms.Textarea(attrs={'rows': 2}),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields['payment_method'].required = True
        self.fields['date'].required = False   # left empty: today
        self.fields['payment_method'].help_text = 'Cash expenses come out of the store till (Daily Cash).'

    def clean_date(self):
        from django.utils import timezone
        day = self.cleaned_data.get('date') or self.instance.date or timezone.localdate()
        if day > timezone.localdate():
            raise forms.ValidationError('The date cannot be in the future.')
        return day

    def clean_amount(self):
        amount = self.cleaned_data.get('amount')
        if amount is not None and amount <= 0:
            raise forms.ValidationError('Amount must be greater than zero.')
        return amount
