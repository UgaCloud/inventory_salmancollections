"""
Sales returns: goods a customer brings back from a sale.

Recording a return (create_return):
  * stock: lines marked restock go back into the sale's store (inventory,
    a batch at the product's latest cost, a 'Returned' stock movement);
    damaged goods are not put back;
  * the sale: what it still owes is reduced first (applied_to_sale);
  * the rest of the value is refunded (refund_method, a REFUND cash flow
    entry) or, for a named customer, kept as credit on their account;
  * customer ledger: an ADJUSTMENT credit of the goods' value and, for a
    refund, a REFUND debit of the money given back (return_ledger_rows,
    also used by rebuild_customer_ledgers);
  * profit (app/services/profit.py): revenue drops by the value returned,
    cost of goods by the cost of the units put back in stock.

delete_return undoes all of it. A sale with returns can't be edited or
cancelled: its lines and totals are what the returns were measured against.
"""
from decimal import Decimal

from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import Sum
from django.utils import timezone

ZERO = Decimal('0')


def returned_quantities(sale):
    """{sale_item_id: quantity already returned (in the line's unit)}."""
    from app.models.transactions import SalesReturnItem
    rows = (SalesReturnItem.objects.filter(sale_item__order=sale).values('sale_item_id')
            .annotate(q=Sum('quantity')))
    return {r['sale_item_id']: r['q'] or 0 for r in rows}


def returnable_lines(sale):
    """
    The sale's live lines with sold, returned and still-returnable quantities.
    A blend is returned whole through its bottle line; its ingredient lines
    (price 0, already mixed) are not returnable on their own.
    """
    done = returned_quantities(sale)
    lines = []
    for item in (sale.items.filter(is_cancelled=False, blend_parent__isnull=True)
                 .select_related('product', 'unit').order_by('id')):
        returned = done.get(item.pk, 0)
        lines.append(dict(item=item, sold=item.quantity, returned=returned,
                          returnable=max(item.quantity - returned, 0), unit_price=Decimal(item.sale_price)))
    return lines


def base_units(item, quantity):
    """Base units for `quantity` of a sale line (in the line's unit)."""
    from app.views.salehelp import sold_base_quantity
    sold = sold_base_quantity(item)
    if not item.quantity:
        return 0
    return (sold * quantity) // item.quantity


def next_reference(day=None):
    from app.models.transactions import SalesReturn
    year = (day or timezone.localdate()).year
    prefix = f'RET{year}-'
    last = (SalesReturn.objects.filter(reference__startswith=prefix).order_by('-reference')
            .values_list('reference', flat=True).first())
    number = int(last.rsplit('-', 1)[1]) + 1 if last else 1
    return f'{prefix}{number:04d}'


def return_ledger_rows(ret):
    """(type, description, debit, credit, note) rows a return puts on the customer's ledger."""
    receipt = ret.sale.receipt_no
    rows = [('ADJUSTMENT', f'Sales return {ret.reference} (Receipt: {receipt})', 0, ret.total, ret.reason or '')]
    if ret.refund_amount:
        rows.append(('REFUND', f'Refund for sales return {ret.reference} (Receipt: {receipt})',
                     ret.refund_amount, 0, ret.reason or ''))
    return rows


def ledger_descriptions(ret):
    return [row[1] for row in return_ledger_rows(ret)]


def _move_stock(product, store, base_qty, sale, note, user):
    """+base_qty puts stock back, -base_qty takes it out again (undoing a return)."""
    from app.models.transactions import Inventory, StockMovement
    from app.services.batches import draw_down_batches
    from app.views.salehelp import create_return_batch
    inventory, _ = Inventory.objects.select_for_update().get_or_create(product=product, store=store)
    inventory.quantity_in_stock += base_qty
    inventory.save()
    if base_qty > 0:
        create_return_batch(product, store, base_qty)
    else:
        draw_down_batches(product, store, -base_qty)
    StockMovement.objects.create(product=product, store=store, transaction_type='Returned', quantity=base_qty,
                                 transaction_id=sale.pk, note=note, units_in_stock=inventory.quantity_in_stock,
                                 user=str(user or ''))


def _refresh_customer(sale):
    if sale.customer_id:
        from app.models.customers import Customer
        from app.signals.customers_signals import update_customer_balance
        update_customer_balance(Customer.objects.get(pk=sale.customer_id))


@transaction.atomic
def create_return(sale, lines, user='', date=None, reason='', settle='refund', refund_method=None):
    """
    lines: [(sale_item, quantity, restock)] with quantity in the line's unit.
    settle: 'refund' (give the money back) or 'credit' (keep it on the
    customer's account); only matters for value beyond what the sale owes.
    """
    from app.models.customers import CustomerLedger
    from app.models.transactions import Sales, SalesReturn, SalesReturnItem

    sale = Sales.objects.select_for_update().get(pk=sale.pk)
    if sale.is_cancelled:
        raise ValidationError(f'Sale {sale.receipt_no} is cancelled: nothing to return.')
    allowed = {l['item'].pk: l for l in returnable_lines(sale)}
    chosen = []
    for item, quantity, restock in lines:
        quantity = int(quantity or 0)
        if quantity <= 0:
            continue
        line = allowed.get(item.pk)
        if line is None:
            raise ValidationError(f'{item.product} is not a line of sale {sale.receipt_no}.')
        if quantity > line['returnable']:
            raise ValidationError(f"Only {line['returnable']} {item.unit} of {item.product} can still be returned.")
        # A returned blend can't go back on the shelf: its contents are mixed
        chosen.append((line['item'], quantity, bool(restock) and not item.is_blend, line['unit_price']))
    if not chosen:
        raise ValidationError('Enter a quantity to return for at least one item.')

    total = sum((price * qty for _, qty, _, price in chosen), ZERO)
    applied = min(total, Decimal(max(sale.balance, 0)))
    rest = total - applied
    if settle == 'credit' and rest and not sale.customer_id:
        raise ValidationError('This sale has no customer to keep credit for: refund the money instead.')
    refund = rest if settle != 'credit' else ZERO
    if refund and refund_method is None:
        raise ValidationError('Choose how the money is refunded.')

    day = date or timezone.localdate()
    ret = SalesReturn.objects.create(
        sale=sale, reference=next_reference(day), date=day, reason=reason or '', total=total,
        applied_to_sale=applied, refund_amount=refund, refund_method=refund_method if refund else None,
        credit_amount=rest - refund, user=str(user or ''))
    for item, qty, restock, price in chosen:
        base = base_units(item, qty)
        SalesReturnItem.objects.create(sales_return=ret, sale_item=item, product=item.product, quantity=qty,
                                       base_quantity=base, unit_price=price, amount=price * qty, restock=restock)
        if restock and base:
            _move_stock(item.product, sale.store, base, sale, f'Sales return {ret.reference} ({sale.receipt_no})', user)

    if applied:
        sale.balance = int(sale.balance - applied)
        sale.status = sale.resolve_status()
        Sales.objects.filter(pk=sale.pk).update(balance=sale.balance, status=sale.status)
    if sale.customer_id:
        for kind, desc, debit, credit, note in return_ledger_rows(ret):
            CustomerLedger.objects.create(customer_id=sale.customer_id, transaction_type=kind, description=desc,
                                          debit=debit, credit=credit, note=note)
        _refresh_customer(sale)
    from app.services.cash_flows import sync_sales_return
    sync_sales_return(ret)
    from app.services import accounting
    accounting.sync_sales_return(ret)
    return ret


@transaction.atomic
def delete_return(ret, user=''):
    """Undo a return: stock back out, the sale owes again, ledger and cash flow entries removed."""
    from app.models.customers import CustomerLedger
    from app.models.transactions import Sales
    from app.services.cash_flows import remove
    sale = Sales.objects.select_for_update().get(pk=ret.sale_id)
    for item in ret.items.select_related('product'):
        if item.restock and item.base_quantity:
            _move_stock(item.product, sale.store, -item.base_quantity, sale,
                        f'Sales return {ret.reference} deleted ({sale.receipt_no})', user)
    if ret.applied_to_sale:
        sale.balance = int(sale.balance + ret.applied_to_sale)
        sale.status = sale.resolve_status()
        Sales.objects.filter(pk=sale.pk).update(balance=sale.balance, status=sale.status)
    if sale.customer_id:
        CustomerLedger.objects.filter(customer_id=sale.customer_id,
                                      description__in=ledger_descriptions(ret)).delete()
    remove('sales_return', ret.pk)
    from app.services import accounting
    accounting.remove('sales_return', ret.pk)
    ret.delete()
    _refresh_customer(sale)
