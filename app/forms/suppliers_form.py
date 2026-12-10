from django.forms import ModelForm
from app.models.suppliers import Supplier

class SupplierForm(ModelForm):
    class Meta:
        model = Supplier
        fields = ("__all__")

from django import forms
from django.utils import timezone


class SupplierPaymentForm(forms.Form):
    supplier = forms.ModelChoiceField(queryset=Supplier.objects.none())
    purchase_order = forms.ModelChoiceField(
        queryset=None, required=False, empty_label='Oldest unpaid orders first',
        help_text='Leave on "oldest first" to pay off the oldest received orders.')
    date = forms.DateField(initial=timezone.localdate, widget=forms.DateInput(attrs={'type': 'date'}))
    amount = forms.DecimalField(max_digits=14, decimal_places=2, min_value=1)
    payment_method = forms.ModelChoiceField(queryset=None)
    store = forms.ModelChoiceField(queryset=None, help_text='The store whose till or account paid.')
    reference = forms.CharField(max_length=100, required=False)
    note = forms.CharField(required=False, widget=forms.Textarea(attrs={'rows': 2}))

    def __init__(self, *args, **kwargs):
        from app.models.finance import PaymentMethod
        from app.models.products import StoreLocation
        from app.models.transactions import PurchaseOrder
        super().__init__(*args, **kwargs)
        self.fields['supplier'].queryset = Supplier.objects.filter(is_active=True).order_by('name')
        self.fields['purchase_order'].queryset = PurchaseOrder.objects.filter(status='RECEIVED')
        self.fields['payment_method'].queryset = PaymentMethod.objects.filter(is_active=True).order_by('name')
        self.fields['store'].queryset = StoreLocation.objects.filter(is_active=True).order_by('name')

    def clean(self):
        cleaned = super().clean()
        order, supplier = cleaned.get('purchase_order'), cleaned.get('supplier')
        if order and supplier and order.supplier_id != supplier.pk:
            self.add_error('purchase_order', f'PO-{order.pk} is from {order.supplier.name}, not {supplier.name}.')
        return cleaned
