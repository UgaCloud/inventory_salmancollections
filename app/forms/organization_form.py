from django.core.exceptions import ValidationError
from django.forms import ModelForm
from app.models.organization import *

class BranchForm(ModelForm):
    
    class Meta:
        model = Branch
        fields = ("__all__")

class OrganizationSettingForm(ModelForm):
    class Meta:
        model = OrganizationSetting
        fields = ("country","city", "address", "postal","website", "organization_name", "organization_motto", "mobile",
                  "office_phone_number1", "office_phone_number2", "organization_logo", "app_name",
                  "enable_blends", "vat_registered", "vat_rate", "tin")

    def clean_vat_rate(self):
        rate = self.cleaned_data.get('vat_rate')
        if rate is not None and not (0 <= rate < 100):
            raise ValidationError('Enter a rate from 0 to 99.99 percent.')
        return rate

    def clean(self):
        cleaned = super().clean()
        if cleaned.get('vat_registered') and not cleaned.get('vat_rate'):
            self.add_error('vat_rate', 'A VAT-registered business needs its VAT rate.')
        return cleaned