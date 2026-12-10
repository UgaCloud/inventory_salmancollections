from django.forms import ModelForm
from django import forms
from app.models.customers import Customer, Payment

class CustomerForm(ModelForm):
    class Meta:
        model = Customer
        # Not balance: it is the ledger total, kept by the system
        fields = ('name', 'email', 'phone', 'address', 'company', 'credit_limit', 'is_active')


# Lightweight form for quick AJAX creation (only name)
class QuickCustomerForm(forms.ModelForm):
    class Meta:
        model = Customer
        fields = ('name',)
        widgets = {
            'name': forms.TextInput(attrs={'class': 'form-control', 'placeholder': 'Customer name', 'required': True}),
        }

class PaymentForm(ModelForm):
    class Meta:
        model = Payment
        fields = ['customer', 'amount', 'payment_method', 'store', 'reference', 'note']
        labels = {'store': 'Received at (store)'}
        help_texts = {'store': "The store whose till or account took the money; it's counted in that store's cash."}

        widgets = {
            'customer': forms.HiddenInput(),}

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields['store'].required = True

    def clean_amount(self):
        amount = self.cleaned_data.get('amount')
        if amount is not None and amount <= 0:
            raise forms.ValidationError('Enter an amount greater than 0.')
        return amount