from django.db import models
from django.db import transaction, IntegrityError
from datetime import date, timedelta
import re
from django.db.models import F, Sum
from decimal import Decimal
from django.core.exceptions import ValidationError
from django.utils import timezone
from django.contrib.auth.models import User

from app.constants import PURCHASE_ORDER_OPTIONS, SALE_ORDER_OPTIONS, STOCK_MOVEMENT_OPTIONS
from app.models.products import *
from app.utils.utils import *


class PurchaseOrder(models.Model):
    supplier = models.ForeignKey("app.Supplier", on_delete=models.CASCADE)
    store = models.ForeignKey("app.StoreLocation", on_delete=models.CASCADE)
    purchase_date = models.DateField(auto_now_add=True)
    expected_date = models.DateField(null=True, blank=True)
    status = models.CharField(max_length=20, choices=PURCHASE_ORDER_OPTIONS)
    recorded_by = models.CharField(max_length=50)
    note = models.TextField(blank=True, null=True)  
    total_cost = models.DecimalField(max_digits=16, decimal_places=2, default=0)  
    # Input VAT on the supplier's invoice, on top of the item costs (which are
    # entered without VAT); included in total_cost, which is what is owed
    vat_amount = models.DecimalField(max_digits=16, decimal_places=2, default=0, verbose_name='VAT')
    # What was paid to the supplier for this order, and how (cash flow
    # records only what was paid; see app/services/cash_flows.py)
    amount_paid = models.DecimalField(max_digits=16, decimal_places=2, default=0)
    payment_method = models.ForeignKey("app.PaymentMethod", on_delete=models.SET_NULL, null=True, blank=True,
                                       related_name='purchase_orders')
    # True while this order's lines are in inventory. Set when the order is
    # marked RECEIVED, cleared when it goes back to PENDING (item 13).
    stock_received = models.BooleanField(default=False, editable=False)

    def __str__(self):
        return f"PO-{self.id} ({self.supplier.name})"

    def consumed_lines(self):
        """Lines whose received stock has partly been sold/moved already."""
        consumed = []
        for item in self.items.all():
            left = item.inventorybatch_set.aggregate(n=models.Sum('remaining_quantity'))['n'] or 0
            if left < (item.base_quantity or 0):
                consumed.append(item)
        return consumed

    def apply_stock_status(self):
        """
        Bring inventory in line with the status: RECEIVED -> this order's
        stock is in inventory (added once); PENDING -> it is not. Raises
        ValidationError if un-receiving stock that has already been used.
        """
        from django.core.exceptions import ValidationError
        from app.signals.stock_signals import (add_purchased_stock, remove_purchased_stock,
                                               purchase_line_base_quantity)

        want = self.status == 'RECEIVED'
        if want == self.stock_received:
            return
        if want:
            for item in self.items.select_related('product', 'unit'):
                add_purchased_stock(item, purchase_line_base_quantity(item), 'Purchase Order received')
        else:
            used = self.consumed_lines()
            if used:
                raise ValidationError(
                    "Can't move this order back to Pending: stock from "
                    + ", ".join(item.product.name for item in used)
                    + " has already been sold or transferred.")
            for item in self.items.select_related('product', 'unit'):
                remove_purchased_stock(item.pk, item.product, self, purchase_line_base_quantity(item),
                                       'Purchase Order set back to Pending')
        self.stock_received = want
        self.save(update_fields=['stock_received'])
    
    @property
    def total_items(self):
        """Total items IN BASE UNITS"""
        return sum(item.base_quantity for item in self.items.all())  # FIXED: base_quantity

    def update_total_cost(self):
        """Calculate total cost using BASE UNITS"""
        self.total_cost = sum(item.cost for item in self.items.all()) + (self.vat_amount or 0)
        self.save(update_fields=["total_cost"])


class PurchaseOrderItem(models.Model):
    order = models.ForeignKey("app.PurchaseOrder", related_name='items', on_delete=models.CASCADE)
    product = models.ForeignKey("app.Product", on_delete=models.CASCADE)
    unit = models.ForeignKey("app.UnitOfMeasure", on_delete=models.CASCADE)
    quantity = models.PositiveIntegerField()  # UI quantity
    base_quantity = models.PositiveIntegerField(default=0, editable=False)  # BASE UNITS
    unit_cost = models.DecimalField(max_digits=10, decimal_places=0)
    expiry_date = models.DateField(null=True, blank=True) 

    class Meta:
        unique_together = ("order", "product", "unit")

    def clean(self):
        """Validate conversion factor exists"""
        from app.utils.utils import validate_conversion_factor_exists
        if self.product and self.unit:
            validate_conversion_factor_exists(self.product, self.unit)

    def save(self, *args, **kwargs):
        """Calculate and store base quantity before saving"""
        from app.utils.utils import convert_to_base_units
        
        if self.product and self.unit and self.quantity:
            # Calculate and store base quantity
            self.base_quantity = int(convert_to_base_units(
                self.product, 
                self.unit, 
                self.quantity
            ))
        
        super().save(*args, **kwargs)
    
    # unit_cost is the price of ONE of the units chosen on the line (e.g. per
    # Carton), exactly as typed on the purchase order form.
    @property
    def conversion_factor(self):
        """Base units in one of this line's units (Carton = 10 -> 10)."""
        from app.models.products import ProductUnitPrice
        upp = ProductUnitPrice.objects.filter(product=self.product, unit=self.unit).only('conversion_factor').first()
        return Decimal(str(upp.conversion_factor)) if upp and upp.conversion_factor else Decimal('1')

    @property
    def base_unit_cost(self):
        """Cost of one BASE unit, used for InventoryBatch valuation."""
        return (Decimal(self.unit_cost) / self.conversion_factor).quantize(Decimal('0.01'))

    @property
    def cost(self):
        """Line total: quantity in the chosen unit x cost per chosen unit."""
        return self.quantity * self.unit_cost

    def __str__(self):
        return f"POI-{self.id}: {self.product.name} x {self.base_quantity} base units ({self.quantity} {self.unit})"


class InventoryBatch(models.Model):
    product = models.ForeignKey("app.Product", on_delete=models.CASCADE, related_name="batches")
    store = models.ForeignKey("app.StoreLocation", on_delete=models.CASCADE)
    quantity = models.PositiveIntegerField()  # TOTAL quantity in BASE UNITS
    unit_cost = models.DecimalField(max_digits=12, decimal_places=2)  # per BASE unit
    received_date = models.DateTimeField(auto_now_add=True)
    expiry_date = models.DateField(null=True, blank=True)
    remaining_quantity = models.PositiveIntegerField()  # Remaining in BASE UNITS
    purchase_order_item = models.ForeignKey("app.PurchaseOrderItem", on_delete=models.SET_NULL, null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True, null=True, blank=True)

    class Meta:
        ordering = ["expiry_date", "received_date"]
        verbose_name = "Inventory Batch (Base Units)"
        verbose_name_plural = "Inventory Batches (Base Units)"

    def __str__(self):
        return f"Batch {self.id}: {self.product.name} @ {self.store.name} ({self.remaining_quantity}/{self.quantity} base units)"

    @property
    def is_expired(self):
        return self.expiry_date and self.expiry_date < timezone.localdate()

    @property
    def days_to_expiry(self):
        if self.expiry_date:
            return (self.expiry_date - timezone.localdate()).days
        return None

    @classmethod
    def expiring_soon(cls, days=30):
        return cls.objects.filter(expiry_date__gte=timezone.localdate(), expiry_date__lte=timezone.localdate() + timedelta(days=days))

    @classmethod
    def expired(cls):
        return cls.objects.filter(expiry_date__lt=timezone.localdate())

    @property
    def total_inventory_value(self):
        """Value of all remaining batches in this batch's store."""
        return (
            InventoryBatch.objects.filter(store=self.store)
            .annotate(value=F('remaining_quantity') * F('unit_cost'))
            .aggregate(total=Sum('value'))['total']
            or 0
        )


class Sales(models.Model):
    receipt_no = models.CharField(max_length=50, unique=True, blank=True)
    customer = models.ForeignKey("app.Customer", on_delete=models.SET_NULL, null=True, blank=True)
    sale_date = models.DateField(auto_now_add=True)
    store = models.ForeignKey("app.StoreLocation", on_delete=models.CASCADE)
    status = models.CharField(max_length=20, choices=SALE_ORDER_OPTIONS)
    recorded_by = models.ForeignKey("auth.User", on_delete=models.DO_NOTHING)
    amount_paid = models.PositiveBigIntegerField(default=0)
    balance = models.BigIntegerField(default=0)
    amount_received = models.PositiveBigIntegerField(default=0)
    change = models.PositiveBigIntegerField(default=0)
    note = models.TextField(blank=True, null=True)
    payment_method = models.ForeignKey("app.PaymentMethod", on_delete=models.RESTRICT, null=True, blank=True)
    total_amount = models.PositiveBigIntegerField(default=0)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    
    # Cancellation fields
    is_cancelled = models.BooleanField(default=False)
    cancelled_at = models.DateTimeField(null=True, blank=True)
    cancelled_by = models.ForeignKey(
        "auth.User", 
        on_delete=models.SET_NULL, 
        null=True, 
        blank=True,
        related_name='cancelled_sales'
    )
    cancellation_reason = models.TextField(blank=True, null=True)
    # VAT rate (%) in force when the sale was made; null = no VAT
    vat_rate = models.DecimalField(max_digits=5, decimal_places=2, null=True, blank=True, editable=False)

    # Cashier approval (Settings > Sales, app/services/sale_flow.py). Blank:
    # paid and handed over at the counter, as without the approval step.
    AWAITING_PAYMENT, READY, DISPATCHED = 'awaiting_payment', 'ready', 'dispatched'
    STAGE_CHOICES = [('', 'Completed at the counter'), (AWAITING_PAYMENT, 'Awaiting payment'),
                     (READY, 'Paid, ready to dispatch'), (DISPATCHED, 'Dispatched')]
    stage = models.CharField(max_length=20, choices=STAGE_CHOICES, blank=True, default='', editable=False)
    approved_by = models.ForeignKey("auth.User", on_delete=models.SET_NULL, null=True, blank=True,
                                    related_name='approved_sales', editable=False)
    approved_at = models.DateTimeField(null=True, blank=True, editable=False)
    dispatched_by = models.ForeignKey("auth.User", on_delete=models.SET_NULL, null=True, blank=True,
                                      related_name='dispatched_sales', editable=False)
    dispatched_at = models.DateTimeField(null=True, blank=True, editable=False)
    
    class Meta:
        ordering = ['-updated_at', 'created_at']
        indexes = [
            models.Index(fields=['is_cancelled', 'status']),
            models.Index(fields=['receipt_no']),
            models.Index(fields=['stage', 'store']),
        ]

    def resolve_status(self):
        if self.is_cancelled:
            return 'CANCELLED'
        if self.balance == 0:
            return 'FULFILLED'
        if self.amount_paid > 0:
            return 'PARTIALLY_PAID'
        return 'PENDING'

    def _next_receipt_no(self):
        """Next free number for this store prefix and year, e.g. ALP2026-0007."""
        current_year = timezone.localdate().year

        if hasattr(self.store, 'code') and self.store.code:
            store_prefix = self.store.code[:3].upper()
        else:
            store_prefix = self.store.name[:3].upper() if self.store.name else 'STR'

        prefix = f"{store_prefix}{current_year}"

        existing_receipts = Sales.objects.filter(
            receipt_no__startswith=prefix
        ).values_list('receipt_no', flat=True)

        max_num = 0
        for receipt in existing_receipts:
            match = re.match(rf"{prefix}[-]?(\d+)", receipt)
            if match:
                num = int(match.group(1))
                if num > max_num:
                    max_num = num

        return f"{prefix}-{max_num + 1:04d}"

    RECEIPT_NO_ATTEMPTS = 5

    def save(self, *args, **kwargs):
        # derive status from stored values
        self.status = self.resolve_status()

        if self.receipt_no:
            super().save(*args, **kwargs)
            return

        # Two sales saved at the same moment can compute the same "next"
        # number; the unique constraint rejects the second. Retry with a
        # fresh number inside a savepoint instead of failing the sale.
        for attempt in range(self.RECEIPT_NO_ATTEMPTS):
            self.receipt_no = self._next_receipt_no()
            try:
                with transaction.atomic():
                    super().save(*args, **kwargs)
                return
            except IntegrityError:
                taken = Sales.objects.filter(receipt_no=self.receipt_no).exists()
                self.receipt_no = ''
                if not taken or attempt == self.RECEIPT_NO_ATTEMPTS - 1:
                    raise

    def __str__(self):
        return f"SO-{self.receipt_no} ({self.customer.name if self.customer else 'Walk-in'})"

    @property
    def total_items(self):
        """Total items IN BASE UNITS"""
        return sum(item.base_quantity for item in self.items.all())  # FIXED: base_quantity

    @property
    def vat_total(self):
        """VAT included in the sale (0 without a VAT rate)."""
        from app.services.vat import sale_vat
        return sale_vat(self)

    def update_total_amount(self):
        """Called by the SalesItem signal: keep total, balance and status in step."""
        self.total_amount = int(sum(item.amount() for item in self.items.all()))
        self.balance = self.total_amount - self.amount_paid
        self.status = self.resolve_status()
        self.save(update_fields=["total_amount", "balance", "status"])

    def apply_payment(self, amount_paid, amount_received=None):
        """
        Set the money fields from the saved lines, never from the browser.

        total_amount = sum of line amounts. amount_paid is capped at the total
        (an overpayment is change, not a negative balance). change =
        amount_received - amount_paid, where the cash handed over is at least
        what was paid.
        """
        total = int(sum(item.amount() for item in self.items.all()))
        requested = max(0, int(amount_paid or 0))
        paid = min(requested, total)
        self.total_amount = total
        self.amount_paid = paid
        self.balance = total - paid
        if amount_received is not None:
            received = max(int(amount_received or 0), requested)
            self.amount_received = received
            self.change = received - paid
        self.save()

    @property
    def number_of_items(self):
        # A blend counts once (its ingredient lines are part of it)
        return self.items.filter(blend_parent__isnull=True).count()
    
    def cancel_sale(self, user, reason=""):
        """Cancel the sale and return stock"""
        from django.db import transaction
        from django.utils import timezone
        from app.views.salehelp import return_stock_to_inventory, reverse_sale_finance
        
        if self.is_cancelled:
            return False, "Sale is already cancelled"
        if self.pk and self.returns.exists():
            return False, "Sale has returns: delete them before cancelling the sale"
        
        try:
            with transaction.atomic():
                # Update sale fields
                self.is_cancelled = True
                self.cancelled_at = timezone.now()
                self.cancelled_by = user
                self.cancellation_reason = reason
                
                # Update status will happen in save()
                self.save()
                
                # Return stock to inventory (must use base_quantity in return_stock_to_inventory)
                return_stock_to_inventory(self)

                # Void the sale's ledger and cash-flow effect
                reverse_sale_finance(self)
                
                return True, "Sale cancelled successfully"
                
        except Exception as e:
            return False, f"Failed to cancel sale: {str(e)}"


class SalesItem(models.Model):
    order = models.ForeignKey("app.Sales", related_name='items', on_delete=models.CASCADE)
    product = models.ForeignKey("app.Product", on_delete=models.CASCADE)
    unit = models.ForeignKey("app.UnitOfMeasure", on_delete=models.CASCADE)
    quantity = models.PositiveIntegerField()  # UI quantity
    base_quantity = models.PositiveIntegerField(default=0, editable=False)  # BASE UNITS
    sale_price = models.DecimalField(max_digits=10, decimal_places=0)
    # Which of the unit's price levels this line was sold at
    price_level = models.CharField(max_length=10, choices=[('RETAIL', 'Retail'), ('WHOLESALE', 'Wholesale')],
                                   default='RETAIL')
    is_cancelled = models.BooleanField(default=False)
    # Blends (OrganizationSetting.enable_blends): a blend is a bottle line
    # (is_blend, sold at the bottle's fixed price) with ingredient lines
    # pointing at it through blend_parent (sale_price 0, quantity in the
    # ingredient's base unit). Stock, returns and cost of goods treat every
    # one of them as an ordinary line.
    is_blend = models.BooleanField(default=False)
    blend_parent = models.ForeignKey('self', null=True, blank=True, on_delete=models.CASCADE,
                                     related_name='blend_ingredients')
    blend_name = models.CharField(max_length=100, blank=True)
    # VAT included in this line's amount (0 when the sale has no VAT rate or
    # the product is exempt); kept as it was when the line was saved
    vat_amount = models.BigIntegerField(default=0, editable=False)
    # A quick blend (app/services/blends.py): what it took from the store's
    # display (app/services/display.py) and the cost of that, fixed when sold
    display_quantity = models.PositiveIntegerField(default=0, editable=False)
    display_cost = models.BigIntegerField(null=True, blank=True, editable=False)

    class Meta:
        # (order, product, unit) used to be unique; a sale can now hold the
        # same product in several blends. Normal lines are still kept unique
        # by BaseSalesItemFormSet.clean().
        indexes = [
            models.Index(fields=['order', 'is_cancelled']),
        ]

    @property
    def is_blend_part(self):
        """True for a blend's bottle line and for its ingredient lines."""
        return self.is_blend or self.blend_parent_id is not None

    def clean(self):
        """Validate conversion factor exists"""
        from app.utils.utils import validate_conversion_factor_exists
        if self.product and self.unit:
            validate_conversion_factor_exists(self.product, self.unit)

    def save(self, *args, **kwargs):
        """Calculate and store base quantity before saving"""
        from app.utils.utils import convert_to_base_units
        
        if self.product and self.unit and self.quantity:
            # Calculate and store base quantity
            self.base_quantity = int(convert_to_base_units(
                self.product, 
                self.unit, 
                self.quantity
            ))
        
        super().save(*args, **kwargs)

    def amount(self):
        return self.quantity * self.sale_price  # Use UI quantity, not base_quantity

    def __str__(self):
        return f"{self.product.name} x {self.base_quantity} base units ({self.quantity} {self.unit}) @ {self.sale_price}"









class TransferRequest(models.Model):
    REQUEST_STATUS_CHOICES = [
        ("pending", "Pending"),
        ("approved", "Approved"),
        ("in_transit", "In Transit"),
        ("completed", "Completed"),
        ("cancelled", "Cancelled"),
        ("rejected", "Rejected"),
        ("fulfilled", "Fulfilled"),
    ]
    requested_by = models.ForeignKey("auth.User", on_delete=models.DO_NOTHING)
    from_store = models.ForeignKey("app.StoreLocation", on_delete=models.CASCADE, related_name="transfer_requests_out")
    to_store = models.ForeignKey("app.StoreLocation", on_delete=models.CASCADE, related_name="transfer_requests_in")
    department = models.ForeignKey("app.Department", null=True, blank=True, on_delete=models.CASCADE, related_name="transfer_requests")
    PRIORITY_CHOICES = [
        ("normal", "Normal"),
        ("high", "High"),
        ("urgent", "Urgent"),
    ]
    priority = models.CharField(max_length=10, choices=PRIORITY_CHOICES, default="normal")
    required_date = models.DateField(null=True, blank=True)
    status = models.CharField(max_length=20, choices=REQUEST_STATUS_CHOICES, default="pending")
    request_date = models.DateTimeField(auto_now_add=True)
    approved_by = models.ForeignKey("auth.User", on_delete=models.SET_NULL, null=True, blank=True, related_name='approved_transfer_requests')
    approved_date = models.DateTimeField(auto_now_add=True, blank=True, null=True)
    note = models.TextField(blank=True, null=True)
    fulfilled_date = models.DateTimeField(null=True, blank=True)
    
    def mark_as_fulfilled(self):
        self.status = 'fulfilled'
        self.fulfilled_date = timezone.now()
        self.save()
    

    def __str__(self):
        return f"Request {self.id}: {self.from_store.name} → {self.to_store.name}"

    @property
    def total_requested_items(self):
        """Total requested items IN BASE UNITS using QTY × CF logic"""
        total = 0
        for item in self.items.all():
            total += item.base_quantity
        return total
    
    @property
    def total_requested_units(self):
        """Total requested units as entered by user (not base units)"""
        return sum(item.quantity for item in self.items.all())
    
    @property
    def total_estimated_value(self):
        """Calculate estimated value in base units"""
        from app.models.products import ProductUnitPrice
        total = 0
        
        for item in self.items.all():
            try:
                # Get base unit price (conversion_factor = 1)
                base_unit_price = ProductUnitPrice.objects.filter(
                    product=item.product,
                    conversion_factor=1
                ).first()

                total += item.base_quantity * base_unit_price.price
            except ProductUnitPrice.DoesNotExist:
                # Try to get any price for the product
                unit_price = item.product.unit_prices.first()
                if unit_price:
                    # Convert to base units first
                    base_qty_value = item.base_quantity * unit_price.price
                    total += base_qty_value
        
        return total
    
    @property
    def conversion_factor_details(self):
        """Detailed breakdown of conversion calculations for each item"""
        details = []
        
        for item in self.items.all():
            try:
                from app.models.products import ProductUnitPrice
                base_unit_obj = ProductUnitPrice.objects.filter(
                    product=item.product,
                    conversion_factor=1
                ).first()
                base_unit = base_unit_obj.unit if base_unit_obj else None

                base_unit_name = base_unit.name
            except ProductUnitPrice.DoesNotExist:
                base_unit_name = "base units"
            
            item_detail = {
                'product': item.product.name,
                'requested_qty': item.quantity,
                'requested_unit': item.units.name,
                'conversion_factor': float(item.conversion_factor),
                'base_qty': item.base_quantity,
                'base_unit': base_unit_name,
                'calculation': f"{item.quantity} × {item.conversion_factor} = {item.base_quantity}",
                'qty_x_cf': item.qty_x_cf_calculation,
                'conversion_explanation': item.conversion_factor_explanation,
                'available_stock': item.get_available_stock(),
                'can_fulfill': item.can_be_fulfilled
            }
            details.append(item_detail)
        
        return details
    
    @property
    def conversion_factor_summary(self):
        """Generate a complete summary of the QTY × CF logic"""
        from decimal import Decimal
        
        summary = []
        summary.append("TRANSFER REQUEST - CONVERSION FACTOR LOGIC")
        summary.append("=" * 70)
        summary.append(f"Request ID: #{self.id}")
        summary.append(f"From: {self.from_store.name}")
        summary.append(f"To: {self.to_store.name}")
        summary.append(f"Status: {self.get_status_display()}")
        summary.append(f"Priority: {self.get_priority_display()}")
        summary.append("")
        
        if self.department:
            summary.append(f"Department: {self.department.name}")
        
        if self.required_date:
            summary.append(f"Required Date: {self.required_date}")
        
        summary.append(f"Requested By: {self.requested_by.get_full_name() or self.requested_by.username}")
        summary.append(f"Request Date: {self.request_date.strftime('%Y-%m-%d %H:%M:%S')}")
        summary.append("")
        summary.append("CONVERSION FACTOR CALCULATIONS:")
        summary.append("-" * 70)
        
        total_base_units = 0
        item_count = 0
        
        for item in self.items.all():
            item_count += 1
            total_base_units += item.base_quantity
            
            # Get base unit name
            base_unit_obj = item.product.unit_prices.filter(conversion_factor=1).first()
            base_unit = base_unit_obj.unit.name if base_unit_obj else "base unit"
            
            summary.append(f"Item {item_count}: {item.product.name}")
            summary.append(f"  ├── User Requested: {item.quantity} {item.units.name}")
            summary.append(f"  ├── Conversion Factor: {item.conversion_factor}")
            summary.append(f"  ├── Formula: QTY × CF = {item.quantity} × {item.conversion_factor}")
            summary.append(f"  ├── Base Units: {item.base_quantity} {base_unit}")
            summary.append(f"  ├── Calculation: {item.qty_x_cf_calculation}")
            
            # Stock availability
            stock_info = item.get_stock_info()
            summary.append(f"  ├── Stock in {self.from_store.name}: {stock_info['available']} {base_unit}")
            
            if stock_info['available'] >= item.base_quantity:
                summary.append(f"  └── Status: Sufficient stock")
            else:
                shortage = item.base_quantity - stock_info['available']
                summary.append(f"  └── Status: Insufficient (Short: {shortage} {base_unit})")
            
            summary.append("")
        
        summary.append("SUMMARY:")
        summary.append("-" * 70)
        summary.append(f"Total Items: {item_count}")
        summary.append(f"Total Units Requested: {self.total_requested_units}")
        summary.append(f"Total Base Units: {total_base_units}")
        summary.append(f"Estimated Value: UGX {self.total_estimated_value:,.0f}")
        summary.append("")
        
        # Overall availability
        if self.can_approve:
            summary.append("TRANSFER CAN BE APPROVED: All items have sufficient stock")
        else:
            summary.append("TRANSFER CANNOT BE APPROVED: Insufficient stock for some items")
        
        summary.append("=" * 70)
        
        return "\n".join(summary)
    
    @property
    def can_approve(self):
        """Check if all items have sufficient stock in the source store"""
        for item in self.items.all():
            if not item.can_be_fulfilled:
                return False
        return True
    
    def get_stock_availability_report(self):
        """Generate a detailed stock availability report"""
        report = {
            'can_approve': self.can_approve,
            'items': [],
            'summary': {
                'total_items': self.items.count(),
                'total_base_units': self.total_requested_items,
                'total_shortage': 0,
                'items_with_shortage': 0,
                'items_available': 0
            }
        }
        
        for item in self.items.all():
            item_report = {
                'product': item.product.name,
                'requested_qty': item.quantity,
                'requested_unit': item.units.name,
                'base_qty': item.base_quantity,
                'available_stock': item.get_available_stock(),
                'can_fulfill': item.can_be_fulfilled,
                'shortage': max(0, item.base_quantity - item.get_available_stock()),
                'calculation': item.qty_x_cf_calculation
            }
            
            report['items'].append(item_report)
            
            if item_report['can_fulfill']:
                report['summary']['items_available'] += 1
            else:
                report['summary']['items_with_shortage'] += 1
                report['summary']['total_shortage'] += item_report['shortage']
        
        return report
    
    def print_conversion_debug_info(self):
        """Print detailed conversion debug info to console (for debugging)"""
        print("\n" + "="*80)
        print("TRANSFER REQUEST DEBUG INFO")
        print("="*80)
        print(self.conversion_factor_summary)
        print("="*80)

    def approve(self, approved_by_user):
        """Approve the transfer request if stock is available"""
        if not self.can_approve:
            raise ValidationError("Cannot approve transfer: Insufficient stock available")
        
        if self.status == 'approved':
            raise ValidationError("Transfer request is already approved")
        
        with transaction.atomic():
            # Only set approved_date when actually approving
            self.status = 'approved'
            self.approved_by = approved_by_user
            self.approved_date = timezone.now()  # This will be current time, not request time
            self.save()
            
            # Create a StockTransfer from this request
            from app.models.transactions import StockTransfer, StockTransferItem
            stock_transfer = StockTransfer.objects.create(
                transfer_request=self,
                from_store=self.from_store,
                to_store=self.to_store,
                status='pending',
                created_by=approved_by_user,
                note=f"Auto-created from Transfer Request #{self.id}"
            )
            
            # Add items to the stock transfer
            for request_item in self.items.all():
                # base_quantity/original_quantity are derived in save()
                StockTransferItem.objects.create(
                    stock_transfer=stock_transfer,
                    product=request_item.product,
                    quantity=request_item.quantity,
                    units=request_item.units,
                )
            
            return stock_transfer    



    class Meta:
        ordering = ['-request_date']
        indexes = [
            models.Index(fields=['status', 'from_store']),
            models.Index(fields=['status', 'to_store']),
            models.Index(fields=['priority', 'status']),
        ]
        
        
        
class TransferRequestItem(models.Model):
    transfer_request = models.ForeignKey('TransferRequest', on_delete=models.CASCADE, related_name='items')
    product = models.ForeignKey('app.Product', on_delete=models.CASCADE)
    quantity = models.PositiveIntegerField()  # User-entered quantity in selected unit
    units = models.ForeignKey("app.UnitOfMeasure", on_delete=models.CASCADE)
    notes = models.TextField(blank=True, null=True)
    # Store base quantity for internal calculations
    base_quantity = models.PositiveIntegerField(default=0, editable=False)  # BASE UNITS
    
    class Meta:
        unique_together = ("transfer_request", "product", "units")
        verbose_name = "Transfer Request Item"
        verbose_name_plural = "Transfer Request Items"
        ordering = ['product__name']

    def __str__(self):
        return f"{self.product.name} x {self.quantity} {self.units.name} (Request {self.transfer_request.id})"
    
    def save(self, *args, **kwargs):
        """Calculate and store base quantity using QTY × CF logic"""
        from app.utils.utils import convert_to_base_units, validate_conversion_factor_exists
        
        # Validate conversion factor exists
        if self.product and self.units:
            validate_conversion_factor_exists(self.product, self.units)
        
        # Calculate base quantity before saving
        if self.product and self.units and self.quantity:
            try:
                self.base_quantity = convert_to_base_units(
                    self.product, 
                    self.units, 
                    self.quantity
                )
            except ValidationError as e:
                raise ValidationError(f"Error converting {self.product.name}: {str(e)}")
        
        super().save(*args, **kwargs)
    
    @property
    def conversion_factor(self):
        """Get the conversion factor for this product-unit combination"""
        try:
            from app.models.products import ProductUnitPrice
            unit_price = ProductUnitPrice.for_unit(self.product, self.units)
            return unit_price.conversion_factor
        except ProductUnitPrice.DoesNotExist:
            # This should not happen if validation is working properly
            return 1
    
    @property
    def base_unit_info(self):
        """Get information about the base unit for this product"""
        try:
            from app.models.products import ProductUnitPrice
            base_unit_price = ProductUnitPrice.objects.filter(
                product=self.product,
                conversion_factor=1
            ).first()

            return {
                'unit': base_unit_price.unit,
                'name': base_unit_price.unit.name,
                'abbreviation': base_unit_price.unit.abbreviation,
                'price': base_unit_price.price
            }
        except ProductUnitPrice.DoesNotExist:
            return {
                'unit': None,
                'name': 'base units',
                'abbreviation': 'base',
                'price': 0
            }
    
    @property
    def conversion_factor_explanation(self):
        """Human-readable explanation of the conversion"""
        base_unit_name = self.base_unit_info['name']
        return f"1 {self.units.name} = {self.conversion_factor} {base_unit_name}"
    
    @property
    def qty_x_cf_calculation(self):
        """Returns the QTY × CF calculation string"""
        return f"{self.quantity} × {self.conversion_factor} = {self.base_quantity}"
    
    @property
    def can_be_fulfilled(self):
        """Check if the source store has enough stock in base units"""
        if not hasattr(self, 'transfer_request') or not self.transfer_request.from_store:
            return False
        
        available_stock = self.get_available_stock()
        return available_stock >= self.base_quantity
    
    def get_available_stock(self):
        """Get available stock in the source store (in base units)"""
        # List views may preload this for a whole page of items in one query
        if getattr(self, '_available_stock', None) is not None:
            return self._available_stock
        if not hasattr(self, 'transfer_request') or not self.transfer_request.from_store:
            return 0
        
        try:
            from app.models.products import Inventory
            inventory = Inventory.objects.get(
                product=self.product,
                store=self.transfer_request.from_store
            )
            return inventory.quantity_in_stock
        except Inventory.DoesNotExist:
            return 0
    
    def get_stock_info(self):
        """Get comprehensive stock information"""
        available = self.get_available_stock()
        base_unit_name = self.base_unit_info['name']
        
        return {
            'available': available,
            'requested': self.base_quantity,
            'shortage': max(0, self.base_quantity - available),
            'can_fulfill': available >= self.base_quantity,
            'unit': base_unit_name
        }
    
    def get_display_info(self):
        """Get information formatted for display"""
        from app.utils.utils import convert_from_base_units
        
        return {
            'product': self.product.name,
            'sku': self.product.sku,
            'requested': {
                'quantity': self.quantity,
                'unit': self.units.name,
                'unit_abbreviation': self.units.abbreviation,
                'display': f"{self.quantity} {self.units.abbreviation}"
            },
            'base': {
                'quantity': self.base_quantity,
                'unit': self.base_unit_info['name'],
                'unit_abbreviation': self.base_unit_info['abbreviation'],
                'display': f"{self.base_quantity} {self.base_unit_info['abbreviation']}"
            },
            'conversion': {
                'factor': self.conversion_factor,
                'explanation': self.conversion_factor_explanation,
                'calculation': self.qty_x_cf_calculation
            },
            'stock': self.get_stock_info(),
            'notes': self.notes or ""
        }
    
    def convert_to_unit(self, target_unit):
        """Convert this item's quantity to another unit"""
        from app.utils.utils import convert_from_base_units
        
        try:
            return convert_from_base_units(
                self.product,
                target_unit,
                self.base_quantity
            )
        except:
            return Decimal(0)
    
    @property
    def estimated_value(self):
        """Calculate estimated value based on base unit price"""
        try:
            base_price = self.base_unit_info['price']
            return self.base_quantity * base_price
        except:
            return 0
    
    def clean(self):
        """Validate the item before saving"""
        from app.utils.utils import validate_conversion_factor_exists
        
        # Validate conversion factor exists
        if self.product and self.units:
            validate_conversion_factor_exists(self.product, self.units)
        
        # Validate quantity is positive
        if self.quantity <= 0:
            raise ValidationError("Quantity must be greater than zero")
        
        # Calculate base quantity to validate conversion
        if self.product and self.units and self.quantity:
            from app.utils.utils import convert_to_base_units
            try:
                convert_to_base_units(self.product, self.units, self.quantity)
            except ValidationError as e:
                raise ValidationError(f"Invalid conversion: {str(e)}")


class StockTransfer(models.Model):
    TRANSFER_STATUS_CHOICES = [
        ("pending", "Pending"),
        ("in_transit", "In Transit"),
        ("completed", "Completed"),
        ("cancelled", "Cancelled"),
    ]

    transfer_request = models.ForeignKey(
        "app.TransferRequest",
        on_delete=models.CASCADE,
        related_name="stock_transfers",
        null=True,
        blank=True
    )
    transfer_date = models.DateField(auto_now_add=True)
    from_store = models.ForeignKey("app.StoreLocation", on_delete=models.CASCADE, related_name="transfers_out")
    to_store = models.ForeignKey("app.StoreLocation", on_delete=models.CASCADE, related_name="transfers_in")
    completed_by = models.CharField(max_length=100, blank=True, null=True)
    note = models.TextField(blank=True, null=True)
    status = models.CharField(max_length=20, choices=TRANSFER_STATUS_CHOICES, default="pending")
    created_at = models.DateTimeField(auto_now_add=True)
    created_by = models.ForeignKey("auth.User", on_delete=models.SET_NULL, null=True, blank=True)
    
    inventory_changes_applied = models.BooleanField(default=False)

    def __str__(self):
        return f"ST{self.id:04d}: {self.from_store.name} → {self.to_store.name}"
    
    @property
    def total_quantity(self):
        return sum(item.base_quantity for item in self.items.all())

    @property
    def total_value(self):
        return sum(item.total_value for item in self.items.all())

    def save(self, *args, **kwargs):
        """Save the transfer - NO AUTO-TRIGGER"""
        super().save(*args, **kwargs)
        # REMOVED: auto-apply_inventory_changes()

    def apply_inventory_changes(self):
        if self.inventory_changes_applied:
            raise ValidationError("Inventory changes have already been applied for this transfer")
        
        with transaction.atomic():
            transfer = StockTransfer.objects.select_for_update().get(pk=self.pk)
            
            if transfer.inventory_changes_applied:
                raise ValidationError("Inventory changes have already been applied for this transfer")
            
            for item in self.items.select_related("product").all():
                qty = int(item.base_quantity)
                
                batches = InventoryBatch.objects.select_for_update().filter(
                    product=item.product,
                    store=self.from_store,
                    remaining_quantity__gt=0
                ).order_by("expiry_date", "received_date")
                
                total_available_in_batches = sum(batch.remaining_quantity for batch in batches)
                
                if total_available_in_batches < qty:
                    try:
                        inventory = Inventory.objects.get(
                            product=item.product,
                            store=self.from_store
                        )
                        physical_stock = inventory.quantity_in_stock
                    except Inventory.DoesNotExist:
                        physical_stock = 0
                    
                    raise ValidationError(
                        f"Insufficient stock for {item.product.name} in batches. "
                        f"Needed {qty}, only {total_available_in_batches} available in batches. "
                        f"Physical stock: {physical_stock}"
                    )
                
                total_transferred = 0
                remaining = qty
                source_batches_taken = []

                for batch in batches:
                    if remaining <= 0:
                        break
                    batch.refresh_from_db()
                    take = min(batch.remaining_quantity, remaining)
                    batch.remaining_quantity -= take
                    batch.save(update_fields=["remaining_quantity"])
                    remaining -= take
                    total_transferred += take
                    source_batches_taken.append((batch.unit_cost, take, batch.expiry_date))

                total_qty_for_destination = sum(take for _, take, _ in source_batches_taken)
                
                if total_qty_for_destination > 0:
                    avg_unit_cost = sum(cost * take for cost, take, _ in source_batches_taken) / total_qty_for_destination
                    expiry_dates = [expiry for _, _, expiry in source_batches_taken if expiry]
                    
                    InventoryBatch.objects.create(
                        product=item.product,
                        store=self.to_store,
                        quantity=total_qty_for_destination,
                        remaining_quantity=total_qty_for_destination,
                        unit_cost=avg_unit_cost,
                        expiry_date=min(expiry_dates) if expiry_dates else None,
                        created_at=timezone.now()
                    )

                src_inv, _ = Inventory.objects.select_for_update().get_or_create(
                    product=item.product,
                    store=self.from_store,
                    defaults={"quantity_in_stock": 0}
                )
                dst_inv, _ = Inventory.objects.select_for_update().get_or_create(
                    product=item.product,
                    store=self.to_store,
                    defaults={"quantity_in_stock": 0}
                )

                src_inv.quantity_in_stock = max(0, src_inv.quantity_in_stock - total_transferred)
                dst_inv.quantity_in_stock += total_transferred
                src_inv.save(update_fields=["quantity_in_stock"])
                dst_inv.save(update_fields=["quantity_in_stock"])

                StockMovement.objects.create(
                    store=self.from_store,
                    product=item.product,
                    transaction_type="stock_transfer_out",
                    quantity=-total_transferred,
                    transaction_id=self.id,
                    units_in_stock=src_inv.quantity_in_stock,
                    note=f"Transfer #{self.id} to {self.to_store.name}",
                    user=str(self.created_by) if self.created_by else "system"
                )
                StockMovement.objects.create(
                    store=self.to_store,
                    product=item.product,
                    transaction_type="stock_transfer_in",
                    quantity=total_transferred,
                    transaction_id=self.id,
                    units_in_stock=dst_inv.quantity_in_stock,
                    note=f"Transfer #{self.id} from {self.from_store.name}",
                    user=str(self.created_by) if self.created_by else "system"
                )

            StockTransfer.objects.filter(pk=self.pk).update(
                completed_by=str(self.created_by) if self.created_by else None,
                inventory_changes_applied=True
            )
            
            self.completed_by = str(self.created_by) if self.created_by else None
            self.inventory_changes_applied = True

    class Meta:
        ordering = ['-created_at']
        indexes = [
            models.Index(fields=['status', 'from_store']),
            models.Index(fields=['status', 'to_store']),
            models.Index(fields=['created_at']),
            models.Index(fields=['inventory_changes_applied']),
        ]



class StockTransferItem(models.Model):
    stock_transfer=models.ForeignKey(
        StockTransfer,on_delete=models.CASCADE,related_name="items"
    )
    product=models.ForeignKey("app.Product",on_delete=models.CASCADE)
    quantity=models.PositiveIntegerField()
    units=models.ForeignKey("app.UnitOfMeasure",on_delete=models.SET_NULL,null=True,blank=True)
    base_quantity=models.PositiveIntegerField(default=0,editable=False)
    original_quantity=models.PositiveIntegerField(default=0,editable=False)

    class Meta:
        unique_together=("stock_transfer","product","units")

    def save(self,*args,**kwargs):
        from app.utils.utils import convert_to_base_units
        self.original_quantity=self.quantity
        if self.units:
            self.base_quantity=int(convert_to_base_units(self.product,self.units,self.quantity))
        else:
            self.base_quantity=self.quantity
        super().save(*args,**kwargs)

    @property
    def available_stock(self):
        try:
            inv=Inventory.objects.get(
                product=self.product,
                store=self.stock_transfer.from_store
            )
            return inv.quantity_in_stock
        except Inventory.DoesNotExist:
            return 0
        
    @property
    def unit_cost(self):
        # Price per requested unit (carton)
        return get_unit_price(self.product, self.units)

    @property
    def total_value(self):
        # UI quantity × derived unit price
        return self.quantity * self.unit_cost






class StockAdjustment(models.Model):
    STATUS_CHOICES = [
        ('pending', 'Pending'),
        ('approved', 'Approved'),
        ('applied', 'Applied'),
        ('cancelled', 'Cancelled'),
    ]
    store = models.ForeignKey('app.StoreLocation', on_delete=models.CASCADE, related_name='stock_adjustments')
    reference = models.CharField(max_length=100, blank=True, null=True, db_index=True)
    created_by = models.ForeignKey(User, verbose_name=("Created By"), on_delete=models.CASCADE)
    created_at = models.DateTimeField(auto_now_add=True)
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default='pending')
    note = models.TextField(blank=True, null=True)
    product = models.ForeignKey('app.Product', on_delete=models.CASCADE)
    unit = models.ForeignKey('app.UnitOfMeasure', on_delete=models.SET_NULL, null=True, blank=True)
    quantity_change = models.IntegerField()  # Change in BASE UNITS
    ui_quantity_change = models.IntegerField(default=0)  # UI quantity change
    ui_unit = models.ForeignKey('app.UnitOfMeasure', on_delete=models.SET_NULL, null=True, blank=True, related_name='adjustment_ui_units')
    reason = models.TextField(blank=True, null=True)
    unit_cost = models.PositiveIntegerField(null=True, blank=True)

    class Meta:
        ordering = ['-created_at']
        verbose_name = 'Stock Adjustment'
        verbose_name_plural = 'Stock Adjustments'
        unique_together = ('reference', 'product', 'unit')

    def __str__(self):
        ref = self.reference or f"ADJ-{self.id}"
        return f"Adjustment {ref}: {self.product.name} {self.quantity_change} base units ({self.ui_quantity_change} {self.ui_unit}) @ {self.store.name}"

    def clean(self):
        """Validate conversion factor exists"""
        from app.utils.utils import validate_conversion_factor_exists
        if self.product and self.ui_unit and self.ui_quantity_change != 0:
            validate_conversion_factor_exists(self.product, self.ui_unit)
    
    def save(self, *args, **kwargs):
        """Convert UI quantity to base units if provided"""
        from app.utils.utils import convert_to_base_units
        
        if self.ui_quantity_change and self.ui_unit and self.product:
            # Convert UI quantity to base units
            self.quantity_change = int(convert_to_base_units(
                self.product,
                self.ui_unit,
                self.ui_quantity_change
            ))
        
        super().save(*args, **kwargs)

    @property
    def is_batch(self):
        return bool(self.reference)

    @property
    def total_items_for_reference(self):
        """If this row is part of a batch (reference), return count of rows in the same batch."""
        if not self.reference:
            return 1
        return StockAdjustment.objects.filter(reference=self.reference, store=self.store).count()

    @property
    def total_quantity_changed_for_reference(self):
        if not self.reference:
            return self.quantity_change
        return StockAdjustment.objects.filter(reference=self.reference, store=self.store).aggregate(
            total=Sum('quantity_change')
        )['total'] or 0

    def apply_to_inventory(self):
        """
        Apply this single adjustment row to inventory and create a StockMovement record.
        Locks inventory row to avoid race conditions. Uses BASE UNITS.
        """
        from django.db import transaction
        from django.utils import timezone
        from app.models.products import Inventory
        from app.models.transactions import StockMovement

        store = self.store

        with transaction.atomic():
            inv, created = Inventory.objects.select_for_update().get_or_create(
                product=self.product,
                store=store,
                defaults={'quantity_in_stock': 0}
            )

            change = int(self.quantity_change)
            if inv.quantity_in_stock + change < 0:
                # Refuse rather than clamp: clamping to 0 silently dropped
                # part of the change while the movement logged all of it
                from django.core.exceptions import ValidationError
                raise ValidationError(
                    f"Can't remove {-change} base unit(s) of {self.product.name} from {store.name}: "
                    f"only {inv.quantity_in_stock} in stock.")
            inv.quantity_in_stock = inv.quantity_in_stock + change
            inv.save(update_fields=['quantity_in_stock'])

            from app.services.batches import add_stock_batch, draw_down_batches
            if change < 0:
                # Take the removed units out of the batch layer too
                draw_down_batches(self.product, store, -change)

            # Record movement for audit
            StockMovement.objects.create(
                product=self.product,
                store=store,
                transaction_type='ADJUSTMENT',
                quantity=self.quantity_change,
                transaction_id=self.id,
                note=self.reason or f'Adjustment {self.reference or self.id}',
                units_in_stock=inv.quantity_in_stock,
                user=self.created_by
            )

            # Added stock always gets a batch so batch totals match stock; it
            # is costed from the adjustment's unit_cost when one was entered
            if change > 0:
                base_cost = None
                if self.unit_cost:
                    # unit_cost is per chosen unit; batches are costed per BASE unit
                    from decimal import Decimal
                    from app.models.products import ProductUnitPrice
                    cf = 1
                    cost_unit = self.ui_unit_id or self.unit_id
                    if cost_unit:
                        pu = ProductUnitPrice.objects.filter(product=self.product, unit_id=cost_unit).first()
                        cf = pu.conversion_factor if pu and pu.conversion_factor else 1
                    base_cost = (Decimal(self.unit_cost) / Decimal(str(cf))).quantize(Decimal('0.01'))
                add_stock_batch(self.product, store, change, unit_cost=base_cost)

    def apply(self, applied_by=None):
        """
        Apply this adjustment. If this row has a `reference`, apply all pending rows with the same reference.
        Otherwise apply only this row.
        Marks affected rows as 'applied' and sets approved_by/approved_at.
        """
        from django.db import transaction
        from django.utils import timezone

        # All rows apply or none do: a row refused for insufficient stock
        # (ValidationError) rolls back the rows applied before it.
        with transaction.atomic():
            # select_for_update must run inside the transaction (MySQL raises
            # TransactionManagementError otherwise)
            if self.reference:
                qs = StockAdjustment.objects.select_for_update().filter(
                    reference=self.reference, store=self.store, status='pending'
                )
            else:
                qs = StockAdjustment.objects.select_for_update().filter(pk=self.pk, status='pending')

            if not qs.exists():
                return False

            for adj in qs:
                adj.apply_to_inventory()
                adj.status = 'applied'
                adj.save(update_fields=['status'])
        return True


class StockMovement(models.Model):
    product = models.ForeignKey("app.Product", on_delete=models.CASCADE, related_name="stock_movements")
    store = models.ForeignKey("app.StoreLocation", on_delete=models.CASCADE)
    transaction_type = models.CharField(max_length=50, choices=STOCK_MOVEMENT_OPTIONS)
    quantity = models.IntegerField()  # Change in BASE UNITS
    transaction_id = models.IntegerField(null=True, blank=True)
    note = models.TextField(blank=True, null=True)
    timestamp = models.DateTimeField(auto_now_add=True)
    units_in_stock = models.IntegerField()  # Stock after change in BASE UNITS
    user = models.CharField(max_length=50)

    def __str__(self):
        return f"{self.product.name} | {self.store.name} | {self.transaction_type} | {self.quantity} base units | {self.timestamp.strftime('%Y-%m-%d %H:%M')}"


class StockAdjustmentItem(models.Model):
    stock_adjustment = models.ForeignKey('StockAdjustment', on_delete=models.CASCADE, related_name='items')
    product = models.ForeignKey('app.Product', on_delete=models.CASCADE)
    unit = models.ForeignKey('app.UnitOfMeasure', on_delete=models.SET_NULL, null=True, blank=True)
    quantity_change = models.IntegerField()  # Change in BASE UNITS
    ui_quantity_change = models.IntegerField(default=0)  # UI quantity change
    ui_unit = models.ForeignKey('app.UnitOfMeasure', on_delete=models.SET_NULL, null=True, blank=True, related_name='adjustment_item_ui_units')
    unit_cost = models.PositiveIntegerField(null=True, blank=True)
    reason = models.TextField(blank=True, null=True)

    class Meta:
        unique_together = ('stock_adjustment', 'product', 'unit')
        verbose_name = 'Stock Adjustment Item'
        verbose_name_plural = 'Stock Adjustment Items'

    def __str__(self):
        return f"{self.product.name} {self.quantity_change} base units ({self.ui_quantity_change} {self.ui_unit}) for Adjustment {self.stock_adjustment.reference or self.stock_adjustment.id}"

    


# this means '23 cart + 7 base units'
# This means: 23 Cartons + 7 individual base units

# Breakdown:
# "23 cart" = 23 cartons

# "7 base units" = 7 individual items (in their base unit)

# Example with Sugar Sachets:
# Let's say:

# Base unit = Sachet (CF = 1)

# Carton unit = Carton (CF = 10, meaning 1 carton = 10 sachets)

# If you have 237 sachets in total:

# 237 ÷ 10 = 23 cartons with remainder 7

# 23 cartons × 10 sachets each = 230 sachets

# Plus 7 individual sachets = 237 total sachets

# So the display "23 cart + 7 base units" means:

# 23 cartons (230 sachets)

# 7 individual sachets

# Total = 237 sachets

# Why it displays this way:
# Primary Display: Shows the largest possible whole units first

# Remainder: Shows leftover base units that don't make a complete larger unit

# Another example with Bottles:
# Base unit: Bottle (CF = 1)

# Crate: 1 crate = 24 bottles (CF = 24)

# If you have 50 bottles:

# 50 ÷ 24 = 2 crates (48 bottles) with 2 bottles remaining

# Display: "2 crate + 2 base units"

# This is useful because:
# Quick understanding: You can see at a glance how many complete larger units you have

# Ordering: Helps with purchasing decisions (how many crates/boxes to order)

# Storage: Helps with space planning (how many boxes will be needed)

# Transfer: Makes it easier to plan shipments in standard packages

# In your transfer request system:
# When you see "23 cart + 7 base units" in the "Available Stock" column, it means:

# You have enough stock for 23 complete cartons

# Plus an additional 7 individual items

# Total available in base units = (23 × CF) + 7

# Where CF = Conversion Factor for "cart" unit.

# This display helps users understand stock in meaningful packaging units while maintaining the precision of base unit calculations.






class SalesReturn(models.Model):
    """
    Goods brought back from a sale (app/services/sales_returns.py).

    The value of the goods (total) is settled in this order: first it
    reduces what is still owed on the sale (applied_to_sale), then it is
    given back in money (refund_amount, refund_method) or, for a named
    customer, kept as credit on their account (credit_amount).
    """
    sale = models.ForeignKey('app.Sales', on_delete=models.PROTECT, related_name='returns')
    reference = models.CharField(max_length=30, unique=True)
    date = models.DateField(default=timezone.localdate)
    reason = models.TextField(blank=True, default='')
    total = models.DecimalField(max_digits=14, decimal_places=0, default=0)
    applied_to_sale = models.DecimalField(max_digits=14, decimal_places=0, default=0)
    refund_amount = models.DecimalField(max_digits=14, decimal_places=0, default=0)
    refund_method = models.ForeignKey('app.PaymentMethod', on_delete=models.RESTRICT, null=True, blank=True,
                                      related_name='sales_returns')
    credit_amount = models.DecimalField(max_digits=14, decimal_places=0, default=0)
    user = models.CharField(max_length=150, blank=True, default='')
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-date', '-id']
        # Some databases still have an unused, empty app_salesreturn table
        # from older code; a separate name avoids clashing with it
        db_table = 'app_sales_return'

    def __str__(self):
        return f'{self.reference} ({self.sale.receipt_no})'


class SalesReturnItem(models.Model):
    sales_return = models.ForeignKey(SalesReturn, on_delete=models.CASCADE, related_name='items')
    sale_item = models.ForeignKey('app.SalesItem', on_delete=models.PROTECT, related_name='returned')
    product = models.ForeignKey('app.Product', on_delete=models.PROTECT)
    quantity = models.PositiveIntegerField()             # in the sale line's unit
    base_quantity = models.PositiveIntegerField()        # base units
    unit_price = models.DecimalField(max_digits=10, decimal_places=0)
    amount = models.DecimalField(max_digits=14, decimal_places=0)
    restock = models.BooleanField(default=True, help_text='Put back into stock (untick for damaged goods).')

    class Meta:
        db_table = 'app_sales_return_item'

    def __str__(self):
        return f'{self.sales_return.reference}: {self.quantity} x {self.product}'
