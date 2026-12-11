from django import forms
from django.forms import ModelForm, HiddenInput, Select, Textarea
from app.models.products import Product, Category, UnitOfMeasure, ProductUnitPrice, Inventory, StoreLocation

class UnitOfMeasureForm(ModelForm):
    class Meta:
        model = UnitOfMeasure
        fields = ("__all__")

class ProductForm(ModelForm):
    class Meta:
        model = Product
        fields = ("__all__")

        widgets = {
            'category': Select(attrs={
                'class': 'select2',
                'style': 'width:100%'
            }),
            'description': Textarea(attrs={'rows': 3}),
        }

    def clean(self):
        cleaned = super().clean()
        if 'blend_capacity' in self.fields:
            capacity, price = cleaned.get('blend_capacity'), cleaned.get('blend_price')
            if capacity and price is None:
                self.add_error('blend_price', 'A blend bottle needs the price of a full blend.')
            wholesale = cleaned.get('blend_wholesale_price')
            if (price is not None or wholesale is not None) and not capacity:
                self.add_error('blend_capacity', 'Set how much the bottle holds, or clear the blend prices.')
            if wholesale is not None and price is None and capacity:
                self.add_error('blend_price', 'Set the Retail blend price too.')
        return cleaned

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        from app.models.organization import OrganizationSetting
        if not OrganizationSetting.load().enable_blends:
            # Blends off: leave the fields out (and a bottle's settings untouched on save)
            del self.fields['blend_capacity']
            del self.fields['blend_price']
            del self.fields['blend_wholesale_price']
        if not OrganizationSetting.load().vat_registered:
            del self.fields['vat_exempt']
        from app.models.products import CompatibilityValue
        from app.services.compatibility import grouped
        values = list(CompatibilityValue.objects.select_related('type'))
        if not values:
            # Feature not set up: leave the field out (and the product's
            # compatibility untouched on save)
            del self.fields['compatible_with']
            return
        field = self.fields['compatible_with']
        field.widget.attrs.update({'class': 'select2 compat-select', 'style': 'width:100%',
                                   'data-placeholder': 'Search vehicles, sizes, models...'})
        field.help_text = 'What this product fits. Set up the list under Inventory > Compatibility.'
        # Grouped by type in the dropdown
        field.widget.choices = [(type_name, [(v.pk, v.name) for v in group]) for type_name, group in grouped(values)]

class CategoryForm(ModelForm):
    class Meta:
        model = Category
        fields = ("__all__")

class ProductUnitPriceForm(ModelForm):
    class Meta:
        model = ProductUnitPrice
        fields = ("__all__")

        
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields['product'].queryset = Product.objects.filter(is_active=True)
        self.fields['product'].widget=HiddenInput()

class InventoryForm(ModelForm):
    class Meta:
        model = Inventory
        fields = ("__all__")

class StoreLocationForm(ModelForm):
    class Meta:
        model = StoreLocation
        fields = ("__all__")


class ProductPricingForm(forms.Form):
    """
    Prices entered with a new product on the Add Product form, so it can be
    sold and bought straight away: the base unit with its Retail (and
    optional Wholesale) price, and optionally one bigger unit (box, carton,
    500 ml bottle) with how many base units it holds and its prices.
    """
    base_unit = forms.ModelChoiceField(
        queryset=UnitOfMeasure.objects.order_by('name'), label='Base unit',
        help_text='The smallest unit stock is counted in, e.g. Piece or ml.')
    retail_price = forms.IntegerField(min_value=0, label='Retail price', help_text='Per base unit.')
    wholesale_price = forms.IntegerField(min_value=0, required=False, label='Wholesale price',
                                         help_text='Optional.')
    bulk_unit = forms.ModelChoiceField(queryset=UnitOfMeasure.objects.order_by('name'), required=False,
                                       label='Bigger unit', help_text='Optional, e.g. Carton or Bottle 500 ml.')
    bulk_factor = forms.IntegerField(min_value=2, required=False, label='Holds',
                                     help_text='Base units in one bigger unit, e.g. 24.')
    bulk_retail_price = forms.IntegerField(min_value=0, required=False, label='Retail price')
    bulk_wholesale_price = forms.IntegerField(min_value=0, required=False, label='Wholesale price')

    BULK = ('bulk_unit', 'bulk_factor', 'bulk_retail_price', 'bulk_wholesale_price')

    def clean(self):
        cleaned = super().clean()
        if any(cleaned.get(name) not in (None, '') for name in self.BULK):
            for name, message in (('bulk_unit', 'Choose the bigger unit.'),
                                  ('bulk_factor', 'Enter how many base units it holds (2 or more).'),
                                  ('bulk_retail_price', 'Enter its Retail price.')):
                if cleaned.get(name) in (None, '') and name not in self.errors:
                    self.add_error(name, message)
            if cleaned.get('bulk_unit') and cleaned.get('bulk_unit') == cleaned.get('base_unit'):
                self.add_error('bulk_unit', 'Choose a different unit from the base unit.')
        return cleaned

    def save(self, product):
        """Create the product's price rows (inside the caller's transaction)."""
        from app.services.pricing import set_unit_prices
        data = self.cleaned_data
        set_unit_prices(product, data['base_unit'], data['retail_price'], data.get('wholesale_price'),
                        conversion_factor=1)
        if data.get('bulk_unit'):
            set_unit_prices(product, data['bulk_unit'], data['bulk_retail_price'],
                            data.get('bulk_wholesale_price'), conversion_factor=data['bulk_factor'])
