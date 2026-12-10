"""VAT on sales (app/services/vat.py): a new sale takes the current rate, every line keeps its VAT."""
from django.db.models.signals import pre_save
from django.dispatch import receiver

from app.services import vat


@receiver(pre_save, sender='app.Sales', dispatch_uid='vat-sale-rate')
def sale_rate(sender, instance, raw=False, **kwargs):
    if not raw and instance.pk is None and instance.vat_rate is None:
        instance.vat_rate = vat.current_rate()


@receiver(pre_save, sender='app.SalesItem', dispatch_uid='vat-sale-line')
def line_vat(sender, instance, raw=False, **kwargs):
    if not raw:
        instance.vat_amount = vat.line_vat(instance)
