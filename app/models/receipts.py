"""Every printed receipt and order slip (app/services/receipts.py)."""
from django.conf import settings
from django.db import models


class SalePrint(models.Model):
    RECEIPT, SLIP = 'receipt', 'slip'
    KIND_CHOICES = [(RECEIPT, 'Receipt'), (SLIP, 'Order slip')]

    sale = models.ForeignKey('app.Sales', on_delete=models.CASCADE, related_name='prints')
    kind = models.CharField(max_length=10, choices=KIND_CHOICES)
    printed_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True)
    printed_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['printed_at']
        indexes = [models.Index(fields=['sale', 'kind'])]

    def __str__(self):
        return f'{self.get_kind_display()} for {self.sale.receipt_no}'


__all__ = ['SalePrint']
