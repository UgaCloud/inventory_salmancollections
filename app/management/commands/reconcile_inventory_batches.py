"""
Make the batch layer add up to actual stock.

    python manage.py reconcile_inventory_batches --dry-run   # report only
    python manage.py reconcile_inventory_batches             # apply

For every product and store, the batches' remaining quantities must add up
to Inventory.quantity_in_stock (base units). Older code let them drift:
deleting and re-entering a received purchase line took the stock out but
left the deleted line's batch behind (often tripling the batch total), and
some stock changes added no batch at all.

Stock (Inventory) is taken as correct; batches are adjusted to it:
  * surplus: drawn from the oldest batches first -- by FIFO those were
    consumed first, so the stock on hand belongs to the latest receipts;
  * shortfall: one new batch for the difference, at the product's latest
    non-zero batch cost (0 if it has none);
  * batches for a product/store with no Inventory row are emptied.
Batch costs are not changed. Safe to run more than once.
"""
from django.core.management.base import BaseCommand
from django.db import transaction
from django.db.models import Sum

from app.models.products import Inventory, Product, StoreLocation
from app.models.transactions import InventoryBatch
from app.services.batches import reconcile_batches


class Command(BaseCommand):
    help = "Adjust inventory batches so they add up to stock on hand."

    def add_arguments(self, parser):
        parser.add_argument('--dry-run', action='store_true', help='Report the differences without changing anything.')

    def handle(self, *args, dry_run=False, **options):
        stock = {(p, s): q for p, s, q in Inventory.objects.values_list('product_id', 'store_id', 'quantity_in_stock')}
        batches = {(r['product_id'], r['store_id']): r['q'] for r in
                   InventoryBatch.objects.values('product_id', 'store_id').annotate(q=Sum('remaining_quantity'))}
        off = sorted(k for k in set(stock) | set(batches) if stock.get(k, 0) != (batches.get(k) or 0))

        products = Product.objects.in_bulk({p for p, _ in off})
        stores = StoreLocation.objects.in_bulk({s for _, s in off})
        surplus = shortfall = 0
        with transaction.atomic():
            for product_id, store_id in off:
                target, have = stock.get((product_id, store_id), 0), batches.get((product_id, store_id)) or 0
                if target > have:
                    shortfall += target - have
                else:
                    surplus += have - target
                self.stdout.write(f"  {products[product_id].name} @ {stores[store_id].name}: "
                                  f"stock {target}, batches {have} -> {target - have:+}")
                if not dry_run:
                    reconcile_batches(products[product_id], stores[store_id], target)

        verb = 'Would adjust' if dry_run else 'Adjusted'
        self.stdout.write(self.style.SUCCESS(
            f"{verb} {len(off)} of {len(set(stock) | set(batches))} product/store lines: "
            f"{surplus} surplus batch units removed, {shortfall} missing units added."))
