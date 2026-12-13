from django.core.exceptions import ValidationError
from django import forms
from django.forms import BooleanField, ModelForm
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

# ---- Settings page sections: each saves only its own fields ----

class CompanyProfileForm(ModelForm):
    class Meta:
        model = OrganizationSetting
        fields = ("organization_name", "organization_motto", "app_name", "organization_logo", "mobile",
                  "office_phone_number1", "office_phone_number2", "website", "address", "city", "postal", "country")
        labels = {"organization_name": "Business name", "organization_motto": "Motto", "app_name": "App name",
                  "organization_logo": "Logo", "office_phone_number1": "Office phone",
                  "office_phone_number2": "Other phone", "postal": "Postal address"}


class SalesSettingsForm(ModelForm):
    class Meta:
        model = OrganizationSetting
        fields = ("enable_blends", "sales_approval")


class TaxSettingsForm(ModelForm):
    class Meta:
        model = OrganizationSetting
        fields = ("vat_registered", "vat_rate", "tin")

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


class StockSettingsForm(ModelForm):
    apply_to_existing = BooleanField(
        required=False, label='Also set this level for products already stocked in stores',
        help_text='Replaces every store\'s current reorder level, including ones set by hand.')

    class Meta:
        model = OrganizationSetting
        fields = ("default_reorder_level", "sales_history_days", "reorder_cover_days")

    def clean(self):
        cleaned = super().clean()
        for name in ('sales_history_days', 'reorder_cover_days'):
            if not cleaned.get(name) and name not in self.errors:
                self.add_error(name, 'Enter a number of days (1 or more).')
        return cleaned


class NotificationSettingsForm(ModelForm):
    class Meta:
        model = OrganizationSetting
        fields = ("alert_low_stock", "alert_transfers", "alert_purchases", "alert_expiry", "alert_expiry_days",
                  "alert_customers", "alert_overdue_days", "alert_unpriced", "escalate_after_days", "notify_updates")

    def clean(self):
        cleaned = super().clean()
        for flag, days in (('alert_expiry', 'alert_expiry_days'), ('alert_customers', 'alert_overdue_days')):
            if cleaned.get(flag) and not cleaned.get(days):
                self.add_error(days, 'Enter a number of days (1 or more).')
        return cleaned


class ReceiptSettingsForm(ModelForm):
    class Meta:
        model = OrganizationSetting
        fields = ("receipt_paper", "receipt_show_logo", "receipt_auto_print", "order_slips", "receipt_footer")
        widgets = {"receipt_footer": forms.Textarea(attrs={"rows": 3})}


SETTINGS_SECTIONS = {
    # key: (tab label, form class, icon)
    'company': ('Company profile', CompanyProfileForm, 'ti-building'),
    'sales': ('Sales', SalesSettingsForm, 'ti-shopping-cart'),
    'receipts': ('Receipts', ReceiptSettingsForm, 'ti-printer'),
    'tax': ('Tax (VAT)', TaxSettingsForm, 'ti-receipt-tax'),
    'stock': ('Stock', StockSettingsForm, 'ti-packages'),
    'notifications': ('Notifications', NotificationSettingsForm, 'ti-bell'),
}
