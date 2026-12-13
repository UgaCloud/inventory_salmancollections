from django.shortcuts import render, redirect, get_object_or_404
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.http import JsonResponse
from django.views.decorators.http import require_GET
from django.db.models import Sum, Q, F
from django.core.paginator import Paginator
from django.utils import timezone
from django.db import transaction
from app.views.salehelp import *
from app.forms.transaction_forms import SalesForm, SalesItemFormSet
from app.selectors.transaction_selectors import *
from app.selectors.sales_selectors import *
from app.models.transactions import *
from app.models.products import *
from app.models.customers import *
from django.core.exceptions import ValidationError
from app.utils.utils import convert_to_base_units
from app.services import blends as blend_service
from app.services import receipts, sale_flow
from app.services.notifications import user_stores

@login_required
def sales_list_view(request):
    # Get filter parameter - default to False (show active sales)
    show_cancelled = request.GET.get('show_cancelled', 'false') == 'true'
    
    # Sales staff see the sales they recorded; admins and managers see all
    from app.services.restock import is_manager
    sees_all = is_manager(request.user)
    visible = Sales.objects.all() if sees_all else Sales.objects.filter(recorded_by=request.user)

    # Get sales based on filter (get_all_sales() leaves cancelled sales out,
    # so the Cancelled view must start from all sales)
    sales = visible.filter(is_cancelled=show_cancelled).order_by('-sale_date', '-created_at')

    # Get counts for statistics
    active_count = visible.filter(is_cancelled=False).count()
    cancelled_count = visible.filter(is_cancelled=True).count()
    
    # Calculate statistics for current view
    total_sales_amount = sales.aggregate(total=Sum('total_amount'))['total'] or 0
    
    if not show_cancelled:
        fulfilled_count = sales.filter(status='FULFILLED').count()
    else:
        fulfilled_count = 0
    
    # Add pagination
    paginator = Paginator(sales, 25)  # Show 25 sales per page
    page_number = request.GET.get('page')
    page_obj = paginator.get_page(page_number)

    context = {
        'sales': page_obj.object_list,  # Use current page objects
        'page_obj': page_obj,
        'show_cancelled': show_cancelled,
        'total_sales_amount': total_sales_amount,
        'fulfilled_count': fulfilled_count,
        'cancelled_count': cancelled_count,
        'active_count': active_count,
        'is_paginated': paginator.count > 25,
        'own_sales_only': not sees_all,
    }

    return render(request, 'sales/sales_list.html', context)



def sale_products():
    """Active products for the Record Sale dropdown, with what they fit (product.fits)."""
    from app.services.compatibility import prefetch
    return Product.objects.filter(is_active=True).prefetch_related(prefetch()).order_by('name')


def sale_page_context(form, formset, sale=None, blends_json='', credit_refused=False):
    """Context for the Record/Edit Sale page (sales/record_sales.html)."""
    from app.models.customers import Customer
    context = {
        # Payment is taken by the cashier: no payment fields on the page
        'pay_later': (sale.stage == Sales.AWAITING_PAYMENT) if sale is not None and sale.pk
                     else sale_flow.approval_on(),
        'form': form,
        'formset': formset,
        'products': sale_products(),
        'units': UnitOfMeasure.objects.all().order_by('name'),
        # Customers with a credit limit: owed and limit, for the hint under Customer
        'customer_credit': {
            str(c['pk']): {'owed': float(c['balance'] or 0), 'limit': c['credit_limit']}
            for c in Customer.objects.filter(credit_limit__isnull=False).values('pk', 'balance', 'credit_limit')},
        'credit_refused': credit_refused,
    }
    if sale is not None:
        context['sale'] = sale
        if sale.pk:
            # Shown read-only with a Remove box even if blends were switched off since
            context['existing_blends'] = blend_service.sale_blends(sale)
    if blend_service.blends_enabled():
        context['blend_setup'] = blend_service.blend_setup()
        context['blends_json'] = blends_json or ''
    return context


class CreditLimitExceeded(Exception):
    pass


def _override_offer(request):
    """'admin' when the user may tick Allow over the credit limit, else 'staff'."""
    from app.services.daily_cash import is_admin_user
    return 'admin' if is_admin_user(request.user) else 'staff'


def credit_refusal(request, customer, unpaid, replacing=0):
    """The credit-limit message if this sale must be refused, else None.
    Admins can let it through by ticking "Allow over the credit limit"."""
    from app.services.daily_cash import is_admin_user
    from app.services.receivables import check_credit
    problem = check_credit(customer, unpaid, replacing)
    if problem is None:
        return None
    if request.POST.get('override_credit_limit') and is_admin_user(request.user):
        messages.warning(request, f'Allowed over the credit limit: {problem}')
        return None
    if is_admin_user(request.user):
        problem += ' As an admin you can tick "Allow over the credit limit" and save again.'
    return problem


def show_messages(request, errors):
    for error in errors:
        messages.error(request, error)


@login_required
def record_sales_view(request):
    if request.method == 'POST':
        form = SalesForm(request.POST)
        formset = SalesItemFormSet(request.POST, queryset=SalesItem.objects.none())
        blends_json = request.POST.get('blends', '')
        blend_specs, blend_errors = blend_service.build_blends(blends_json)

        # values come as strings → cast to int
        total_amount = int(float(request.POST.get('total_amount', 0)))
        amount_paid = int(float(request.POST.get('amount_paid', 0)))
        amount_received = int(float(request.POST.get('amount_received', 0)))
        
        pay_later = sale_flow.approval_on()
        if pay_later:
            # The cashier takes the money (app/services/sale_flow.py)
            amount_paid = amount_received = 0

        if form.is_valid() and formset.is_valid() and not blend_errors:
            sale_data = form.save(commit=False)

            # Money comes from the lines (and the blends' fixed prices), not
            # the browser's total_amount
            total_amount = formset_lines_total(formset) + blend_service.blends_total(blend_specs)
            amount_paid = min(max(amount_paid, 0), total_amount)
            balance = total_amount - amount_paid

            # With the cashier step the credit limit is checked when paying
            refusal = None if pay_later else credit_refusal(request, sale_data.customer, balance)
            if refusal:
                messages.error(request, refusal)
                return render(request, 'sales/record_sales.html',
                              sale_page_context(form, formset, blends_json=blends_json, credit_refused=_override_offer(request)))

            # ---- stock validation (base units, lines and blends together) ----
            has_stock_errors = not validate_sale_lines_stock(
                request, formset, sale_data.store, extra=blend_service.stock_needed(blend_specs))

            if has_stock_errors:
                return render(request, 'sales/record_sales.html',
                              sale_page_context(form, formset, blends_json=blends_json))

            try:
                with transaction.atomic():
                    # ---- create sale ----
                    sale = Sales(
                        receipt_no=sale_data.receipt_no,
                        store=sale_data.store,
                        customer=sale_data.customer,
                        total_amount=total_amount,
                        amount_paid=amount_paid,
                        balance=balance,  # This is the key field that determines status
                        amount_received=amount_received,
                        change=0 if pay_later else sale_data.change,
                        payment_method=None if pay_later else sale_data.payment_method,
                        note=sale_data.note,
                        recorded_by=request.user,
                        stage=Sales.AWAITING_PAYMENT if pay_later else '',
                    )
                    sale.save()  # Status will be auto-calculated in the save() method

                    # ---- save items ----
                    sale_items = formset.save(commit=False)
                    for item in sale_items:
                        item.order = sale
                        item.save()
                    for spec in blend_specs:
                        blend_service.save_blend(sale, spec)

                    # Recompute from the saved lines (caps overpayment as change)
                    sale.apply_payment(amount_paid, amount_received)
                    amount_paid = sale.amount_paid
                    
                    # ---- CRITICAL FIX: Create Payment record if amount_paid > 0 ----
                    if amount_paid > 0 and sale.payment_method and sale.customer:
                        Payment.objects.create(
                            customer=sale.customer,
                            amount=amount_paid,
                            payment_method=sale.payment_method,
                            reference=sale.receipt_no,
                            note=f"Payment for sale {sale.receipt_no}",
                            payment_date=timezone.now()
                        )
                        # Signal will automatically create ledger entry for this payment

            except Exception as e:
                messages.error(request, f"Failed to save sale: {e}")
                return render(request, 'sales/record_sales.html',
                              sale_page_context(form, formset, blends_json=blends_json))

            receipts.print_next_page(request, sale)          # receipt, or order slip when unpaid
            if pay_later:
                messages.success(request, f"Sale #{sale.receipt_no} saved ({sale.total_amount:,}). "
                                          "Send the customer to the cashier to pay; the items are "
                                          "handed over once the cashier approves it.")
                return redirect('sales_detail', pk=sale.pk)
            messages.success(
                request,
                f"Sale #{sale.receipt_no} created successfully "
                f"with status: {sale.get_status_display()}."
            )
            return redirect('sales_list')

        # ---- form errors ----
        for field, errors in form.errors.items():
            for error in errors:
                messages.error(request, f"{field}: {error}")

        for item_form in formset:
            for field, errors in item_form.errors.items():
                for error in errors:
                    messages.error(
                        request,
                        f"Item {item_form.prefix} - {field}: {error}"
                    )
        show_messages(request, blend_errors)
        return render(request, 'sales/record_sales.html',
                      sale_page_context(form, formset, blends_json=blends_json))

    form = SalesForm()
    formset = SalesItemFormSet(queryset=SalesItem.objects.none())
    return render(request, 'sales/record_sales.html', sale_page_context(form, formset))


# def update_inventory_after_sale(sale, sale_items):
#     """
#     Update inventory after a successful sale
#     """
#     try:
#         with transaction.atomic():
#             for item in sale_items:
#                 # Get inventory for this product in this store
#                 inventory, created = Inventory.objects.get_or_create(
#                     product=item.product,
#                     store=sale.store,
#                     defaults={'quantity_in_stock': 0}
#                 )
                
#                 # Deduct sold quantity from inventory
#                 old_stock = inventory.quantity_in_stock
#                 inventory.quantity_in_stock = F('quantity_in_stock') - item.quantity
#                 inventory.save()
#                 inventory.refresh_from_db()
                
#                 # Create stock movement record
#                 StockMovement.objects.create(
#                     product=item.product,
#                     store=sale.store,
#                     transaction_type='SALE',
#                     quantity=-item.quantity,  # Negative for deduction
#                     transaction_id=sale.id,
#                     note=f"Sale #{sale.receipt_no}",
#                     units_in_stock=inventory.quantity_in_stock,
#                     user=str(sale.recorded_by)
#                 )
                
#                 # Update inventory batches using FIFO
#                 update_inventory_batches_after_sale(item.product, sale.store, item.quantity)
                
#     except Exception as e:
#         raise Exception(f"Inventory update failed: {str(e)}")

def update_inventory_batches_after_sale(product, store, quantity_sold):
    """
    Update inventory batches using FIFO method
    """
    # Get non-expired batches ordered by expiry date (FIFO)
    batches = InventoryBatch.objects.filter(
        product=product,
        store=store,
        remaining_quantity__gt=0
    ).filter(Q(expiry_date__isnull=True) | Q(expiry_date__gte=timezone.localdate()))
    
    batches = batches.order_by('expiry_date', 'received_date')
    
    remaining_to_deduct = quantity_sold
    
    for batch in batches:
        if remaining_to_deduct <= 0:
            break
            
        if batch.remaining_quantity >= remaining_to_deduct:
            batch.remaining_quantity = F('remaining_quantity') - remaining_to_deduct
            batch.save()
            remaining_to_deduct = 0
        else:
            remaining_to_deduct -= batch.remaining_quantity
            batch.remaining_quantity = 0
            batch.save()




@login_required
def sales_detail_view(request, pk):
    sale = get_object_or_404(Sales, pk=pk)
    items = get_sales_items_for_sale(sale)
    
    # Get stock movement records for this sale (for cancelled sales)
    stock_movements = []
    if sale.is_cancelled:
        stock_movements = StockMovement.objects.filter(
            transaction_id=sale.id,
            transaction_type__in=['SALE', 'CANCELLATION']
        ).order_by('-timestamp')
    
    context = {
        'sale': sale,
        'items': items,  # every line, ingredients included (stock returns)
        # The receipt: normal lines and blend bottles, ingredients nested
        'receipt_items': (items.filter(blend_parent__isnull=True).order_by('id')
                          .select_related('product', 'unit')
                          .prefetch_related('blend_ingredients__product', 'blend_ingredients__unit')),
        'stock_movements': stock_movements,
        'returns': sale.returns.prefetch_related('items__product', 'items__sale_item__unit'),
        'can_take_payment': sale_flow.can_take_payment(request.user),
        'print_url': receipts.url(sale, auto=True) if receipts.can_print(sale) else None,
        'print_label': 'Print order slip' if receipts.kind_for(sale) == 'slip' else 'Print receipt',
        'can_dispatch': (sale.stage == Sales.READY and sale_flow.can_dispatch(request.user)
                         and user_stores(request.user).filter(pk=sale.store_id).exists()),
    }
    return render(request, 'sales/sales_detail.html', context)


def _block_if_returned(request, sale, action):
    """A sale with returns keeps its lines and totals: returns were measured against them."""
    refs = list(sale.returns.values_list('reference', flat=True))
    if refs:
        messages.error(request, f"Sale #{sale.receipt_no} can't be {action}: it has returns ({', '.join(refs)}). "
                                f"Delete the returns first, or record a further return instead.")
        return True
    return False


@login_required
def sales_update_view(request, pk):
    sale = get_object_or_404(Sales, pk=pk)
    
    # Don't allow updating cancelled sales
    if sale.is_cancelled:
        messages.error(request, f"Cannot update cancelled sale #{sale.receipt_no}.")
        return redirect('sales_list')
    if _block_if_returned(request, sale, 'edited'):
        return redirect('sales_detail', pk=pk)

    # The formset edits normal lines only; a blend is kept, removed (whole)
    # or added, never edited in place
    lines = blend_service.normal_lines(sale)
    
    if request.method == 'POST':
        form = SalesForm(request.POST, instance=sale)
        formset = SalesItemFormSet(request.POST, instance=sale, queryset=lines)
        blends_json = request.POST.get('blends', '')
        blend_specs, blend_errors = blend_service.build_blends(blends_json)
        existing_blend_ids = set(blend_service.sale_blends(sale).values_list('pk', flat=True))
        remove_blend_ids = {int(x) for x in request.POST.getlist('remove_blend') if x.isdigit()} & existing_blend_ids
        
        amount_paid = int(float(request.POST.get('amount_paid', 0) or 0))
        amount_received = request.POST.get('amount_received')
        amount_received = int(float(amount_received)) if amount_received not in (None, '') else None
        pay_later = sale.stage == Sales.AWAITING_PAYMENT
        if pay_later:
            # Still to be paid at the cashier
            amount_paid, amount_received = 0, 0
        old_customer_id = sale.customer_id
        old_receipt_no = sale.receipt_no
        old_unpaid = sale.balance
        
        if form.is_valid() and formset.is_valid() and not blend_errors:
            sale = form.save(commit=False)
            # A blank receipt_no would make save() generate a new number and
            # orphan the sale's Payment/ledger/cash-flow rows
            if not sale.receipt_no:
                sale.receipt_no = old_receipt_no

            # Validate stock availability for updates (base units, adding back
            # what this sale's editable lines and removed blends already hold)
            has_stock_errors = not validate_sale_lines_stock(
                request, formset, sale.store, sale_pk=sale.pk,
                extra=blend_service.stock_needed(blend_specs),
                kept_blend_ids=existing_blend_ids - remove_blend_ids)

            if has_stock_errors:
                return render(request, 'sales/record_sales.html',
                              sale_page_context(form, formset, sale=sale, blends_json=blends_json))
            
            try:
                with transaction.atomic():
                    # Money fields are recomputed from the lines after they
                    # are saved (apply_payment below)
                    # Set recorded_by to current user (or keep original if not changing)
                    sale.recorded_by = request.user

                    # Store changed: move what every existing line holds from
                    # the old store to the new one BEFORE saving lines. The
                    # formset only re-saves edited lines, so unchanged lines
                    # would otherwise stay deducted from the old store. Edits
                    # and deletes below then adjust against the new store.
                    old_store_id = Sales.objects.filter(pk=sale.pk).values_list('store_id', flat=True).first()
                    if old_store_id and old_store_id != sale.store_id:
                        move_sale_stock_to_store(sale, old_store_id, sale.store)

                    sale.save()  # Status will be updated here
                    
                    # Save sale items
                    sale_items = formset.save(commit=False)
                    for item in sale_items:
                        item.order = sale
                        item.save()
                    
                    # Delete removed items
                    for obj in formset.deleted_objects:
                        obj.delete()

                    # Removed blends: deleting the bottle line deletes its
                    # ingredients too; the delete signal returns their stock
                    for bottle_line in SalesItem.objects.filter(pk__in=remove_blend_ids):
                        bottle_line.delete()
                    for spec in blend_specs:
                        blend_service.save_blend(sale, spec)

                    # Totals from the saved lines; then bring Payment, ledger
                    # and cash flow in line with the edited sale
                    sale.apply_payment(amount_paid, amount_received)
                    # Credit limit on what the edited sale leaves owing (its
                    # old unpaid part is already in the customer's balance)
                    if sale.customer_id and not pay_later:
                        from app.models.customers import Customer
                        customer = Customer.objects.get(pk=sale.customer_id)
                        refusal = credit_refusal(request, customer, sale.balance,
                                                 replacing=old_unpaid if old_customer_id == sale.customer_id else 0)
                        if refusal:
                            raise CreditLimitExceeded(refusal)
                    sync_sale_finance(sale, old_customer_id=old_customer_id)
                    
                    # NOTE: Inventory updates are now handled by signals
                    # When SalesItems are saved/deleted, signals will automatically
                    # update inventory accordingly
                    
            except CreditLimitExceeded as e:
                messages.error(request, str(e))
                return render(request, 'sales/record_sales.html',
                              sale_page_context(form, formset, sale=sale, blends_json=blends_json,
                                                credit_refused=_override_offer(request)))
            except Exception as e:
                messages.error(request, f"Failed to update sale: {e}")
                return render(request, 'sales/record_sales.html',
                              sale_page_context(form, formset, sale=sale, blends_json=blends_json))
            
            messages.success(request, f'Sale #{sale.receipt_no} updated successfully. Status: {sale.get_status_display()}')
            return redirect('sales_list')

        # Display form errors
        for field, errors in form.errors.items():
            for error in errors:
                messages.error(request, f"{field}: {error}")

        for item_form in formset:
            for field, errors in item_form.errors.items():
                for error in errors:
                    messages.error(
                        request,
                        f"Item {item_form.prefix} - {field}: {error}"
                    )
        show_messages(request, blend_errors)
        return render(request, 'sales/record_sales.html',
                      sale_page_context(form, formset, sale=sale, blends_json=blends_json))

    form = SalesForm(instance=sale)
    formset = SalesItemFormSet(instance=sale, queryset=lines)
    return render(request, 'sales/record_sales.html', sale_page_context(form, formset, sale=sale))




@login_required
def sales_delete_view(request, pk):
    sale = get_object_or_404(Sales, pk=pk)

    # Only allow deletion via POST so links/prefetches can't delete sales.
    if request.method != 'POST':
        return redirect('sales_detail', pk=pk)

    # Cancelled sales are kept for audit; their stock was already returned.
    if sale.is_cancelled:
        messages.error(request, f"Sale #{sale.receipt_no} is cancelled and cannot be deleted.")
        return redirect('sales_detail', pk=pk)
    if _block_if_returned(request, sale, 'deleted'):
        return redirect('sales_detail', pk=pk)

    receipt_no = sale.receipt_no
    with transaction.atomic():
        sale.delete()  # SalesItem post_delete signal returns stock (base units)
    messages.success(request, f'Sale #{receipt_no} deleted successfully.')

    return redirect('sales_list')

@login_required
@transaction.atomic
def cancel_sale_view(request, pk):
    """
    Cancel a sale and return stock to inventory
    """
    sale = get_object_or_404(Sales, pk=pk)
    
    # Check if sale is already cancelled
    if sale.is_cancelled:
        messages.warning(request, f"Sale #{sale.receipt_no} is already cancelled.")
        return redirect('sales_list')
    
    if _block_if_returned(request, sale, 'cancelled'):
        return redirect('sales_detail', pk=pk)

    if request.method == 'POST':
        reason = request.POST.get('reason', '').strip()
        
        if not reason:
            messages.error(request, "Please provide a reason for cancellation.")
            return redirect('sales_detail', pk=pk)
        
        try:
            # Use the model's cancel_sale method
            success, message = sale.cancel_sale(request.user, reason)
            
            if success:
                messages.success(request, message)
            else:
                messages.error(request, message)
                
        except Exception as e:
            messages.error(request, f"Failed to cancel sale: {str(e)}")
        
        return redirect('sales_list')
    
    # If GET request, redirect to detail page
    return redirect('sales_detail', pk=pk)


def validate_sale_lines_stock(request, formset, store, sale_pk=None, extra=None, kept_blend_ids=()):
    """
    Check every sale line against available stock, comparing in BASE UNITS
    (e.g. 2 Cartons x CF 10 = 20 Pieces), never the raw UI quantity.

    - Lines for the same product are summed before checking.
    - When editing (sale_pk given), stock already held by the sale's saved
      lines is added back, but only if the sale stays in the same store.

    - extra: product_id -> base units also needed (new blends).
    - kept_blend_ids: blends of the sale that stay as they are; what they
      hold is neither requested nor added back.

    Adds an error message for each problem and returns True if all lines fit.
    """
    requested = {}   # product_id -> requested base units
    products = {}
    ok = True

    for item_form in formset:
        if not item_form.is_valid() or not item_form.cleaned_data:
            continue
        if item_form.cleaned_data.get('DELETE', False):
            continue
        product = item_form.cleaned_data.get('product')
        quantity = item_form.cleaned_data.get('quantity')
        unit = item_form.cleaned_data.get('unit')
        if not (product and quantity and unit):
            continue
        try:
            base_qty = convert_to_base_units(product, unit, quantity)
        except ValidationError as e:
            messages.error(request, f"{product.name}: {' '.join(e.messages)}")
            ok = False
            continue
        requested[product.id] = requested.get(product.id, 0) + base_qty
        products[product.id] = product

    for product_id, base_qty in (extra or {}).items():
        requested[product_id] = requested.get(product_id, 0) + base_qty
        if product_id not in products:
            products[product_id] = Product.objects.get(pk=product_id)

    held = {}
    if sale_pk:
        original_store_id = Sales.objects.filter(pk=sale_pk).values_list('store_id', flat=True).first()
        if original_store_id == store.id:
            for row in (SalesItem.objects
                        .filter(order_id=sale_pk, is_cancelled=False)
                        .exclude(Q(pk__in=kept_blend_ids) | Q(blend_parent_id__in=kept_blend_ids))
                        .values('product_id')
                        .annotate(total=Sum('base_quantity'))):
                held[row['product_id']] = row['total'] or 0

    for product_id, base_qty in requested.items():
        available = get_available_stock_for_product(product_id, store.id) + held.get(product_id, 0)
        if base_qty > available:
            product = products[product_id]
            base_unit = product.get_base_unit()
            unit_name = base_unit.name if base_unit else 'base units'
            messages.error(
                request,
                f"Insufficient stock for {product.name}. "
                f"Available: {available} {unit_name}, Requested: {base_qty} {unit_name}."
            )
            ok = False

    return ok


# Helper function to get available stock
def get_available_stock_for_product(product_id, store_id):
    """
    Calculate available stock for a product in a specific store
    """
    try:
        # Get physical stock from Inventory
        inventory = Inventory.objects.filter(
            product_id=product_id,
            store_id=store_id
        ).first()
        
        physical_stock = inventory.quantity_in_stock if inventory else 0
        
        # Calculate committed stock from pending/in-transit transfers
        committed_stock = StockTransferItem.objects.filter(
            product_id=product_id,
            stock_transfer__from_store_id=store_id,
            stock_transfer__status__in=['pending', 'in_transit']
        ).aggregate(committed=Sum('base_quantity'))['committed'] or 0
        
        # Calculate committed stock from pending sales (excluding current sale)
        # pending_sales_stock = SalesItem.objects.filter(
        #     product_id=product_id,
        #     order__store_id=store_id,
        #     order__status__in=['PENDING', 'PARTIALLY_PAID'],
        #     order__is_cancelled=False  # Exclude cancelled sales
        # ).aggregate(committed=Sum('quantity'))['committed'] or 0
        
        available_stock = max(0, physical_stock - committed_stock)
        
        return available_stock
        
    except Exception as e:
        print(f"Error calculating available stock: {e}")
        return 0

# API endpoint for product stock and price information
@login_required
@require_GET
def get_product_stock_info(request, product_id):
    """
    API endpoint to get product stock information and unit prices
    """
    store_id = request.GET.get('store_id')
    
    if not store_id:
        return JsonResponse({
            'success': False,
            'error': 'Store ID is required',
            'available_stock': 0,
            'physical_stock': 0,
            'committed_stock': 0,
            'unit_prices': []
        })
    
    try:
        product = Product.objects.get(id=product_id)
        
        # Get physical stock from Inventory
        inventory = Inventory.objects.filter(
            product=product,
            store_id=store_id
        ).first()
        
        physical_stock = inventory.quantity_in_stock if inventory else 0
        
        # Calculate committed stock from pending/in-transit transfers
        committed_transfer_stock = StockTransferItem.objects.filter(
            product=product,
            stock_transfer__from_store_id=store_id,
            stock_transfer__status__in=['in_transit']
        ).aggregate(committed=Sum('base_quantity'))['committed'] or 0
        
        committed_stock = committed_transfer_stock

        available_stock = max(0, physical_stock - committed_stock)
        
        # Get unit prices with conversion factors
        unit_prices = []
        rows = list(product.unit_prices.select_related('unit'))  # by CF, Retail before Wholesale
        two_levels = {r.unit_id for r in rows if r.price_level != 'RETAIL'} & {r.unit_id for r in rows if r.price_level == 'RETAIL'}
        for up in rows:
            unit_prices.append({
                'unit_id': up.unit.id,
                'unit_name': up.unit.name,
                # "Carton" when it has one price; "Carton - Retail" / "Carton - Wholesale" when it has both
                'label': (f"{up.unit.name} - {up.get_price_level_display()}"
                          if up.unit_id in two_levels or up.price_level != 'RETAIL' else up.unit.name),
                'price_level': up.price_level,
                'abbreviation': up.unit.abbreviation,
                'price': str(up.price),
                'conversion_factor': up.conversion_factor
            })
        
        return JsonResponse({
            'success': True,
            'available_stock': available_stock,
            'physical_stock': physical_stock,
            'committed_stock': committed_stock,
            'unit_prices': unit_prices,
            'product_name': product.name,
            'product_sku': product.sku,
            'store_id': store_id
        })
        
    except Product.DoesNotExist:
        return JsonResponse({
            'success': False,
            'error': 'Product not found',
            'available_stock': 0,
            'unit_prices': []
        }, status=404)
    except Exception as e:
        print(f"Error in get_product_stock_info: {e}")
        return JsonResponse({
            'success': False,
            'error': str(e),
            'available_stock': 0,
            'unit_prices': []
        }, status=500)


@login_required
@require_GET
def get_product_by_barcode(request):
    barcode = request.GET.get('barcode', '').strip()
    if not barcode:
        return JsonResponse({'success': False, 'error': 'Barcode is required'}, status=400)

    product = Product.objects.filter(
        is_active=True
    ).filter(
        Q(barcode=barcode) | Q(sku=barcode)
    ).first()

    if not product:
        return JsonResponse({'success': False, 'error': 'No product found for this barcode'}, status=404)

    return JsonResponse({
        'success': True,
        'product': {
            'id': product.id,
            'name': product.name,
            'sku': product.sku,
            'barcode': product.barcode,
        }
    })

# API endpoint for product autocomplete
@login_required
@require_GET
def product_autocomplete(request):
    """
    API endpoint for product autocomplete search
    """
    query = request.GET.get('term', '')
    store_id = request.GET.get('store_id', '')
    
    # Base queryset
    products_qs = Product.objects.filter(is_active=True)
    
    # Apply search filter
    if query:
        products_qs = products_qs.filter(
            Q(name__icontains=query) | 
            Q(sku__icontains=query) | 
            Q(barcode__icontains=query)
        )
    
    # Limit results
    products_qs = products_qs[:20]
    
    results = []
    for product in products_qs:
        # Get available stock for the store if store_id is provided
        available_stock = None
        if store_id:
            available_stock = get_available_stock_for_product(product.id, store_id)
        
        # Get default unit price
        default_unit_price = product.unit_prices.order_by('id').first()
        default_price = default_unit_price.price if default_unit_price else 0
        
        results.append({
            'id': product.id,
            'label': f"{product.name} ({product.sku})",
            'value': product.name,
            'sku': product.sku,
            'barcode': product.barcode or '',
            'default_price': str(default_price),
            'available_stock': available_stock,
            'has_stock': available_stock > 0 if available_stock is not None else True
        })
    
    return JsonResponse(results, safe=False)

# API endpoint to get all products for dropdown
@login_required
@require_GET
def get_products_list(request):
    """
    API endpoint to get all active products for dropdown
    """
    try:
        products = Product.objects.filter(is_active=True).order_by('name')
        
        product_list = []
        for product in products:
            product_list.append({
                'id': product.id,
                'name': product.name,
                'sku': product.sku,
                'barcode': product.barcode,
                'category': product.category.name if product.category else '',
                'brand': product.brand or ''
            })
        
        return JsonResponse({
            'success': True,
            'products': product_list,
            'count': len(product_list)
        })
        
    except Exception as e:
        return JsonResponse({
            'success': False,
            'error': str(e),
            'products': []
        }, status=500)

# API endpoint to get all units for dropdown
@login_required
@require_GET
def get_units_list(request):
    """
    API endpoint to get all units of measure for dropdown
    """
    try:
        units = UnitOfMeasure.objects.all().order_by('name')
        
        unit_list = []
        for unit in units:
            unit_list.append({
                'id': unit.id,
                'name': unit.name,
                'abbreviation': unit.abbreviation
            })
        
        return JsonResponse({
            'success': True,
            'units': unit_list,
            'count': len(unit_list)
        })
        
    except Exception as e:
        return JsonResponse({
            'success': False,
            'error': str(e),
            'units': []
        }, status=500)

# API endpoint to validate sale before submission
@login_required
@require_GET
def validate_sale_stock(request):
    """
    API endpoint to validate stock availability before sale submission
    """
    try:
        store_id = request.GET.get('store_id')
        items_json = request.GET.get('items', '[]')
        
        if not store_id:
            return JsonResponse({
                'success': False,
                'error': 'Store ID is required'
            })
        
        import json
        items = json.loads(items_json)
        
        validation_results = []
        all_valid = True
        
        for item in items:
            product_id = item.get('product_id')
            quantity = item.get('quantity', 0)
            unit_id = item.get('unit_id')

            if product_id and quantity > 0:
                available_stock = get_available_stock_for_product(product_id, store_id)

                # Compare in BASE UNITS: convert when the unit is known
                base_quantity = quantity
                if unit_id:
                    unit_price = ProductUnitPrice.objects.filter(
                        product_id=product_id, unit_id=unit_id
                    ).first()
                    if unit_price:
                        base_quantity = int(quantity * unit_price.conversion_factor)

                is_valid = base_quantity <= available_stock
                all_valid = all_valid and is_valid

                validation_results.append({
                    'product_id': product_id,
                    'quantity': quantity,
                    'base_quantity': base_quantity,
                    'available_stock': available_stock,
                    'is_valid': is_valid,
                    'message': f"Available: {available_stock}, Requested: {base_quantity} (base units)"
                })
        
        return JsonResponse({
            'success': True,
            'all_valid': all_valid,
            'validation_results': validation_results
        })
        
    except Exception as e:
        return JsonResponse({
            'success': False,
            'error': str(e)
        }, status=500)

# API endpoint to get product details
@login_required
@require_GET
def get_product_details(request, product_id):
    """
    API endpoint to get detailed product information
    """
    try:
        product = Product.objects.get(id=product_id)
        
        # Get all unit prices
        unit_prices = []
        rows = list(product.unit_prices.select_related('unit'))  # by CF, Retail before Wholesale
        two_levels = {r.unit_id for r in rows if r.price_level != 'RETAIL'} & {r.unit_id for r in rows if r.price_level == 'RETAIL'}
        for up in rows:
            unit_prices.append({
                'unit_id': up.unit.id,
                'unit_name': up.unit.name,
                # "Carton" when it has one price; "Carton - Retail" / "Carton - Wholesale" when it has both
                'label': (f"{up.unit.name} - {up.get_price_level_display()}"
                          if up.unit_id in two_levels or up.price_level != 'RETAIL' else up.unit.name),
                'price_level': up.price_level,
                'abbreviation': up.unit.abbreviation,
                'price': str(up.price),
                'conversion_factor': up.conversion_factor
            })
        
        # Get stock information for all stores
        stock_by_store = []
        for inventory in product.inventories.all():
            store = inventory.store
            available_stock = get_available_stock_for_product(product.id, store.id)
            
            stock_by_store.append({
                'store_id': store.id,
                'store_name': store.name,
                'physical_stock': inventory.quantity_in_stock,
                'available_stock': available_stock,
                'reorder_level': inventory.reorder_level
            })
        
        return JsonResponse({
            'success': True,
            'product': {
                'id': product.id,
                'name': product.name,
                'sku': product.sku,
                'barcode': product.barcode,
                'brand': product.brand,
                'category': product.category.name if product.category else '',
                'description': product.description or '',
                'is_active': product.is_active
            },
            'unit_prices': unit_prices,
            'stock_by_store': stock_by_store,
            'total_stock': product.total_stock
        })
        
    except Product.DoesNotExist:
        return JsonResponse({
            'success': False,
            'error': 'Product not found'
        }, status=404)
    except Exception as e:
        return JsonResponse({
            'success': False,
            'error': str(e)
        }, status=500)
 
        
        
        
        
        
        
        
        
        
        
        
        
        
        
        
        
        
        
        
        
        
        
        
        
        
        
        
        
        
        
        
        
        
        
        