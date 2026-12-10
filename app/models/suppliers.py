from django.db import models
from django.utils import timezone


class Supplier(models.Model):
    name = models.CharField(max_length=255, unique=True)
    supplier_code = models.CharField(max_length=50, unique=True, blank=True, null=True)
    email = models.EmailField(blank=True, null=True)
    phone = models.CharField(max_length=30, blank=True, null=True)
    address = models.TextField(blank=True, null=True)
    contact_person = models.CharField(max_length=100, blank=True, null=True)
    payment_terms = models.CharField(max_length=50, default='Net 30')
    is_active = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    notes = models.TextField(blank=True, null=True)

    class Meta:
        ordering = ['name']
        verbose_name = 'Supplier'
        verbose_name_plural = 'Suppliers'

    def __str__(self):
        return f"{self.name} ({self.supplier_code})"

    def save(self, *args, **kwargs):
        if not self.supplier_code:
            # Auto-generate supplier code
            prefix = 'SUP'
            last_supplier = Supplier.objects.filter(supplier_code__startswith=prefix).order_by('supplier_code').last()
            if last_supplier and last_supplier.supplier_code:
                try:
                    last_num = int(last_supplier.supplier_code.split('-')[1])
                    next_num = last_num + 1
                except (IndexError, ValueError):
                    next_num = 1
            else:
                next_num = 1
            self.supplier_code = f"{prefix}-{next_num:03d}"
        super().save(*args, **kwargs)


class SupplierPayment(models.Model):
    """
    Money paid to a supplier after the purchase was made (what was paid when
    the order was placed stays on PurchaseOrder.amount_paid). Split over the
    supplier's purchase orders by SupplierPaymentAllocation; any part not
    allocated is an advance (credit) with the supplier.
    See app/services/payables.py.
    """
    supplier = models.ForeignKey('app.Supplier', on_delete=models.CASCADE, related_name='payments')
    # The store whose till / account the money came from
    store = models.ForeignKey('app.StoreLocation', on_delete=models.SET_NULL, null=True, blank=True,
                              related_name='supplier_payments')
    date = models.DateField(default=timezone.localdate)
    amount = models.DecimalField(max_digits=14, decimal_places=2)
    payment_method = models.ForeignKey('app.PaymentMethod', on_delete=models.RESTRICT)
    reference = models.CharField(max_length=100, blank=True, default='')
    note = models.TextField(blank=True, default='')
    user = models.CharField(max_length=150, blank=True, default='')
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-date', '-id']

    def __str__(self):
        return f"{self.supplier.name} | {self.amount} | {self.date}"

    @property
    def allocated(self):
        return sum((a.amount for a in self.allocations.all()), 0)

    @property
    def unallocated(self):
        return self.amount - self.allocated


class SupplierPaymentAllocation(models.Model):
    payment = models.ForeignKey(SupplierPayment, on_delete=models.CASCADE, related_name='allocations')
    purchase_order = models.ForeignKey('app.PurchaseOrder', on_delete=models.CASCADE,
                                       related_name='supplier_allocations')
    amount = models.DecimalField(max_digits=14, decimal_places=2)

    def __str__(self):
        return f"{self.payment} -> PO-{self.purchase_order_id} | {self.amount}"
