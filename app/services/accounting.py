"""
Double-entry postings, generated from the business records.

Like cash flow (app/services/cash_flows.py), every automatic journal entry
belongs to a source record (JournalEntry.source / source_id) and is
rewritten whenever that record changes, so the books never drift from the
records. Signals in app/signals/accounting_signals.py call the sync_*
functions; `manage.py rebuild_journal` regenerates everything.

Postings (Dr = debit, Cr = credit):

  sale          Dr Receivables / Cr Sales            the sale total (less its VAT)
                Cr VAT payable                        the VAT in the sale
                Dr Cost of goods sold / Cr Inventory  cost of the items
                Dr <payment method> / Cr Receivables  what was paid at the sale
  sale_cancel   the sale reversed, and what had been paid refunded
                (on the cancellation date)
  payment       Dr <payment method> / Cr Receivables  a later customer payment
  sales_return  Dr Sales returns / Cr Receivables     value of the goods (less VAT)
                Dr VAT payable                        the VAT in the goods returned
                Dr Inventory / Cr Cost of goods sold  cost of goods put back
                Dr Receivables / Cr <refund method>   money given back
  purchase      Dr Inventory / Cr Payables            a received order's total
                (Dr VAT payable for its input VAT, Inventory takes the rest)
                Dr Payables / Cr <payment method>     paid when ordering
  supplier_payment  Dr Payables / Cr <payment method>
  expense       Dr <expense category> / Cr <payment method>
  bank          the bank account against: the cash till (money moved to or
                from a till), owner's capital / drawings (money brought in or
                taken out), bank charges, interest income, a transfers
                clearing account, the account a payment or receipt was for,
                or Suspense (payments and receipts whose purpose isn't recorded)
  bank_opening  Dr Bank / Cr Opening balance equity   the account's opening balance
  stock_adjustment  Inventory against Inventory adjustments, at cost
  till_float    Dr Cash / Cr Opening balance equity   a store till's opening float,
                dated the store's first journal entry
  opening_stock Dr Inventory / Cr Opening balance equity  stock that existed
                before any purchase was recorded ("Initial Stock")

Stock is valued at the average purchase cost per base unit up to the
date, else the latest batch cost, else 0. A payment with no method goes to
"Payments, method not recorded".
"""
from decimal import ROUND_HALF_UP, Decimal

from django.db import transaction
from django.db.models import DecimalField, F, Sum
from django.utils import timezone

from app.services import vat

D0 = Decimal(0)

# key: (code, name, type, description)
SYSTEM_ACCOUNTS = {
    'cash_unrecorded': ('1090', 'Payments, method not recorded', 'ASSET',
                        'Money received or paid where the payment method was not recorded'),
    'transfers_clearing': ('1190', 'Bank transfers clearing', 'ASSET',
                           'Transfers between bank accounts; nets to zero when both sides are recorded'),
    'receivables': ('1200', 'Accounts receivable', 'ASSET', 'What customers owe'),
    'inventory': ('1300', 'Inventory', 'ASSET', 'Stock at cost'),
    'display_stock': ('1310', 'Perfume in display', 'ASSET',
                      'Poured into the display bottles and not yet sold in quick blends, at cost'),
    'suspense': ('1999', 'Suspense (to classify)', 'ASSET',
                 'Bank payments and receipts whose purpose was not recorded'),
    'payables': ('2000', 'Accounts payable', 'LIABILITY', 'What the business owes suppliers'),
    'vat': ('2100', 'VAT payable', 'LIABILITY',
            'VAT on sales less VAT on purchases; a debit balance is VAT to claim back'),
    'capital': ('3000', "Owner's capital", 'EQUITY', 'Money the owner put into the business'),
    'drawings': ('3100', "Owner's drawings", 'EQUITY', 'Money the owner took out'),
    'retained_earnings': ('3200', 'Retained earnings', 'EQUITY', 'Profit kept in the business'),
    'opening_equity': ('3900', 'Opening balance equity', 'EQUITY',
                       'The other side of opening balances (bank, stock) entered when starting'),
    'sales': ('4000', 'Sales', 'INCOME', ''),
    'sales_returns': ('4100', 'Sales returns', 'INCOME', 'Reduces sales (a debit balance)'),
    'interest_income': ('4200', 'Interest income', 'INCOME', ''),
    'other_income': ('4900', 'Other income', 'INCOME', ''),
    'cogs': ('5000', 'Cost of goods sold', 'EXPENSE', ''),
    'stock_adjustments': ('5100', 'Inventory adjustments', 'EXPENSE', 'Stock found, lost, damaged or written off'),
    'bank_charges': ('6900', 'Bank charges', 'EXPENSE', ''),
    'other_expenses': ('6990', 'Other expenses', 'EXPENSE', 'Expenses with no category'),
}

# Where linked accounts get their codes
CODE_RANGES = {'payment_method': (1010, 1089), 'bank_account': (1100, 1189), 'expense_category': (6000, 6899)}


# ── Accounts ─────────────────────────────────────────────────────────────

def ensure_chart():
    """Create the system accounts that don't exist yet."""
    from app.models.accounting import Account
    existing = set(Account.objects.exclude(system_key=None).values_list('system_key', flat=True))
    for key, (code, name, kind, desc) in SYSTEM_ACCOUNTS.items():
        if key not in existing:
            if Account.objects.filter(code=code).exists():
                code = _free_code(int(code), int(code) + 99)
            Account.objects.create(system_key=key, code=code, name=name, type=kind, description=desc)


def _free_code(low, high):
    from app.models.accounting import Account
    used = set(Account.objects.values_list('code', flat=True))
    for n in range(low, high + 1):
        if str(n) not in used:
            return str(n)
    raise ValueError(f'No free account code between {low} and {high}')


_cache = {}


def account(key):
    from app.models.accounting import Account
    acc = _cache.get(key)
    if acc is None or not Account.objects.filter(pk=acc.pk, system_key=key).exists():
        acc = Account.objects.filter(system_key=key).first()
        if acc is None:
            ensure_chart()
            acc = Account.objects.get(system_key=key)
        _cache[key] = acc
    return acc


def _linked(field, obj, name, kind):
    from app.models.accounting import Account
    acc = Account.objects.filter(**{field: obj}).first()
    if acc is None:
        low, high = CODE_RANGES[field]
        acc = Account.objects.create(**{field: obj}, code=_free_code(low, high), name=name, type=kind)
    return acc


def method_account(method):
    """The asset account money paid by `method` sits in."""
    if method is None:
        return account('cash_unrecorded')
    name = 'Cash on hand' if method.name.strip().lower() == 'cash' else method.name
    return _linked('payment_method', method, name, 'ASSET')


def bank_account_ledger(bank_account):
    return _linked('bank_account', bank_account, f'Bank: {bank_account.name}', 'ASSET')


def expense_account(category):
    if category is None:
        return account('other_expenses')
    return _linked('expense_category', category, category.name, 'EXPENSE')


# ── Stock cost ───────────────────────────────────────────────────────────

def unit_cost(product_id, day):
    """Cost of one base unit on `day`: average purchase cost so far, else latest batch cost, else 0."""
    from app.models.transactions import InventoryBatch, PurchaseOrderItem
    row = (PurchaseOrderItem.objects.filter(product_id=product_id, order__purchase_date__lte=day)
           .aggregate(cost=Sum(F('quantity') * F('unit_cost'), output_field=DecimalField()), base=Sum('base_quantity')))
    if row['base'] and row['cost']:
        return Decimal(row['cost']) / Decimal(row['base'])
    batch = (InventoryBatch.objects.filter(product_id=product_id).exclude(unit_cost=0)
             .order_by('-received_date', '-id').first())
    return Decimal(batch.unit_cost) if batch else D0


def _money(value):
    return Decimal(value or 0).quantize(Decimal(1), rounding=ROUND_HALF_UP)


def items_cost(items, day):
    """Cost of sale lines: [(SalesItem-like with product_id, base units)]."""
    from app.views.salehelp import sold_base_quantity
    total = D0
    for item in items:
        total += unit_cost(item.product_id, day) * sold_base_quantity(item)
    return _money(total)


# ── Writing entries ──────────────────────────────────────────────────────

def line(account_, debit=0, credit=0, memo='', customer=None, supplier=None):
    return dict(account=account_, debit=_money(debit), credit=_money(credit), memo=memo,
                customer=customer, supplier=supplier)


def pair(debit_account, credit_account, amount, memo='', **party):
    """Dr one account, Cr the other, `amount` (negative swaps them). party: customer=/supplier= for both."""
    amount = _money(amount)
    if amount < 0:
        debit_account, credit_account, amount = credit_account, debit_account, -amount
    return [line(debit_account, debit=amount, memo=memo, **_party_for(debit_account, party)),
            line(credit_account, credit=amount, memo=memo, **_party_for(credit_account, party))]


def _party_for(acc, party):
    """Only receivable / payable lines carry the customer / supplier."""
    if acc.system_key == 'receivables':
        return {'customer': party.get('customer')}
    if acc.system_key == 'payables':
        return {'supplier': party.get('supplier')}
    return {}


class Unbalanced(Exception):
    pass


def _replace(source, source_id, entries):
    """Make the journal entries of one source record exactly `entries`."""
    from app.models.accounting import JournalEntry, JournalLine
    with transaction.atomic():
        JournalEntry.objects.filter(source=source, source_id=source_id).delete()
        for e in entries:
            lines = [l for l in e['lines'] if l['debit'] or l['credit']]
            if not lines:
                continue
            debit = sum(l['debit'] for l in lines)
            credit = sum(l['credit'] for l in lines)
            if debit != credit:
                raise Unbalanced(f'{source} #{source_id}: debits {debit} != credits {credit}')
            entry = JournalEntry.objects.create(source=source, source_id=source_id, date=e['date'],
                                                reference=e.get('reference') or '', store=e.get('store'),
                                                description=(e.get('description') or '')[:255],
                                                user=str(e.get('user') or '')[:150])
            JournalLine.objects.bulk_create([JournalLine(entry=entry, **l) for l in lines])


def remove(source, source_id):
    _replace(source, source_id, [])


def _local_date(dt):
    return timezone.localtime(dt).date() if dt else timezone.localdate()


# ── Sales and customers ──────────────────────────────────────────────────

def sync_sale(sale):
    from app.services.cash_flows import paid_at_sale
    ar, sales, cogs, inv = account('receivables'), account('sales'), account('cogs'), account('inventory')
    customer = sale.customer
    items = list(sale.items.all())
    cost = items_cost(items, sale.sale_date)
    # Quick blends: their contents come out of the display, costed when sold
    shown = _money(sum(i.display_cost or 0 for i in items if i.display_quantity and not i.is_cancelled))
    who = customer.name if customer else 'walk-in customer'
    common = dict(store=sale.store, reference=sale.receipt_no, user=sale.recorded_by)

    paid = paid_at_sale(sale)
    tax = Decimal(vat.sale_vat(sale))
    lines = (pair(ar, sales, sale.total_amount - tax, f'Sale to {who}', customer=customer)
             + pair(ar, account('vat'), tax, f'VAT on sale to {who}', customer=customer)
             + pair(cogs, inv, cost, 'Cost of goods sold')
             + pair(cogs, account('display_stock'), shown, 'Blends from the display')
             + pair(method_account(sale.payment_method), ar, paid, 'Paid at sale', customer=customer))
    _replace('sale', sale.pk, [dict(common, date=sale.sale_date, description=f'Sale {sale.receipt_no} ({who})',
                                    lines=lines)])

    cancel = []
    if sale.is_cancelled:
        lines = (pair(sales, ar, sale.total_amount - tax, 'Sale cancelled', customer=customer)
                 + pair(account('vat'), ar, tax, 'VAT on cancelled sale', customer=customer)
                 + pair(inv, cogs, cost, 'Stock returned on cancellation')
                 + pair(account('display_stock'), cogs, shown, 'Blends back to the display')
                 + pair(ar, method_account(sale.payment_method), sale.amount_paid, 'Refund on cancellation',
                        customer=customer))
        cancel = [dict(common, date=_local_date(sale.cancelled_at), lines=lines,
                       reference=f'{sale.receipt_no}-CANCEL', description=f'Sale {sale.receipt_no} cancelled')]
    _replace('sale_cancel', sale.pk, cancel)


def sync_payment(payment):
    from app.services.cash_flows import is_sale_payment
    if is_sale_payment(payment):          # already in its sale's entry
        remove('payment', payment.pk)
        return
    customer = payment.customer
    _replace('payment', payment.pk, [dict(
        date=_local_date(payment.payment_date), store=payment.store, reference=payment.reference or f'PAY-{payment.pk}',
        description=f'Payment from {customer}',
        lines=pair(method_account(payment.payment_method), account('receivables'), payment.amount,
                   f'Payment from {customer}', customer=customer))])


def sync_sales_return(ret):
    sale = ret.sale
    ar, inv, cogs = account('receivables'), account('inventory'), account('cogs')
    customer = sale.customer
    restocked = D0
    for item in ret.items.all():
        if item.restock:
            restocked += unit_cost(item.product_id, sale.sale_date) * item.base_quantity
    tax = Decimal(vat.return_vat(ret))
    lines = (pair(account('sales_returns'), ar, ret.total - tax, f'Goods returned on {sale.receipt_no}',
                  customer=customer)
             + pair(account('vat'), ar, tax, f'VAT on goods returned on {sale.receipt_no}', customer=customer)
             + pair(inv, cogs, restocked, 'Returned goods back in stock')
             + pair(ar, method_account(ret.refund_method), ret.refund_amount, 'Refund', customer=customer))
    _replace('sales_return', ret.pk, [dict(date=ret.date, store=sale.store, reference=ret.reference,
                                           user=ret.user, description=f'Return {ret.reference} on {sale.receipt_no}',
                                           lines=lines)])


# ── Suppliers ────────────────────────────────────────────────────────────

def sync_purchase(order):
    ap = account('payables')
    supplier = order.supplier
    tax = vat.purchase_vat(order)
    lines = []
    ordered = order.purchase_date or timezone.localdate()
    common = dict(store=order.store, reference=f'PO-{order.pk}', user=order.recorded_by)
    entries = [dict(common, date=ordered, description=f'Purchase order PO-{order.pk} ({supplier})',
                    lines=pair(ap, method_account(order.payment_method), order.amount_paid, 'Paid when ordering',
                               supplier=supplier))]
    if order.status == 'RECEIVED':
        entries.append(dict(common, date=receipt_date(order), description=f'Goods received, PO-{order.pk} ({supplier})',
                            lines=pair(account('inventory'), ap, order.total_cost - tax,
                                       f'Goods received from {supplier}', supplier=supplier)
                            + pair(account('vat'), ap, tax, f'VAT on invoice from {supplier}', supplier=supplier)))
    _replace('purchase', order.pk, entries)


def receipt_date(order):
    """When an order's goods came in: its first stock batch, else the order date."""
    from app.models.transactions import InventoryBatch
    first = (InventoryBatch.objects.filter(purchase_order_item__order=order).order_by('received_date')
             .values_list('received_date', flat=True).first())
    return _local_date(first) if first else (order.purchase_date or timezone.localdate())


def sync_supplier_payment(payment):
    supplier = payment.supplier
    _replace('supplier_payment', payment.pk, [dict(
        date=payment.date, store=payment.store, reference=payment.reference or f'SP-{payment.pk}', user=payment.user,
        description=f'Payment to {supplier}',
        lines=pair(account('payables'), method_account(payment.payment_method), payment.amount,
                   f'Payment to {supplier}', supplier=supplier))])


# ── Expenses, bank, stock ────────────────────────────────────────────────

def sync_expense(expense):
    _replace('expense', expense.pk, [dict(
        date=expense.date, store=expense.store, reference=expense.reference or f'EXP-{expense.pk}', user=expense.user,
        description=f'Expense: {expense.description or expense.category or ""}'.strip(),
        lines=pair(expense_account(expense.category), method_account(expense.payment_method), expense.amount,
                   expense.description or ''))])


BANK_IN = {'DEPOSIT', 'TRANSFER_IN', 'RECEIPT', 'INTEREST'}


def _cash_method():
    from app.models.finance import PaymentMethod
    return PaymentMethod.objects.filter(name__iexact='cash').first()


def sync_bank(bt):
    bank = bank_account_ledger(bt.bank_account)
    kind = bt.transaction_type
    if kind in ('DEPOSIT', 'WITHDRAWAL'):
        other = method_account(_cash_method()) if bt.money_source == 'TILL' else \
            account('capital' if kind == 'DEPOSIT' else 'drawings')
    elif kind in ('PAYMENT', 'RECEIPT') and bt.account_id:
        other = bt.account                  # what it was for
    else:
        other = account({'TRANSFER_IN': 'transfers_clearing', 'TRANSFER_OUT': 'transfers_clearing',
                         'CHARGE': 'bank_charges', 'INTEREST': 'interest_income'}.get(kind, 'suspense'))
    amount = abs(Decimal(bt.amount or 0))
    memo = f'{bt.get_transaction_type_display()}' + (f': {bt.note}' if bt.note else '')
    lines = pair(bank, other, amount, memo) if kind in BANK_IN else pair(other, bank, amount, memo)
    _replace('bank', bt.pk, [dict(date=bt.date, store=bt.store, reference=bt.reference or f'BT-{bt.pk}', user=bt.user,
                                  description=f'{bt.get_transaction_type_display()}, {bt.bank_account}', lines=lines)])


def sync_bank_opening(bank_account):
    first = bank_account.transactions.order_by('date').values_list('date', flat=True).first()
    _replace('bank_opening', bank_account.pk, [dict(
        date=first or timezone.localdate(), reference=f'OPEN-{bank_account.account_number}',
        description=f'Opening balance, {bank_account}',
        lines=pair(bank_account_ledger(bank_account), account('opening_equity'), bank_account.opening_balance,
                   'Opening balance'))])


def sync_till_float(store):
    from app.models.accounting import JournalEntry
    first = (JournalEntry.objects.filter(store=store).exclude(source='till_float')
             .order_by('date').values_list('date', flat=True).first())
    _replace('till_float', store.pk, [dict(
        date=first or timezone.localdate(), store=store, reference=f'FLOAT-{store.pk}',
        description=f'Till opening float, {store.name}',
        lines=pair(method_account(_cash_method()), account('opening_equity'), store.opening_float or 0,
                   'Till opening float'))])


def sync_stock_adjustment(adj):
    entries = []
    if adj.status == 'applied' and adj.quantity_change:
        day = _local_date(adj.created_at)
        cost = Decimal(adj.unit_cost) if adj.unit_cost else unit_cost(adj.product_id, day)
        value = cost * adj.quantity_change
        entries = [dict(date=day, store=adj.store, reference=adj.reference or f'ADJ-{adj.pk}',
                        user=adj.created_by, description=f'Stock adjustment: {adj.product} ({adj.quantity_change:+})',
                        lines=pair(account('inventory'), account('stock_adjustments'), value,
                                   adj.reason or 'Stock adjustment'))]
    _replace('stock_adjustment', adj.pk, entries)


def sync_opening_stock(movement):
    entries = []
    if movement.transaction_type == 'Initial Stock' and movement.quantity > 0:
        day = _local_date(movement.timestamp)
        value = unit_cost(movement.product_id, day) * movement.quantity
        entries = [dict(date=day, store=movement.store, reference=f'OPEN-STOCK-{movement.pk}',
                        description=f'Opening stock: {movement.quantity} {movement.product}',
                        lines=pair(account('inventory'), account('opening_equity'), value, 'Opening stock'))]
    _replace('opening_stock', movement.pk, entries)


# ── Rebuild ──────────────────────────────────────────────────────────────

def sync_display_pour(pour):
    lines = pair(account('display_stock'), account('inventory'), pour.cost,
                 f'{pour.bottles} x {pour.unit} {pour.product} poured')
    _replace('display_pour', pour.pk, [dict(date=pour.date, store=pour.store, reference=f'POUR-{pour.pk}',
                                             user=pour.recorded_by or '', lines=lines,
                                             description=f'Poured into display: {pour.product}')])


def rebuild_all():
    """Regenerate every automatic journal entry (manual entries are kept). Returns counts."""
    from app.models.accounting import JournalEntry
    from app.models.blends import DisplayPour
    from app.models.customers import Payment
    from app.models.expense import Expense
    from app.models.finance import BankAccount, BankTransaction
    from app.models.suppliers import SupplierPayment
    from app.models.transactions import PurchaseOrder, Sales, SalesReturn, StockAdjustment, StockMovement

    _cache.clear()
    ensure_chart()
    counts = {}
    with transaction.atomic():
        JournalEntry.objects.exclude(source='manual').delete()
        for label, qs, fn in [
            ('sales', Sales.objects.select_related('store', 'customer', 'payment_method').prefetch_related('items'),
             sync_sale),
            ('payments', Payment.objects.select_related('customer', 'payment_method', 'store'), sync_payment),
            ('sales_returns', SalesReturn.objects.select_related('sale__customer', 'sale__store', 'refund_method')
             .prefetch_related('items'), sync_sales_return),
            ('purchases', PurchaseOrder.objects.select_related('supplier', 'store', 'payment_method'), sync_purchase),
            ('supplier_payments', SupplierPayment.objects.select_related('supplier', 'store', 'payment_method'),
             sync_supplier_payment),
            ('expenses', Expense.objects.select_related('category', 'store', 'payment_method'), sync_expense),
            ('bank', BankTransaction.objects.select_related('bank_account', 'store'), sync_bank),
            ('bank_openings', BankAccount.objects.all(), sync_bank_opening),
            ('stock_adjustments', StockAdjustment.objects.select_related('product', 'store', 'created_by'),
             sync_stock_adjustment),
            ('opening_stock', StockMovement.objects.filter(transaction_type='Initial Stock', quantity__gt=0)
             .select_related('product', 'store'), sync_opening_stock),
            ('display_pours', DisplayPour.objects.select_related('product', 'unit', 'store', 'recorded_by'),
             sync_display_pour),
        ]:
            for obj in qs:
                fn(obj)
            counts[label] = qs.count()
        # After the rest: a float is dated by the store's first entry
        from app.models.products import StoreLocation
        floats = StoreLocation.objects.exclude(opening_float=0)
        for store in floats:
            sync_till_float(store)
        counts['till_floats'] = floats.count()
    counts['entries'] = JournalEntry.objects.count()
    return counts


# ── Reading the books ────────────────────────────────────────────────────

def account_balances(as_of=None, start=None, store=None):
    """{account_id: (debit total, credit total)} for lines up to as_of (and from start)."""
    from app.models.accounting import JournalLine
    lines = JournalLine.objects.all()
    if as_of:
        lines = lines.filter(entry__date__lte=as_of)
    if start:
        lines = lines.filter(entry__date__gte=start)
    if store:
        lines = lines.filter(entry__store=store)
    return {r['account_id']: (r['d'] or D0, r['c'] or D0)
            for r in lines.values('account_id').annotate(d=Sum('debit'), c=Sum('credit'))}


def signed_balance(acc, debit, credit):
    """Balance in the account's normal direction (positive = normal)."""
    return debit - credit if acc.debit_normal else credit - debit


def trial_balance(as_of=None):
    """Rows per account with a debit or credit balance, and the totals (which must agree)."""
    from app.models.accounting import Account
    totals = account_balances(as_of)
    rows = []
    for acc in Account.objects.filter(pk__in=totals.keys()).order_by('code'):
        debit, credit = totals[acc.pk]
        net = debit - credit
        if net:
            rows.append(dict(account=acc, debit=net if net > 0 else D0, credit=-net if net < 0 else D0))
    total_debit = sum((r['debit'] for r in rows), D0)
    total_credit = sum((r['credit'] for r in rows), D0)
    return {'rows': rows, 'total_debit': total_debit, 'total_credit': total_credit,
            'balanced': total_debit == total_credit}


def account_ledger(acc, start=None, end=None):
    """An account's lines in date order with a running balance (in its normal direction)."""
    from app.models.accounting import JournalLine
    lines = JournalLine.objects.filter(account=acc).select_related('entry', 'customer', 'supplier')
    opening = D0
    if start:
        before = lines.filter(entry__date__lt=start).aggregate(d=Sum('debit'), c=Sum('credit'))
        opening = signed_balance(acc, before['d'] or D0, before['c'] or D0)
        lines = lines.filter(entry__date__gte=start)
    if end:
        lines = lines.filter(entry__date__lte=end)
    balance = opening
    rows = []
    for l in lines.order_by('entry__date', 'entry_id', 'id'):
        balance += signed_balance(acc, l.debit, l.credit)
        rows.append(dict(line=l, balance=balance))
    return {'opening': opening, 'rows': rows, 'closing': balance}


@transaction.atomic
def save_manual_entry(lines, date, reference='', description='', user='', entry=None):
    """lines: [(account, debit, credit, memo)]. Creates (or replaces) a manual entry; must balance."""
    from django.core.exceptions import ValidationError
    from app.models.accounting import JournalEntry, JournalLine
    clean = []
    for acc, debit, credit, memo in lines:
        debit, credit = _money(debit), _money(credit)
        if debit < 0 or credit < 0:
            raise ValidationError('Amounts must not be negative.')
        if debit and credit:
            raise ValidationError(f'{acc}: put an amount in debit or credit, not both.')
        if debit or credit:
            clean.append((acc, debit, credit, memo))
    if len(clean) < 2:
        raise ValidationError('A journal entry needs at least two lines.')
    total_debit = sum(l[1] for l in clean)
    total_credit = sum(l[2] for l in clean)
    if total_debit != total_credit:
        raise ValidationError(f'Debits ({total_debit:,}) and credits ({total_credit:,}) must be equal.')
    from app.services import controls
    if entry is None:
        entry = JournalEntry(source='manual')
    elif not entry.is_manual:
        raise ValidationError('Only manual entries can be edited.')
    before = controls.snapshot(JournalEntry.objects.get(pk=entry.pk)) if entry.pk else None
    entry.date, entry.reference, entry.description, entry.user = date, reference, description, str(user or '')
    entry.save()
    entry.lines.all().delete()
    JournalLine.objects.bulk_create([JournalLine(entry=entry, account=a, debit=d, credit=c, memo=m)
                                     for a, d, c, m in clean])
    after = controls.snapshot(entry)
    changes = controls.diff(JournalEntry, before or {}, after)
    if before is None or changes:
        controls.log(entry, 'create' if before is None else 'update', changes)
    return entry


# ── Financial statements ─────────────────────────────────────────────────

REVENUE_KEYS = ('sales', 'sales_returns')
COST_OF_SALES_KEYS = ('cogs', 'stock_adjustments')


def _party_split(acc, as_of, party):
    """Positive and negative per-party totals of a receivable / payable account, in its normal direction."""
    from app.models.accounting import JournalLine
    lines = JournalLine.objects.filter(account=acc)
    if as_of:
        lines = lines.filter(entry__date__lte=as_of)
    owed = advance = D0
    for row in lines.values(party).annotate(d=Sum('debit'), c=Sum('credit')):
        amount = signed_balance(acc, row['d'] or D0, row['c'] or D0)
        if amount > 0:
            owed += amount
        else:
            advance -= amount
    return owed, advance


def income_statement(start=None, end=None, store=None):
    """Profit and loss from the journal: revenue, cost of sales, gross profit, expenses, other income, net profit.
    Each section: {'title', 'rows': [{'account', 'amount'}], 'total'}."""
    from app.models.accounting import Account
    totals = account_balances(as_of=end, start=start, store=store)
    sections = {k: [] for k in ('revenue', 'cost', 'expenses', 'other')}
    for acc in Account.objects.filter(pk__in=totals.keys(), type__in=('INCOME', 'EXPENSE')).order_by('code'):
        amount = signed_balance(acc, *totals[acc.pk])
        if not amount:
            continue
        if acc.system_key in REVENUE_KEYS:
            key = 'revenue'
        elif acc.system_key in COST_OF_SALES_KEYS:
            key = 'cost'
        else:
            key = 'expenses' if acc.type == 'EXPENSE' else 'other'
        sections[key].append(dict(account=acc, amount=amount))
    sum_ = lambda k: sum((r['amount'] for r in sections[k]), D0)
    revenue, cost, expenses, other = sum_('revenue'), sum_('cost'), sum_('expenses'), sum_('other')
    gross = revenue - cost
    net = gross - expenses + other
    return {
        'sections': [
            dict(key='revenue', title='Revenue', rows=sections['revenue'], total=revenue, total_label='Net sales'),
            dict(key='cost', title='Cost of sales', rows=sections['cost'], total=cost,
                 total_label='Total cost of sales'),
            dict(key='expenses', title='Operating expenses', rows=sections['expenses'], total=expenses,
                 total_label='Total expenses'),
            dict(key='other', title='Other income', rows=sections['other'], total=other,
                 total_label='Total other income'),
        ],
        'revenue': revenue, 'cost': cost, 'gross_profit': gross, 'expenses': expenses, 'other_income': other,
        'net_profit': net,
        'gross_margin': (gross / revenue * 100) if revenue else None,
        'net_margin': (net / revenue * 100) if revenue else None,
    }


def balance_sheet(as_of=None):
    """Assets = liabilities + equity on `as_of`. Customers in credit and suppliers paid in advance are
    shown on the other side; profit not yet closed to retained earnings is part of equity."""
    from app.models.accounting import Account
    totals = account_balances(as_of)
    sides = {'ASSET': [], 'LIABILITY': [], 'EQUITY': []}
    earnings = D0
    for acc in Account.objects.filter(pk__in=totals.keys()).order_by('code'):
        debit, credit = totals[acc.pk]
        if acc.type in ('INCOME', 'EXPENSE'):
            earnings += credit - debit
            continue
        if acc.system_key == 'receivables':
            owed, advance = _party_split(acc, as_of, 'customer')
            sides['ASSET'].append(dict(account=acc, amount=owed))
            if advance:
                sides['LIABILITY'].append(dict(account=acc, amount=advance, label='Customer credit (paid in advance)'))
            continue
        if acc.system_key == 'payables':
            owed, advance = _party_split(acc, as_of, 'supplier')
            sides['LIABILITY'].append(dict(account=acc, amount=owed))
            if advance:
                sides['ASSET'].append(dict(account=acc, amount=advance, label='Advances to suppliers'))
            continue
        amount = signed_balance(acc, debit, credit)
        if amount:
            sides[acc.type].append(dict(account=acc, amount=amount))
    if earnings:
        sides['EQUITY'].append(dict(account=None, amount=earnings, label='Profit to date (not yet closed)'))
    for rows in sides.values():
        rows[:] = [r for r in rows if r['amount']]
        for r in rows:
            r.setdefault('label', r['account'].name if r['account'] else '')
    total = {k: sum((r['amount'] for r in rows), D0) for k, rows in sides.items()}
    return {
        'assets': sides['ASSET'], 'liabilities': sides['LIABILITY'], 'equity': sides['EQUITY'],
        'total_assets': total['ASSET'], 'total_liabilities': total['LIABILITY'], 'total_equity': total['EQUITY'],
        'total_liabilities_equity': total['LIABILITY'] + total['EQUITY'],
        'balanced': total['ASSET'] == total['LIABILITY'] + total['EQUITY'],
        'earnings': earnings,
    }
