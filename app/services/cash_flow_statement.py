"""
Cash flow statement for a period, from the journal.

"Cash" is every money account: the payment-method accounts (Cash, Mobile
Money...), the bank accounts, "Payments, method not recorded" and the
bank transfers clearing account. Money moved between them (till to bank,
bank to bank) changes nothing and drops out.

Each journal entry that changes the cash total is explained by where the
money came from or went:
  * entries from sales, customer payments, cancellations and returns:
    received from customers (less refunds);
  * purchase orders and supplier payments: paid to suppliers;
  * any other entry (expenses, bank transactions, manual entries) by its
    other accounts: an expense account under its own name, VAT payable as
    VAT paid, owner's capital and drawings as financing, other assets as
    investing, other liabilities (loans) as financing, and so on.
Opening cash + the period's flows = closing cash, which is checked.
"""
from collections import OrderedDict, defaultdict
from decimal import Decimal

from django.db.models import Q, Sum

D0 = Decimal(0)

CUSTOMER_SOURCES = {'sale', 'sale_cancel', 'payment', 'sales_return'}
SUPPLIER_SOURCES = {'purchase', 'supplier_payment'}

SECTIONS = [('operating', 'Operating activities'), ('investing', 'Investing activities'),
            ('financing', 'Financing activities'), ('other', 'Other')]


def money_accounts():
    from app.models.accounting import Account
    return Account.objects.filter(Q(payment_method__isnull=False) | Q(bank_account__isnull=False)
                                  | Q(system_key__in=['cash_unrecorded', 'transfers_clearing']))


def _classify(acc):
    """(section, label) for the other side of a cash movement."""
    key = acc.system_key
    fixed = {
        'receivables': ('operating', 'Received from customers'),
        'sales': ('operating', 'Received from customers'),
        'sales_returns': ('operating', 'Received from customers'),
        'payables': ('operating', 'Paid to suppliers'),
        'inventory': ('operating', 'Paid to suppliers'),
        'vat': ('operating', 'VAT paid to the tax authority'),
        'interest_income': ('operating', 'Interest and other income'),
        'other_income': ('operating', 'Interest and other income'),
        'capital': ('financing', "Owner's capital brought in"),
        'drawings': ('financing', "Owner's drawings"),
        'opening_equity': ('financing', 'Opening balances'),
        'suspense': ('other', 'Bank payments and receipts not yet classified'),
    }
    if key in fixed:
        return fixed[key]
    if acc.type == 'EXPENSE':
        return 'operating', acc.name
    if acc.type == 'INCOME':
        return 'operating', 'Interest and other income'
    if acc.type == 'ASSET':
        return 'investing', acc.name
    if acc.type in ('LIABILITY', 'EQUITY'):
        return 'financing', acc.name
    return 'other', acc.name


def cash_balance(as_of=None, before=None):
    """Total in the money accounts at the end of `as_of` (or just before `before`), per account too."""
    from app.models.accounting import JournalLine
    q = JournalLine.objects.filter(account__in=money_accounts())
    if as_of is not None:
        q = q.filter(entry__date__lte=as_of)
    if before is not None:
        q = q.filter(entry__date__lt=before)
    per = {r['account_id']: Decimal(r['d'] or 0) - Decimal(r['c'] or 0)
           for r in q.values('account_id').annotate(d=Sum('debit'), c=Sum('credit'))}
    return sum(per.values(), D0), per


def cash_flow_statement(start, end):
    from app.models.accounting import Account, JournalEntry
    money_ids = set(money_accounts().values_list('pk', flat=True))
    accounts = {a.pk: a for a in Account.objects.all()}
    flows = defaultdict(lambda: D0)            # (section, label) -> amount

    entries = (JournalEntry.objects.filter(date__gte=start, date__lte=end, lines__account_id__in=money_ids)
               .distinct().prefetch_related('lines'))
    for entry in entries:
        lines = list(entry.lines.all())
        delta = sum((l.debit - l.credit for l in lines if l.account_id in money_ids), D0)
        if not delta:
            continue                           # money moved between money accounts only
        if entry.source in CUSTOMER_SOURCES:
            flows[('operating', 'Received from customers')] += delta
            continue
        if entry.source in SUPPLIER_SOURCES:
            flows[('operating', 'Paid to suppliers')] += delta
            continue
        # The other accounts' net (credit - debit) adds up to the cash change
        for l in lines:
            if l.account_id not in money_ids and (l.credit or l.debit):
                flows[_classify(accounts[l.account_id])] += l.credit - l.debit

    sections = []
    for key, title in SECTIONS:
        rows = [dict(label=label, amount=amount) for (sec, label), amount in flows.items() if sec == key and amount]
        # Customers first, suppliers next, then largest movements
        order = {'Received from customers': 0, 'Paid to suppliers': 1}
        rows.sort(key=lambda r: (order.get(r['label'], 2), -abs(r['amount'])))
        sections.append(dict(key=key, title=title, rows=rows, total=sum((r['amount'] for r in rows), D0)))

    opening, opening_per = cash_balance(before=start)
    closing, closing_per = cash_balance(as_of=end)
    net = sum((s['total'] for s in sections), D0)
    per_account = [
        dict(account=accounts[pk], opening=opening_per.get(pk, D0), closing=closing_per.get(pk, D0))
        for pk in sorted(set(opening_per) | set(closing_per), key=lambda pk: accounts[pk].code)
        if opening_per.get(pk) or closing_per.get(pk)
    ]
    return {
        'start': start, 'end': end, 'sections': [s for s in sections if s['rows'] or s['key'] == 'operating'],
        'net_change': net, 'opening_cash': opening, 'closing_cash': closing,
        'balanced': opening + net == closing, 'per_account': per_account,
    }
