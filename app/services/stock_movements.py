"""
Readable labels and links for StockMovement rows (product Transaction History).

StockMovement.transaction_type is stored inconsistently by the code paths that
write it: sales and purchase orders both use 'IN' / 'OUT' (told apart by the
note), transfers use 'stock_transfer_*', and older rows use 'SALE', 'OUT-' and
so on. transaction_id points at the sale, purchase order, transfer or
adjustment, depending on that source. This module works out which, so the page
can show "Sale MAI2026-0009" with a link instead of "OUT 52".
"""
from django.urls import reverse

# source -> (label for stock in, label for stock out, badge colour)
_SOURCES = {
    'purchase': ('Purchase', 'Purchase reversed', 'primary'),
    'sale': ('Sale returned', 'Sale', 'success'),
    'sale_cancel': ('Sale cancelled', 'Sale', 'secondary'),
    'sale_return': ('Sales return', 'Sales return deleted', 'success'),
    'transfer': ('Transfer in', 'Transfer out', 'info'),
    'transfer_reversal': ('Transfer reversed', 'Transfer reversed', 'info'),
    'adjustment': ('Adjustment (+)', 'Adjustment (−)', 'warning'),
    'opening': ('Opening stock', 'Opening stock', 'dark'),
    'removed': ('Inventory removed', 'Inventory removed', 'danger'),
}


def _source(movement):
    kind = (movement.transaction_type or '').strip()
    note = (movement.note or '').strip().lower()
    upper = kind.upper()
    if kind == 'Initial Stock':
        return 'opening'
    if kind == 'Removed':
        return 'removed'
    if upper.startswith('STOCK_TRANSFER_REVERSAL'):
        return 'transfer_reversal'
    if upper.startswith('STOCK_TRANSFER'):
        return 'transfer'
    if upper == 'ADJUSTMENT':
        return 'adjustment'
    if upper == 'RETURNED':
        return 'sale_return'
    if upper == 'CANCELLATION':
        return 'sale_cancel'
    if upper == 'SALE':
        return 'sale'
    if upper in ('IN', 'OUT', 'OUT-'):
        return 'purchase' if note.startswith('purchase') else 'sale'
    return None


def describe_movements(movements):
    """
    Return the movements as a list, each with extra attributes for display:
    label, badge, reference (text) and reference_url (or None).
    """
    from app.models.transactions import PurchaseOrder, Sales, StockAdjustment, StockTransfer

    movements = list(movements)
    for m in movements:
        m.source = _source(m)

    def ids(*sources):
        return {m.transaction_id for m in movements if m.source in sources and m.transaction_id}

    receipts = dict(Sales.objects.filter(id__in=ids('sale', 'sale_cancel', 'sale_return')).values_list('id', 'receipt_no'))
    adjustments = dict(StockAdjustment.objects.filter(id__in=ids('adjustment')).values_list('id', 'reference'))
    orders = set(PurchaseOrder.objects.filter(id__in=ids('purchase')).values_list('id', flat=True))
    transfers = set(StockTransfer.objects.filter(
        id__in=ids('transfer', 'transfer_reversal')).values_list('id', flat=True))

    for m in movements:
        tid = m.transaction_id
        if m.source in _SOURCES:
            in_label, out_label, m.badge = _SOURCES[m.source]
            m.label = in_label if m.quantity >= 0 else out_label
        else:
            m.label, m.badge = (m.transaction_type or 'Other'), 'secondary'

        m.reference, m.reference_url = '', None
        if not tid:
            continue
        if m.source in ('sale', 'sale_cancel', 'sale_return'):
            if tid in receipts:
                m.reference = receipts[tid] or f'Sale #{tid}'
                m.reference_url = reverse('sales_detail', args=[tid])
            else:
                m.reference = f'Sale #{tid} (deleted)'
        elif m.source == 'purchase':
            m.reference = f'PO #{tid}'
            if tid in orders:
                m.reference_url = reverse('purchase_order_detail', args=[tid])
            else:
                m.reference += ' (deleted)'
        elif m.source in ('transfer', 'transfer_reversal'):
            m.reference = f'Transfer #{tid}'
            if tid in transfers:
                m.reference_url = reverse('stock_transfer_detail', args=[tid])
            else:
                m.reference += ' (deleted)'
        elif m.source == 'adjustment':
            if tid in adjustments:
                m.reference = adjustments[tid] or f'Adjustment #{tid}'
                m.reference_url = reverse('stock_adjustment_detail', args=[tid])
            else:
                m.reference = f'Adjustment #{tid} (deleted)'
        else:
            m.reference = f'#{tid}'
    return movements


def stock_chart_data(product, store=None, date_from=None, date_to=None, today=None):
    """
    Data for the product details page's two charts, following the same store /
    date filters as the Transaction History table. Quantities are base units.

    level: the stock balance after each movement, as a step line. Balances are
    kept per store (StockMovement.units_in_stock), so for all stores each store's
    last balance is carried forward and summed. A range that starts after the
    first movement starts from the balance at that moment.

    flow: stock in vs stock out per week (ranges up to ~4 months) or month.
    With all stores, transfers between stores are left out - they move stock
    around without changing the total.
    """
    from datetime import date, datetime, time, timedelta
    from django.utils import timezone

    today = today or timezone.localdate()
    tz = timezone.get_current_timezone()
    qs = product.stock_movements.order_by('timestamp', 'id')
    if store:
        qs = qs.filter(store=store)
    rows = list(qs.values('store_id', 'timestamp', 'quantity', 'units_in_stock',
                          'transaction_type', 'note'))

    def ms(dt):
        return int(dt.timestamp() * 1000)

    start_dt = timezone.make_aware(datetime.combine(date_from, time.min), tz) if date_from else None
    end_dt = timezone.make_aware(datetime.combine(date_to, time.max), tz) if date_to else None

    # ── Stock level ────────────────────────────────────────────────────────
    last_by_store, level, opening = {}, [], None
    for r in rows:
        last_by_store[r['store_id']] = r['units_in_stock']
        total = sum(last_by_store.values())
        if start_dt and r['timestamp'] < start_dt:
            opening = total
            continue
        if end_dt and r['timestamp'] > end_dt:
            break
        level.append({'x': ms(r['timestamp']), 'y': total})
    if start_dt and opening is not None:
        level.insert(0, {'x': ms(start_dt), 'y': opening})
    if level:
        # Hold the last balance up to the end of the range (or now)
        end_point = min(end_dt, timezone.now()) if end_dt else timezone.now()
        if ms(end_point) > level[-1]['x']:
            level.append({'x': ms(end_point), 'y': level[-1]['y']})

    reorder_level = None
    inventories = list(product.inventories.all())
    if store:
        reorder_level = next((i.reorder_level for i in inventories if i.store_id == store.id), None)
    elif len(inventories) == 1:
        reorder_level = inventories[0].reorder_level

    # ── Stock in / out per period ─────────────────────────────────────────
    flow_rows = []
    for r in rows:
        if start_dt and r['timestamp'] < start_dt:
            continue
        if end_dt and r['timestamp'] > end_dt:
            continue
        if not store and (r['transaction_type'] or '').upper().startswith('STOCK_TRANSFER'):
            continue
        flow_rows.append(r)

    flow = {'bucket': None, 'labels': [], 'stock_in': [], 'stock_out': []}
    if flow_rows:
        first = date_from or timezone.localtime(flow_rows[0]['timestamp'], tz).date()
        last = date_to or max(today, timezone.localtime(flow_rows[-1]['timestamp'], tz).date())
        weekly = (last - first).days <= 120
        if weekly:
            def bucket(d):
                return d - timedelta(days=d.weekday())
            step = lambda d: d + timedelta(days=7)
            label = lambda d: f"{d:%d %b}"
        else:
            def bucket(d):
                return d.replace(day=1)
            step = lambda d: (d.replace(day=28) + timedelta(days=4)).replace(day=1)
            label = lambda d: f"{d:%b %Y}"

        totals = {}
        for r in flow_rows:
            b = bucket(timezone.localtime(r['timestamp'], tz).date())
            t = totals.setdefault(b, [0, 0])
            if r['quantity'] >= 0:
                t[0] += r['quantity']
            else:
                t[1] += r['quantity']
        b, end_b = bucket(first), bucket(last)
        while b <= end_b:
            stock_in, stock_out = totals.get(b, (0, 0))
            flow['labels'].append(label(b))
            flow['stock_in'].append(stock_in)
            flow['stock_out'].append(stock_out)  # negative: drawn below zero
            b = step(b)
        flow['bucket'] = 'week' if weekly else 'month'

    return {
        'level': level,
        'reorder_level': reorder_level,
        'flow': flow,
        'all_stores': store is None,
    }
