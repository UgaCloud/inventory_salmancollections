from django.db import models
import uuid
from app.models.organization import Branch
from django.core.exceptions import ValidationError
import re
from django.db.models import Sum

class Category(models.Model):
    name = models.CharField(max_length=100, unique=True)
    description = models.TextField(blank=True)

    def __str__(self):
        return self.name
    
    @property
    def no_of_products(self):
        return self.products.count()


class UnitOfMeasure(models.Model):
    name = models.CharField(max_length=50, unique=True)  # e.g., "Kilogram"
    abbreviation = models.CharField(max_length=10)        # e.g., "kg"

    def __str__(self):
        return self.name


class CompatibilityType(models.Model):
    """
    What a business matches its products against, set up per business:
    "Vehicle" for a spares shop; "Pipe size", "Thread" or "Tool brand" for a
    hardware shop; "Phone model" for an accessories shop.
    """
    name = models.CharField(max_length=60, unique=True)
    description = models.CharField(max_length=255, blank=True)

    class Meta:
        ordering = ['name']

    def __str__(self):
        return self.name


class CompatibilityValue(models.Model):
    """One thing a product can fit: "Bajaj Boxer 2015-2020", "1/2 inch", "M8"."""
    type = models.ForeignKey(CompatibilityType, on_delete=models.CASCADE, related_name='values')
    name = models.CharField(max_length=120)

    class Meta:
        ordering = ['type__name', 'name']
        constraints = [models.UniqueConstraint(fields=['type', 'name'], name='unique_compatibility_value')]

    def clean(self):
        from django.core.exceptions import ValidationError
        self.name = (self.name or '').strip()
        if self.type_id and CompatibilityValue.objects.filter(
                type_id=self.type_id, name__iexact=self.name).exclude(pk=self.pk).exists():
            raise ValidationError({'name': f'"{self.name}" already exists under {self.type}.'})

    def __str__(self):
        return f'{self.type.name}: {self.name}'


class Product(models.Model):
    name = models.CharField(max_length=255)
    sku = models.CharField(max_length=100, unique=True, blank=True)  
    brand = models.CharField(max_length=50, blank=True, null=True)
    description = models.TextField(blank=True, null=True)
    barcode = models.CharField(max_length=100, unique=True, blank=True, null=True)
    category = models.ForeignKey(Category, on_delete=models.SET_NULL, null=True, blank=True, related_name='products')
    # What the product fits (vehicles, sizes, models...; see CompatibilityType)
    compatible_with = models.ManyToManyField(CompatibilityValue, blank=True, related_name='products',
                                             verbose_name='Fits / compatible with')
    is_active = models.BooleanField(default=True)
    # Set only on a blend bottle: how much it holds, counted in the base unit
    # of the products blended into it (6 = a 6 ml bottle), and the fixed
    # price of a full blend in it. The bottle's own unit price is for
    # selling it empty.
    blend_capacity = models.PositiveIntegerField(
        null=True, blank=True, verbose_name='Blend capacity',
        help_text='Only for an empty blend bottle: how much it holds (e.g. 6 for 6 ml). '
                  'Leave empty for normal products.')
    blend_price = models.PositiveIntegerField(
        null=True, blank=True, verbose_name='Blend price (Retail)',
        help_text='Only for a blend bottle: the price of a full blend in this bottle. '
                  'Its unit price is for selling the bottle empty.')
    blend_wholesale_price = models.PositiveIntegerField(
        null=True, blank=True, verbose_name='Blend price (Wholesale)',
        help_text='Optional: the price of a full blend in this bottle for wholesale customers.')
    vat_exempt = models.BooleanField(
        default=False, verbose_name='VAT exempt',
        help_text='No VAT in its selling price (exempt or zero-rated). Only used when the business is VAT registered.')
    created_at = models.DateTimeField(auto_now_add=True)

    @property
    def is_blend_bottle(self):
        return bool(self.blend_capacity)

    def __str__(self):
        return f"{self.name} ({self.brand})"

    @property
    def total_stock(self):
        """Total units across all stores IN BASE UNITS"""
        return sum(item.quantity_in_stock for item in self.inventories.all())


    @property
    def available_stock(self):
        from app.models.transactions import StockTransferItem
        total_physical_stock = self.total_stock
        committed_stock = StockTransferItem.objects.filter(
            product=self,
            stock_transfer__status__in=['pending', 'in_transit']
        ).aggregate(committed=Sum('base_quantity'))['committed'] or 0
        return max(0, total_physical_stock - committed_stock)



    # @property
    # def available_stock(self):
    #     from app.models.transactions import StockTransferItem
        
    #     """Real-time available stock across all stores (minus committed stock) IN BASE UNITS"""
    #     total_physical_stock = self.total_stock
        
    #     # Calculate committed stock from pending/in-transit transfers IN BASE UNITS
    #     committed_stock = StockTransferItem.objects.filter(
    #         product=self,
    #         stock_transfer__status__in=['pending', 'in_transit']
    #     ).aggregate(committed=Sum('base_quantity'))['committed'] or 0  # FIXED: base_quantity
        
    #     return total_physical_stock
    #     # return max(0, total_physical_stock - committed_stock)

    @property
    def committed_stock(self):
        from app.models.transactions import StockTransferItem
        """Stock reserved for pending/in-transit transfers IN BASE UNITS"""
        return StockTransferItem.objects.filter(
            product=self,
            stock_transfer__status__in=['pending', 'in_transit']
        ).aggregate(committed=Sum('base_quantity'))['committed'] or 0  # FIXED: base_quantity

    @property
    def stock_by_store(self):
        from app.models.transactions import StockTransferItem
        """Detailed stock breakdown by store with real-time availability IN BASE UNITS"""
        stores_data = []
        for inventory in self.inventories.select_related('store').all():
            # Calculate committed stock for this specific store IN BASE UNITS
            committed_stock = StockTransferItem.objects.filter(
                product=self,
                stock_transfer__from_store=inventory.store,
                stock_transfer__status__in=['pending', 'in_transit']
            ).aggregate(committed=Sum('base_quantity'))['committed'] or 0  # FIXED: base_quantity
            
            stores_data.append({
                'store': inventory.store.name,
                'physical_stock': inventory.quantity_in_stock,  # Already base units
                'committed_stock': committed_stock,
                'available_stock': max(0, inventory.quantity_in_stock - committed_stock),
                'reorder_level': inventory.reorder_level,
                'last_updated': inventory.last_updated
            })
        return stores_data

    @property
    def low_stock_stores(self):
        """Stores where this product is below reorder level (BASE UNITS)"""
        low_stock = []
        for store_data in self.stock_by_store:
            if store_data['available_stock'] <= store_data['reorder_level']:
                low_stock.append(store_data)
        return low_stock

    @property
    def out_of_stock_stores(self):
        """Stores where this product is out of stock (BASE UNITS)"""
        return [store for store in self.stock_by_store if store['available_stock'] == 0]

    def get_stock_for_store(self, store):
        """Get real-time stock for a specific store IN BASE UNITS"""
        from app.models.transactions import StockTransferItem
        try:
            inventory = self.inventories.get(store=store)
            committed_stock = StockTransferItem.objects.filter(
                product=self,
                stock_transfer__from_store=store,
                stock_transfer__status__in=['pending', 'in_transit']
            ).aggregate(committed=Sum('base_quantity'))['committed'] or 0  # FIXED: base_quantity
            
            return {
                'physical_stock': inventory.quantity_in_stock,
                'committed_stock': committed_stock,
                'available_stock': max(0, inventory.quantity_in_stock - committed_stock),
                'reorder_level': inventory.reorder_level
            }
        except Inventory.DoesNotExist:
            return {
                'physical_stock': 0,
                'committed_stock': 0,
                'available_stock': 0,
                'reorder_level': 0
            }

    def default_unit(self):
        unit = self.unit_prices.order_by('id').first()
        return unit.unit if unit else "Piece"
    
    @property
    def default_price(self):
        unit = self.unit_prices.order_by('id').first()
        return unit.price if unit else 0

    @property
    def total_sales_quantity(self):
        """Total sales quantity IN BASE UNITS"""
        # SalesItem has no related_name (there is no salesorderitem_set);
        # cancelled lines returned their stock, so they don't count.
        from app.models.transactions import SalesItem
        return SalesItem.objects.filter(product=self, is_cancelled=False).aggregate(
            total=Sum('base_quantity'))['total'] or 0

    @property
    def total_purchase_quantity(self):
        """Total purchase quantity IN BASE UNITS"""
        return sum(item.base_quantity for item in self.purchaseorderitem_set.all())  # FIXED: base_quantity
    
    def get_conversion_factors(self):
        """Get all conversion factors for this product"""
        factors = {}
        for unit_price in self.unit_prices.all():
            factors[unit_price.unit.name] = {
                'conversion_factor': unit_price.conversion_factor,
                'price': unit_price.price,
                'is_base': unit_price.conversion_factor == 1
            }
        return factors
    
    def get_base_unit(self):
        """Get the base unit for this product"""
        base_unit_price = self.unit_prices.filter(conversion_factor=1).first()
        return base_unit_price.unit if base_unit_price else None

    def save(self, *args, **kwargs):
        if not self.sku:
            prefix = (self.category.name[:3].upper() if self.category and self.category.name else 'PRD')
            existing_skus = Product.objects.filter(sku__startswith=prefix).values_list('sku', flat=True)
            max_num = 0
            for sku in existing_skus:
                match = re.match(rf"{prefix}[-]?(\d+)", sku)
                if match:
                    num = int(match.group(1))
                    if num > max_num:
                        max_num = num
            next_num = max_num + 1
            self.sku = f"{prefix}-{next_num:04d}"

        if not self.barcode:
            self.barcode = self._generate_unique_barcode()
        super().save(*args, **kwargs)

    def _generate_unique_barcode(self):
        # Generate a numeric POS-friendly barcode-like value (13 digits).
        # It is not EAN validated, but works for scanner/lookup operations.
        while True:
            candidate = str(uuid.uuid4().int)[:13]
            if not Product.objects.filter(barcode=candidate).exclude(pk=self.pk).exists():
                return candidate


class ProductUnitPrice(models.Model):
    RETAIL = 'RETAIL'
    WHOLESALE = 'WHOLESALE'
    PRICE_LEVEL_CHOICES = [(RETAIL, 'Retail'), (WHOLESALE, 'Wholesale')]

    product = models.ForeignKey(Product, on_delete=models.CASCADE, related_name="unit_prices")
    unit = models.ForeignKey(UnitOfMeasure, on_delete=models.CASCADE)
    conversion_factor = models.DecimalField(max_digits=10, decimal_places=0, default=1)
    price = models.DecimalField(max_digits=10, decimal_places=0)
    # Each unit has a Retail price and may also have a Wholesale price.
    # Retail is the product's standard price (e.g. the base price).
    price_level = models.CharField(max_length=10, choices=PRICE_LEVEL_CHOICES, default=RETAIL)

    class Meta:
        unique_together = ('product', 'unit', 'price_level')
        # Base unit (CF=1) first; within a unit Retail sorts before Wholesale,
        # so .first() on a product/unit/base-unit query returns the Retail row
        ordering = ['conversion_factor', 'price_level']

    def clean(self):
        from django.core.exceptions import ValidationError
        errors = {}
        if self.conversion_factor is not None and self.conversion_factor < 1:
            errors['conversion_factor'] = 'The conversion factor must be 1 or more (1 = the base unit).'
        if self.price is not None and self.price < 0:
            errors['price'] = 'The price cannot be negative.'
        if self.product_id and self.unit_id and self.conversion_factor is not None and 'conversion_factor' not in errors:
            others = ProductUnitPrice.objects.filter(product_id=self.product_id).exclude(pk=self.pk)
            # Both price levels of a unit convert the same way
            sibling = self.conversion_factor_conflict()
            if sibling:
                errors['conversion_factor'] = (
                    f'The {sibling.get_price_level_display()} price of {self.unit.name} uses a conversion factor of '
                    f'{sibling.conversion_factor:.0f}. Retail and Wholesale prices of a unit must use the same '
                    'conversion factor.')
            elif self.conversion_factor == 1:
                base = others.filter(conversion_factor=1).exclude(unit_id=self.unit_id).select_related('unit').first()
                if base:
                    errors['conversion_factor'] = (
                        f'{base.unit} is already the base unit (conversion factor 1) of this product.')
        if errors:
            raise ValidationError(errors)

    def __str__(self):
        level = f", {self.get_price_level_display()}" if self.price_level != self.RETAIL else ""
        return f"{self.product.name} - {self.unit.name} ({self.price}/-{level})"

    @classmethod
    def for_unit(cls, product, unit, price_level=None):
        """
        The price row for this product and unit: the requested level if set
        up, otherwise Retail (or whichever level exists). Both levels of a
        unit share one conversion factor, so either gives the conversion.
        Raises DoesNotExist when the unit is not set up for the product.
        """
        rows = cls.objects.filter(product=product, unit=unit)
        row = (rows.filter(price_level=price_level).first() if price_level else None) or rows.first()
        if row is None:
            raise cls.DoesNotExist(f"No price set up for {product} in {unit}")
        return row

    @classmethod
    def one_per_unit(cls, product):
        """One row per unit (the Retail one where it exists), for screens that
        pick a unit but not a price level (purchases, transfers)."""
        rows, seen = [], set()
        for row in cls.objects.filter(product=product).select_related('unit'):
            if row.unit_id not in seen:
                seen.add(row.unit_id)
                rows.append(row)
        return rows

    def conversion_factor_conflict(self):
        """The other level of this unit, if it uses a different conversion factor."""
        if not self.product_id or not self.unit_id:
            return None
        return (ProductUnitPrice.objects.filter(product_id=self.product_id, unit_id=self.unit_id)
                .exclude(pk=self.pk).exclude(conversion_factor=self.conversion_factor).first())

    # def clean(self):
    #     if self.conversion_factor <= 0:
    #         raise ValidationError("Conversion factor must be positive")

    #     if self.conversion_factor % 1 != 0:
    #         raise ValidationError(
    #             "Conversion factor must produce whole base units"
    #         )
            
    #     if self.conversion_factor != 1 and self.price is not None:
    #         raise ValidationError(
    #             "Only the base unit (conversion_factor = 1) may have a stored price. "
    #             "All other unit prices are derived."
    #         )
    
    def save(self, *args, **kwargs):
        if self.conversion_factor <= 0:
            raise ValidationError("Conversion factor must be greater than 0")
        other = self.conversion_factor_conflict()
        if other:
            raise ValidationError(
                f"The {other.get_price_level_display()} price of {self.unit.name} for {self.product.name} uses a "
                f"conversion factor of {other.conversion_factor}; both levels must use the same conversion factor."
            )
        
        # REMOVED: single base unit enforcement
        # if self.conversion_factor == 1:
        #     exists = ProductUnitPrice.objects.filter(
        #         product=self.product,
        #         conversion_factor=1
        #     ).exclude(pk=self.pk).exists()

        #     if exists:
        #         raise ValidationError(
        #             "A product can only have one base unit (conversion factor = 1)"
        #         )

        super().save(*args, **kwargs)



class StoreLocation(models.Model):
    branch = models.ForeignKey(Branch, on_delete=models.CASCADE, related_name='store_locations', null=True, blank=True)
    name = models.CharField(max_length=100)
    address = models.TextField(blank=True)
    is_active = models.BooleanField(default=True)
    is_default = models.BooleanField(default=False)
    # Cash in the till before the store's first closed day (the change it
    # starts with); app/services/daily_cash.py and the journal use it
    opening_float = models.DecimalField(
        max_digits=12, decimal_places=0, default=0, verbose_name='Till opening float (UGX)',
        help_text='Cash in the till before the first day was closed, e.g. the change it starts with.')
    # The secret part of the store's customer screen address (no sign-in;
    # app/services/customer_screen.py). Null: the screen is off.
    screen_key = models.CharField(max_length=43, null=True, blank=True, unique=True, editable=False)

    def __str__(self):
        return f"{self.name} ({self.branch.name if self.branch else 'No Branch'})"
    
    @property
    def total_products(self):
        return self.inventory_set.values('product').distinct().count()

    @property
    def total_stock_items(self):
        """Total stock items IN BASE UNITS"""
        return sum(inv.quantity_in_stock for inv in self.inventory_set.all())


def default_reorder_level():
    """The reorder level a product gets when first stocked in a store (Settings > Stock)."""
    from app.models.organization import OrganizationSetting
    return OrganizationSetting.load().default_reorder_level


class Inventory(models.Model):
    product = models.ForeignKey(Product, on_delete=models.CASCADE, related_name='inventories')
    store = models.ForeignKey(StoreLocation, on_delete=models.CASCADE)
    quantity_in_stock = models.PositiveIntegerField(default=0)  # ALWAYS BASE UNITS
    reorder_level = models.PositiveIntegerField(default=default_reorder_level)     # IN BASE UNITS
    last_updated = models.DateTimeField(auto_now=True)
    # When stock last fell to or below the reorder level (cleared once it is
    # above again), and when managers were told it had stayed low with
    # nothing ordered (app/services/restock.py)
    low_since = models.DateTimeField(null=True, blank=True, editable=False)
    escalated_at = models.DateTimeField(null=True, blank=True, editable=False)

    class Meta:
        unique_together = ('product', 'store')
        indexes = [
            models.Index(fields=['product', 'store']),
            models.Index(fields=['store', 'product']),
            models.Index(fields=['last_updated']),
        ]
        
    def save(self, *args, **kwargs):
        if self.quantity_in_stock < 0:
            raise ValidationError("Inventory cannot be negative")
        self.track_low_stock()
        if kwargs.get('update_fields') is not None:
            kwargs['update_fields'] = set(kwargs['update_fields']) | {'low_since', 'escalated_at'}
        super().save(*args, **kwargs)

    def track_low_stock(self):
        from django.utils import timezone
        if self.quantity_in_stock <= (self.reorder_level or 0):
            if self.low_since is None:
                self.low_since = timezone.now()
        else:
            self.low_since = None
            self.escalated_at = None

    def __str__(self):
        return f"{self.product.name} @ {self.store.name} ({self.store.branch.name if self.store.branch else 'No Branch'})"

    @property
    def is_below_reorder(self): 
        return self.quantity_in_stock <= self.reorder_level