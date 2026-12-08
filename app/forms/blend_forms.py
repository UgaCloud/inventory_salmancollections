from django import forms
from django.forms import inlineformset_factory

from app.models.blends import BlendRecipe, BlendRecipeItem
from app.models.products import Product


class BlendRecipeForm(forms.ModelForm):
    class Meta:
        model = BlendRecipe
        fields = ('name', 'bottle', 'is_active')
        labels = {'is_active': 'Show on Record Sale'}

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields['bottle'].queryset = Product.objects.filter(blend_capacity__isnull=False).order_by('name')
        self.fields['bottle'].label_from_instance = lambda p: f'{p.name} ({p.blend_capacity})'
        self.fields['bottle'].help_text = 'Products with a blend capacity set (Products > Edit).'


class BlendRecipeItemForm(forms.ModelForm):
    class Meta:
        model = BlendRecipeItem
        fields = ('product', 'quantity')

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields['product'].queryset = (Product.objects.filter(blend_capacity__isnull=True, is_active=True)
                                           .order_by('name'))
        self.fields['product'].label_from_instance = lambda p: f'{p.name} ({p.brand})' if p.brand else p.name
        self.fields['product'].widget.attrs['class'] = 'form-select'
        self.fields['quantity'].widget.attrs.update({'min': 1, 'class': 'form-control'})


class BaseBlendRecipeItemFormSet(forms.BaseInlineFormSet):
    """At least one product, each once, one base unit, filling the bottle exactly."""

    def clean(self):
        super().clean()
        if any(form.errors for form in self.forms):
            return
        rows = [form.cleaned_data for form in self.forms
                if form.cleaned_data and not form.cleaned_data.get('DELETE') and form.cleaned_data.get('product')]
        if not rows:
            raise forms.ValidationError('Add at least one product to the blend.')
        products = [row['product'] for row in rows]
        if len({p.pk for p in products}) != len(products):
            raise forms.ValidationError('A product is in the blend twice. Put the whole amount on one row.')
        base_units = set()
        for product in products:
            unit = product.get_base_unit()
            if unit is None:
                raise forms.ValidationError(f'{product.name} has no base unit set up.')
            base_units.add(unit.pk)
        if len(base_units) > 1:
            raise forms.ValidationError('The products use different base units, so they cannot be measured into one bottle.')
        bottle = getattr(self.instance, 'bottle', None) if self.instance.bottle_id else None
        if bottle is not None and bottle.blend_capacity:
            total = sum(row['quantity'] or 0 for row in rows)
            if total != bottle.blend_capacity:
                raise forms.ValidationError(
                    f'The amounts add up to {total} but {bottle.name} holds {bottle.blend_capacity}. '
                    'A blend must fill the bottle exactly.')


BlendRecipeItemFormSet = inlineformset_factory(
    BlendRecipe, BlendRecipeItem, form=BlendRecipeItemForm, formset=BaseBlendRecipeItemFormSet,
    extra=0, can_delete=True)
