"""Chart of accounts, journal, manual entries, account ledgers and the trial balance."""
from django.utils import timezone
from datetime import date
from decimal import Decimal, InvalidOperation

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import ValidationError
from django.core.paginator import Paginator
from django.db.models import Prefetch, Q
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.views.decorators.http import require_POST

from app.models.accounting import ACCOUNT_TYPES, JOURNAL_SOURCES, Account, JournalEntry, JournalLine
from app.services import accounting


def _date(request, name):
    value = request.GET.get(name) or ''
    try:
        return (date.fromisoformat(value) if value else None), value
    except ValueError:
        messages.error(request, f'"{value}" is not a date (use YYYY-MM-DD).')
        return None, ''


def source_link(entry):
    """(label, url or None) for the record an automatic entry came from."""
    sid = entry.source_id
    urls = {
        'sale': ('sales_detail', [sid]), 'sale_cancel': ('sales_detail', [sid]),
        'purchase': ('purchase_order_item_list', [sid]), 'stock_adjustment': ('stock_adjustment_detail', [sid]),
        'supplier_payment': ('supplier_payment_list', []), 'expense': ('expense_list', []),
        'bank': ('banktransaction_list', []), 'bank_opening': ('bankaccount_list', []),
        'sales_return': ('sales_return_list', []), 'payment': ('customer_payment_list', []),
    }
    if entry.source in urls:
        name, args = urls[entry.source]
        return entry.get_source_display(), reverse(name, args=args)
    return entry.get_source_display(), None


@login_required
def chart_of_accounts_view(request):
    accounting.ensure_chart()
    if request.method == 'POST':
        return _save_account(request)
    as_of, as_of_s = _date(request, 'as_of')
    totals = accounting.account_balances(as_of)
    groups = []
    for kind, label in ACCOUNT_TYPES:
        accounts = []
        for acc in Account.objects.filter(type=kind).order_by('code'):
            debit, credit = totals.get(acc.pk, (0, 0))
            acc.balance = accounting.signed_balance(acc, debit, credit)
            acc.has_lines = acc.pk in totals
            accounts.append(acc)
        heading = {'ASSET': 'Assets', 'LIABILITY': 'Liabilities', 'EQUITY': 'Equity', 'INCOME': 'Income',
                   'EXPENSE': 'Expenses'}[kind]
        groups.append(dict(type=kind, label=label, heading=heading, accounts=accounts,
                           total=sum((a.balance for a in accounts), Decimal(0))))
    return render(request, 'finance/accounting/chart_of_accounts.html', {
        'groups': groups, 'types': ACCOUNT_TYPES, 'as_of_s': as_of_s})


def _save_account(request):
    pk = request.POST.get('pk')
    acc = get_object_or_404(Account, pk=pk) if pk else Account()
    code = (request.POST.get('code') or '').strip()
    name = (request.POST.get('name') or '').strip()
    kind = request.POST.get('type')
    if not name or (not pk and (not code or kind not in dict(ACCOUNT_TYPES))):
        messages.error(request, 'Account not saved: enter a code, a name and a type.')
        return redirect('chart_of_accounts')
    if not pk:
        if Account.objects.filter(code=code).exists():
            messages.error(request, f'Account not saved: code {code} is already used.')
            return redirect('chart_of_accounts')
        acc.code, acc.type = code, kind
    acc.name = name
    acc.description = (request.POST.get('description') or '').strip()
    acc.is_active = request.POST.get('is_active') == 'on' if pk else True
    acc.save()
    messages.success(request, f'Account {acc} saved.')
    return redirect('chart_of_accounts')


@login_required
@require_POST
def delete_account_view(request, pk):
    acc = get_object_or_404(Account, pk=pk)
    if acc.is_linked or acc.lines.exists():
        messages.error(request, f"{acc} can't be deleted: it is used by the system or has entries. "
                                f"Mark it inactive instead.")
    else:
        acc.delete()
        messages.success(request, f'Account {acc.code} {acc.name} deleted.')
    return redirect('chart_of_accounts')


@login_required
def account_ledger_view(request, pk):
    acc = get_object_or_404(Account, pk=pk)
    start, start_s = _date(request, 'start')
    end, end_s = _date(request, 'end')
    ledger = accounting.account_ledger(acc, start, end)
    for row in ledger['rows']:
        row['source'] = source_link(row['line'].entry)
    return render(request, 'finance/accounting/account_ledger.html', {
        'account': acc, 'ledger': ledger, 'filters': {'start': start_s, 'end': end_s}})


@login_required
def journal_view(request):
    start, start_s = _date(request, 'start')
    end, end_s = _date(request, 'end')
    source = request.GET.get('source') or ''
    q = (request.GET.get('q') or '').strip()
    entries = (JournalEntry.objects.select_related('store')
               .prefetch_related(Prefetch('lines', queryset=JournalLine.objects.select_related(
                   'account', 'customer', 'supplier'))))
    if start:
        entries = entries.filter(date__gte=start)
    if end:
        entries = entries.filter(date__lte=end)
    if source:
        entries = entries.filter(source=source)
    if q:
        entries = entries.filter(Q(reference__icontains=q) | Q(description__icontains=q)).distinct()
    page = Paginator(entries.order_by('-date', '-id'), 50).get_page(request.GET.get('page'))
    for e in page:
        e.link = source_link(e)
        e.total = sum(l.debit for l in e.lines.all())
    params = request.GET.copy()
    params.pop('page', None)
    return render(request, 'finance/accounting/journal.html', {
        'page': page, 'sources': JOURNAL_SOURCES, 'query': params.urlencode(),
        'filters': {'start': start_s, 'end': end_s, 'source': source, 'q': q}})


@login_required
def journal_entry_form_view(request, pk=None):
    entry = get_object_or_404(JournalEntry, pk=pk, source='manual') if pk else None
    accounts = Account.objects.filter(is_active=True).order_by('code')
    if request.method == 'POST':
        lines = []
        by_id = {str(a.pk): a for a in Account.objects.all()}
        try:
            for i in range(int(request.POST.get('line_count') or 0)):
                acc_id = request.POST.get(f'account_{i}') or ''
                debit = request.POST.get(f'debit_{i}') or '0'
                credit = request.POST.get(f'credit_{i}') or '0'
                if not acc_id:
                    if Decimal(debit) or Decimal(credit):
                        raise ValidationError(f'Line {i + 1}: choose an account.')
                    continue
                lines.append((by_id[acc_id], Decimal(debit), Decimal(credit), request.POST.get(f'memo_{i}', '')))
            day = date.fromisoformat(request.POST.get('date') or '')
            entry = accounting.save_manual_entry(
                lines, day, reference=request.POST.get('reference', '').strip(),
                description=request.POST.get('description', '').strip(), user=request.user.get_username(),
                entry=entry)
        except (ValidationError, InvalidOperation, ValueError, KeyError) as e:
            text = ' '.join(e.messages) if isinstance(e, ValidationError) else 'check the date and amounts.'
            messages.error(request, f'Entry not saved: {text}')
            return render(request, 'finance/accounting/journal_entry_form.html', {
                'entry': entry, 'accounts': accounts, 'posted': request.POST,
                'rows': _posted_rows(request.POST)})
        messages.success(request, f'Journal entry saved ({entry.reference or entry.date}).')
        return redirect(f"{reverse('journal')}?source=manual")

    rows = [dict(account=l.account_id, debit=l.debit or '', credit=l.credit or '', memo=l.memo)
            for l in entry.lines.all()] if entry else []
    rows += [dict(account='', debit='', credit='', memo='')] * max(4 - len(rows), 1)
    return render(request, 'finance/accounting/journal_entry_form.html', {
        'entry': entry, 'accounts': accounts, 'rows': rows, 'posted': {}})


def _posted_rows(post):
    return [dict(account=int(post.get(f'account_{i}') or 0) or '', debit=post.get(f'debit_{i}', ''),
                 credit=post.get(f'credit_{i}', ''), memo=post.get(f'memo_{i}', ''))
            for i in range(int(post.get('line_count') or 0))]


@login_required
@require_POST
def delete_journal_entry_view(request, pk):
    entry = get_object_or_404(JournalEntry, pk=pk)
    if not entry.is_manual:
        messages.error(request, 'Automatic entries change with the record they come from; edit that record instead.')
    else:
        entry.delete()
        messages.success(request, 'Journal entry deleted.')
    return redirect(f"{reverse('journal')}?source=manual")


@login_required
def trial_balance_view(request):
    as_of, as_of_s = _date(request, 'as_of')
    return render(request, 'finance/accounting/trial_balance.html',
                  dict(accounting.trial_balance(as_of), as_of_s=as_of_s))


# ── Financial statements ─────────────────────────────────────────────────

def _export(request, report):
    from app.views.reports import profit_export as px
    fmt = request.GET.get('export')
    if fmt == 'csv':
        return px._csv(report)
    if fmt == 'excel':
        return px._excel(report)
    from app.models.organization import OrganizationSetting
    org = OrganizationSetting.objects.first()
    name = org.organization_name if org and org.organization_name not in ('', 'None') else ''
    return px._pdf(report, name)


def _statement_report(title, subtitle, filename, rows, emphasis, notes=()):
    return dict(title=title, subtitle=subtitle, filename=filename, sheet=title, notes=list(notes),
                sections=[dict(title=title, columns=['Line', 'Amount (UGX)'], rows=rows, emphasis=set(emphasis))])


@login_required
def income_statement_view(request):
    from app.models.products import StoreLocation
    today = timezone.localdate()
    start, start_s = _date(request, 'start')
    end, end_s = _date(request, 'end')
    start = start or today.replace(month=1, day=1)
    end = end or today
    store_id = request.GET.get('store') or ''
    store = StoreLocation.objects.filter(pk=store_id).first() if store_id.isdigit() else None
    data = accounting.income_statement(start, end, store)
    if request.GET.get('export') in ('csv', 'excel', 'pdf'):
        rows, emphasis = [], []
        for s in data['sections']:
            if not s['rows'] and s['key'] in ('other',):
                continue
            rows.append([s['title'], ''])
            rows += [[f"    {r['account'].code} {r['account'].name}", round(r['amount'])] for r in s['rows']]
            rows.append([s['total_label'], round(s['total'])])
            emphasis.append(s['total_label'])
            if s['key'] == 'cost':
                rows.append(['Gross profit', round(data['gross_profit'])])
                emphasis.append('Gross profit')
        rows.append(['Net profit', round(data['net_profit'])])
        emphasis.append('Net profit')
        scope = f"{start:%d %b %Y} to {end:%d %b %Y}" + (f', {store.name}' if store else ', all stores')
        return _export(request, _statement_report(
            'Profit and Loss', scope, f'profit-and-loss-{start}-{end}', rows, emphasis,
            ['From the journal: sales less returns, cost of goods at average purchase cost, and every expense.']))
    params = request.GET.copy()
    params.pop('export', None)
    return render(request, 'finance/accounting/income_statement.html', dict(
        data, start=start, end=end, store=store, stores=StoreLocation.objects.order_by('name'),
        query=params.urlencode()))


@login_required
def balance_sheet_view(request):
    as_of, as_of_s = _date(request, 'as_of')
    as_of = as_of or timezone.localdate()
    data = accounting.balance_sheet(as_of)
    if request.GET.get('export') in ('csv', 'excel', 'pdf'):
        rows, emphasis = [], []
        for title, key, total_key, total_label in (
                ('Assets', 'assets', 'total_assets', 'Total assets'),
                ('Liabilities', 'liabilities', 'total_liabilities', 'Total liabilities'),
                ('Equity', 'equity', 'total_equity', 'Total equity')):
            rows.append([title, ''])
            rows += [[f"    {r['label']}", round(r['amount'])] for r in data[key]]
            rows.append([total_label, round(data[total_key])])
            emphasis.append(total_label)
        rows.append(['Total liabilities and equity', round(data['total_liabilities_equity'])])
        emphasis.append('Total liabilities and equity')
        return _export(request, _statement_report(
            'Balance Sheet', f'On {as_of:%d %b %Y}', f'balance-sheet-{as_of}', rows, emphasis))
    params = request.GET.copy()
    params.pop('export', None)
    return render(request, 'finance/accounting/balance_sheet.html', dict(data, as_of=as_of,
                                                                          query=params.urlencode()))


def _period(request):
    today = timezone.localdate()
    start, _ = _date(request, 'start')
    end, _ = _date(request, 'end')
    return start or today.replace(day=1), end or today


@login_required
def cash_flow_statement_view(request):
    from app.services.cash_flow_statement import cash_flow_statement
    start, end = _period(request)
    data = cash_flow_statement(start, end)
    if request.GET.get('export') in ('csv', 'excel', 'pdf'):
        rows, emphasis = [['Cash at the start', round(data['opening_cash'])]], ['Cash at the start']
        for s in data['sections']:
            rows.append([s['title'], ''])
            rows += [[f"    {r['label']}", round(r['amount'])] for r in s['rows']]
            label = f"Net cash from {s['title'].lower()}"
            rows.append([label, round(s['total'])])
            emphasis.append(label)
        rows += [['Net change in cash', round(data['net_change'])], ['Cash at the end', round(data['closing_cash'])]]
        emphasis += ['Net change in cash', 'Cash at the end']
        return _export(request, _statement_report(
            'Cash Flow Statement', f'{start:%d %b %Y} to {end:%d %b %Y}', f'cash-flow-{start}-{end}', rows, emphasis,
            ['Cash = till, mobile money and bank accounts. Money moved between them is not a flow.']))
    params = request.GET.copy()
    params.pop('export', None)
    return render(request, 'finance/accounting/cash_flow_statement.html', dict(data, query=params.urlencode()))


@login_required
def vat_return_view(request):
    from app.services import vat
    start, end = _period(request)
    data = vat.vat_return(start, end)
    sales = vat.vat_sales(start, end)
    purchases = vat.vat_purchases(start, end)
    if request.GET.get('export') in ('csv', 'excel', 'pdf'):
        rows = [['VAT on sales', round(data['sales_vat'])],
                ['Less: VAT on cancelled sales', -round(data['cancelled_vat'])],
                ['Less: VAT on returned goods', -round(data['returned_vat'])],
                ['Output VAT', round(data['output_vat'])],
                ['Input VAT on purchases', round(data['input_vat'])],
                ['VAT payable for the period', round(data['net_vat'])],
                ['Owed at the start of the period', round(data['owed_before'])],
                ['Paid in the period', round(data['paid'])],
                ['Owed at the end of the period', round(data['owed_after'])]]
        return _export(request, _statement_report(
            'VAT Return', f'{start:%d %b %Y} to {end:%d %b %Y}', f'vat-return-{start}-{end}', rows,
            ['Output VAT', 'VAT payable for the period', 'Owed at the end of the period'],
            ['From the VAT payable account in the journal. A negative amount owed is VAT to claim back.']))
    params = request.GET.copy()
    params.pop('export', None)
    return render(request, 'finance/accounting/vat_return.html', dict(
        data, sales=sales, purchases=purchases, query=params.urlencode(), enabled=vat.vat_enabled()))


# ── Controls: closing date and audit trail (admins) ──────────────────────

def _admin_only(request):
    from django.http import HttpResponseForbidden
    from app.services.daily_cash import is_admin_user
    if not is_admin_user(request.user):
        return HttpResponseForbidden('Only admins can open this page.')
    return None


@login_required
def books_lock_view(request):
    from app.models.accounting import AuditLog, BooksLock
    from app.services import controls
    denied = _admin_only(request)
    if denied:
        return denied
    if request.method == 'POST':
        value = (request.POST.get('lock_date') or '').strip()
        try:
            day = date.fromisoformat(value) if value else None
        except ValueError:
            messages.error(request, f'"{value}" is not a date.')
            return redirect('books_lock')
        if day and day >= timezone.localdate():
            messages.error(request, 'The closing date must be in the past: today is still being recorded.')
            return redirect('books_lock')
        controls.set_lock_date(day, request.user.get_username(), (request.POST.get('note') or '').strip()[:255])
        messages.success(request, f'Books closed up to {day:%d %b %Y}.' if day else 'Books reopened: no closing date.')
        return redirect('books_lock')
    return render(request, 'finance/accounting/books_lock.html', {
        'lock': BooksLock.objects.filter(pk=1).first(),
        'history': AuditLog.objects.filter(model='Closing date')[:20]})


@login_required
def audit_log_view(request):
    from app.models.accounting import AuditLog
    from app.services.controls import AUDITED
    denied = _admin_only(request)
    if denied:
        return denied
    start, start_s = _date(request, 'start')
    end, end_s = _date(request, 'end')
    filters = {k: (request.GET.get(k) or '').strip() for k in ('model', 'action', 'user', 'q')}
    logs = AuditLog.objects.all()
    if start:
        logs = logs.filter(created_at__date__gte=start)
    if end:
        logs = logs.filter(created_at__date__lte=end)
    if filters['model']:
        logs = logs.filter(model=filters['model'])
    if filters['action']:
        logs = logs.filter(action=filters['action'])
    if filters['user']:
        logs = logs.filter(username=filters['user'])
    if filters['q']:
        logs = logs.filter(Q(object_repr__icontains=filters['q']) | Q(object_id=filters['q']))
    page = Paginator(logs, 50).get_page(request.GET.get('page'))
    params = request.GET.copy()
    params.pop('page', None)
    return render(request, 'finance/accounting/audit_log.html', {
        'page': page, 'query': params.urlencode(), 'filters': dict(filters, start=start_s, end=end_s),
        'models': sorted(set(AUDITED.values())), 'actions': AuditLog.ACTIONS,
        'users': AuditLog.objects.order_by('username').values_list('username', flat=True).distinct()})
