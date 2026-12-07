from app.models.transactions import *
from app.models.products import *
from django.db import transaction


def formset_lines_total(formset):
    """Sum of quantity x sale_price over the formset's live (non-deleted) lines."""
    total = 0
    for f in formset.forms:
        cd = getattr(f, 'cleaned_data', None) or {}
        if not cd or cd.get('DELETE') or not cd.get('product'):
            continue
        total += int(cd.get('quantity') or 0) * int(cd.get('sale_price') or 0)
    return total


def sold_base_quantity(item):
    """Base units a sale line took out of stock (falls back for legacy rows)."""
    qty = item.base_quantity
    if not qty and item.quantity:
        # Legacy rows saved before base_quantity existed
        unit_price = ProductUnitPrice.objects.filter(product=item.product, unit=item.unit).first()
        qty = int(item.quantity * (unit_price.conversion_factor if unit_price else 1))
    return qty or 0


def create_return_batch(product, store, quantity):
    """
    Put sold stock back into the batch layer at a real cost.

    Sales don't record which batches they consumed, so the returned units
    are valued at the product's latest non-zero batch cost (see
    app.services.batches.fallback_unit_cost). Shared by sale cancel
    and sale delete so both value returns the same way.
    """
    from app.services.batches import add_stock_batch
    return add_stock_batch(product, store, quantity)


def return_stock_to_inventory(sale):
    """
    Return stock to inventory after sale cancellation (Simplified)
    """
    try:
        with transaction.atomic():
            for item in sale.items.all():
                if item.is_cancelled:
                    continue  # this line's stock was already returned
                returned_qty = sold_base_quantity(item)

                # Get with lock
                inventory, _ = Inventory.objects.select_for_update().get_or_create(
                    product=item.product,
                    store=sale.store
                )
                
                # Simple arithmetic - no F() expressions
                new_quantity = inventory.quantity_in_stock + returned_qty
                inventory.quantity_in_stock = new_quantity
                inventory.save()
                
                # Create stock movement
                StockMovement.objects.create(
                    product=item.product,
                    store=sale.store,
                    transaction_type='CANCELLATION',
                    quantity=returned_qty,
                    transaction_id=sale.id,
                    note=f"Cancelled sale {sale.receipt_no}",
                    units_in_stock=new_quantity,
                    user=str(sale.cancelled_by or sale.recorded_by)
                )
                
                # Return to the batch layer at a real cost (was unit_cost=0)
                if returned_qty:
                    create_return_batch(item.product, sale.store, returned_qty)
                
                item.is_cancelled = True
                item.save()
                
        return True
    except Exception as e:
        raise Exception(f"Failed to return stock to inventory: {str(e)}")


def return_stock_to_batches(product, store, quantity_returned, sale):
    """
    Return stock to inventory batches
    """
    try:
        # First, try to add to existing batches that have remaining capacity
        existing_batches = InventoryBatch.objects.filter(
            product=product,
            store=store,
            expiry_date__isnull=False
        ).order_by('expiry_date', 'received_date')
        
        remaining_to_add = quantity_returned
        
        # Try to add to existing non-expired batches first
        for batch in existing_batches:
            if remaining_to_add <= 0:
                break
            
            if batch.expiry_date and batch.expiry_date < timezone.now().date():
                continue  # Skip expired batches
            
            # Add to this batch
            batch.remaining_quantity = F('remaining_quantity') + remaining_to_add
            batch.save()
            batch.refresh_from_db()
            remaining_to_add = 0
            break
        
        # If there's still stock to add, create new batch
        if remaining_to_add > 0:
            # Get the latest unit cost from any batch or purchase
            latest_batch = InventoryBatch.objects.filter(
                product=product,
                store=store
            ).order_by('-received_date').first()
            
            unit_cost = 0
            if latest_batch:
                unit_cost = latest_batch.unit_cost
            else:
                # Try to get from product default price
                product_obj = Product.objects.get(id=product.id)
                unit_cost = product_obj.default_price or 0
            
            # Create new batch for returned stock
            InventoryBatch.objects.create(
                product=product,
                store=store,
                quantity=remaining_to_add,
                remaining_quantity=remaining_to_add,
                unit_cost=unit_cost,
                received_date=timezone.now().date(),
                expiry_date=None,  # No expiry for returned stock
                # Note: Remove the 'note' parameter as it doesn't exist in your model
            )
                
    except Exception as e:
        raise Exception(f"Failed to return stock to batches: {str(e)}")






def move_sale_stock_to_store(sale, old_store_id, new_store):
    """
    A sale's store was changed: return each live line's stock (as stored in
    the DB, before the edit) to the old store and take it from the new one.
    """
    from app.signals.sales_signals import _deduct_sold_stock, _return_sold_stock

    old_store = StoreLocation.objects.get(pk=old_store_id)
    for item in SalesItem.objects.filter(order_id=sale.pk, is_cancelled=False).select_related('product', 'unit'):
        qty = sold_base_quantity(item)
        if not qty:
            continue
        _return_sold_stock(item.product, old_store, qty, sale, 'Sale (store changed, return)')
        _deduct_sold_stock(item.product, new_store, qty, sale, 'Sale (store changed)')


def sync_sale_finance(sale, old_customer_id=None, create_missing=True):
    """
    Bring the records created alongside a sale in line with the sale as it
    is now (after an edit): the customer's Payment, the CustomerLedger SALE
    debit and PAYMENT credit, and the sale's cash flow entry. Previously these
    were only written when the sale was created, so edits made them drift.

    create_missing=False only updates rows that already exist (used when
    correcting historical data, where payments may have been recorded in
    some other way).
    """
    from app.models.customers import Customer, CustomerLedger, Payment
    from app.signals.customers_signals import update_customer_balance

    receipt = sale.receipt_no
    sale_desc = f'Sale (Receipt: {receipt})'
    pay_desc = f'Payment received (Ref: {receipt})'
    affected = {cid for cid in (old_customer_id, sale.customer_id) if cid}

    # Ledger rows/payments under a customer the sale no longer belongs to
    stale = CustomerLedger.objects.filter(description__in=[sale_desc, pay_desc])
    payments = Payment.objects.filter(reference=receipt)
    if sale.customer_id:
        stale = stale.exclude(customer_id=sale.customer_id)
        stale_payments = payments.exclude(customer_id=sale.customer_id)
    else:
        stale_payments = payments
    affected |= set(stale.values_list('customer_id', flat=True))
    affected |= set(stale_payments.values_list('customer_id', flat=True))
    stale.delete()
    stale_payments.delete()  # its post_delete signal finds no ledger row left

    if sale.customer_id:
        # SALE debit = sale total
        entry = CustomerLedger.objects.filter(customer_id=sale.customer_id, transaction_type='SALE',
                                              description=sale_desc).first()
        if entry:
            if entry.debit != sale.total_amount:
                entry.debit = sale.total_amount
                entry.save(update_fields=['debit'])
        elif create_missing:
            CustomerLedger.objects.create(customer_id=sale.customer_id, transaction_type='SALE',
                                          description=sale_desc, debit=sale.total_amount, credit=0,
                                          note=sale.note or '')

        # The sale's own Payment covers what was paid AT the sale. Later
        # customer payments are separate Payments allocated to the sale
        # (PaymentAllocation) and are already included in amount_paid, so
        # they must not be counted again here.
        from django.db.models import Sum
        from app.models.customers import PaymentAllocation
        allocated_later = PaymentAllocation.objects.filter(sale_id=sale.pk).exclude(
            payment__reference=receipt).aggregate(total=Sum('amount'))['total'] or 0
        paid_at_sale = max(int(sale.amount_paid) - int(allocated_later), 0)

        payment = Payment.objects.filter(reference=receipt, customer_id=sale.customer_id).first()
        credit = CustomerLedger.objects.filter(customer_id=sale.customer_id, transaction_type='PAYMENT',
                                               description=pay_desc)
        if paid_at_sale > 0 and sale.payment_method_id:
            if payment:
                if payment.amount != paid_at_sale or payment.payment_method_id != sale.payment_method_id:
                    payment.amount = paid_at_sale
                    payment.payment_method_id = sale.payment_method_id
                    payment.save(update_fields=['amount', 'payment_method'])
                if credit.exists():
                    credit.exclude(credit=paid_at_sale).update(credit=paid_at_sale)
                else:
                    CustomerLedger.objects.create(customer_id=sale.customer_id, transaction_type='PAYMENT',
                                                  description=pay_desc, debit=0, credit=paid_at_sale,
                                                  note=payment.note or '')
            elif create_missing:
                # post_save signal creates the PAYMENT ledger credit
                Payment.objects.create(customer_id=sale.customer_id, amount=paid_at_sale,
                                       payment_method_id=sale.payment_method_id, reference=receipt,
                                       note=f"Payment for sale {receipt}")
        else:
            credit.delete()
            Payment.objects.filter(reference=receipt, customer_id=sale.customer_id).delete()

    # Cash flow recorded for the sale (what was paid at the sale)
    from app.services.cash_flows import sync_sale
    sync_sale(sale)

    for customer in Customer.objects.filter(pk__in=affected):
        update_customer_balance(customer)


def reverse_sale_finance(sale):
    """
    A sale was cancelled: void its money effect with reversing entries
    (history is kept, nothing is deleted). Safe to call more than once.

    - CustomerLedger: ADJUSTMENT credit of the sale total (the customer no
      longer owes it) and, if anything was paid, a REFUND debit of the
      amount paid (it is treated as refunded). Net effect on the customer
      balance: 0.
    - CashFlow: a REFUND entry of what had been paid, dated the cancellation.
    """
    from app.models.customers import Customer, CustomerLedger
    from app.signals.customers_signals import update_customer_balance

    receipt = sale.receipt_no
    if sale.customer_id:
        cancel_desc = f'Sale cancelled (Receipt: {receipt})'
        refund_desc = f'Refund for cancelled sale (Receipt: {receipt})'
        ledger = CustomerLedger.objects.filter(customer_id=sale.customer_id)
        sale_debit = ledger.filter(transaction_type='SALE', description=f'Sale (Receipt: {receipt})').first()
        paid_credit = ledger.filter(transaction_type='PAYMENT', description=f'Payment received (Ref: {receipt})').first()
        if sale_debit and not ledger.filter(description=cancel_desc).exists():
            CustomerLedger.objects.create(customer_id=sale.customer_id, transaction_type='ADJUSTMENT',
                                          description=cancel_desc, debit=0, credit=sale_debit.debit,
                                          note=sale.cancellation_reason or '')
        if paid_credit and paid_credit.credit and not ledger.filter(description=refund_desc).exists():
            CustomerLedger.objects.create(customer_id=sale.customer_id, transaction_type='REFUND',
                                          description=refund_desc, debit=paid_credit.credit, credit=0,
                                          note=sale.cancellation_reason or '')
        customer = Customer.objects.filter(pk=sale.customer_id).first()
        if customer:
            update_customer_balance(customer)

    # Cash flow: a refund of what had been paid, dated the cancellation
    from app.services.cash_flows import sync_sale
    sync_sale(sale)
