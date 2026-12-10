"""
Profit and loss export (CSV, Excel, PDF) for the Financial Report page
(financial_details). The figures come from app/services/profit.py, the same
as the page; the report is built once as sections and then written out in
the requested format.
"""
import csv
import io
from datetime import date, timedelta
from decimal import Decimal

from django.contrib.auth.decorators import login_required
from django.db.models import Sum
from django.http import Http404, HttpResponse
from django.utils import timezone

from app.models.expense import Expense
from app.models.products import StoreLocation
from app.services.profit import profit_and_loss

FORMATS = ('csv', 'excel', 'pdf')


def report_scope(request):
    """The page's filters: ?date_range=YYYY-MM-DD - YYYY-MM-DD (default: last 90 days) and ?store."""
    end = timezone.localdate()
    start = end - timedelta(days=90)
    value = request.GET.get('date_range') or ''
    if value:
        try:
            s, e = value.split(' - ')
            start, end = date.fromisoformat(s.strip()), date.fromisoformat(e.strip())
        except ValueError:
            pass
    store_id = request.GET.get('store') or ''
    store = StoreLocation.objects.filter(pk=store_id).first() if store_id.isdigit() else None
    return start, end, store


def _money(v):
    return round(Decimal(v or 0))


def _pct(v):
    return f'{Decimal(v or 0):.1f}%'


def build_report(start, end, store=None):
    """{'title', 'subtitle', 'notes', 'sections': [{'title', 'columns', 'rows', 'total', 'money'}]}."""
    pnl = profit_and_loss(start, end, store.pk if store else None)

    expenses = Expense.objects.filter(date__range=[start, end])
    if store:
        expenses = expenses.filter(store=store)
    by_category = (expenses.values('category__name').annotate(t=Sum('amount')).order_by('-t'))

    statement = []
    if pnl.get('total_returns'):
        statement += [['Gross sales', _money(pnl['total_revenue'] + pnl['total_returns']), ''],
                      ['Less: sales returns', -_money(pnl['total_returns']), '']]
    statement += [
        ['Sales revenue', _money(pnl['total_revenue']), ''],
        ['Cost of goods sold', -_money(pnl['total_cogs']), _pct(pnl['cogs_ratio'])],
        ['Gross profit', _money(pnl['gross_profit']), _pct(pnl['gross_margin'])],
    ]
    for row in by_category:
        statement.append([f"Expense: {row['category__name'] or 'Uncategorized'}", -_money(row['t']), ''])
    statement += [
        ['Total expenses', -_money(pnl['total_expenses']), ''],
        ['Net profit', _money(pnl['net_profit']), _pct(pnl['net_profit_margin'])],
    ]

    monthly = [[m['date'], _money(m['revenue']), _money(m['cogs']), _money(m['profit']), _money(m['expenses']),
                _money(m['net_profit']), _pct(m['net_margin'])]
               for m in pnl['monthly_trends'].values()]
    monthly_total = ['Total', _money(pnl['total_revenue']), _money(pnl['total_cogs']),
                     _money(pnl['gross_profit']), _money(pnl['total_expenses']), _money(pnl['net_profit']),
                     _pct(pnl['net_profit_margin'])]

    categories = [[c['category']['name'], c['quantity'], _money(c['revenue']), _money(c['cogs']),
                   _money(c['profit']), _pct(c['margin'])] for c in pnl['category_performance']]

    products = [[p['product__name'], p['product__sku'] or '', p['total_quantity'], _money(p['total_revenue']),
                 _money(p['estimated_cogs']) if p['has_cost'] else 'No cost',
                 _money(p['estimated_profit']) if p['has_cost'] else '', _pct(p['profit_margin']) if p['has_cost'] else '']
                for p in pnl['top_products']]

    notes = []
    if pnl['uncosted_revenue']:
        notes.append(f"UGX {_money(pnl['uncosted_revenue']):,} of revenue is from {pnl['uncosted_products']} "
                     f"product(s) with no purchase cost, counted at zero cost: profit is overstated by up to that amount.")
    notes.append('Cancelled sales are excluded; returns count in the month they were made. '
                 'Cost of goods sold uses average purchase cost per base unit.')

    return {
        'title': 'Profit and Loss',
        'subtitle': f"{start:%d %b %Y} to {end:%d %b %Y} · {store.name if store else 'All stores'}",
        'filename': f"profit_and_loss_{start:%Y%m%d}_{end:%Y%m%d}{'_' + store.name.replace(' ', '_') if store else ''}",
        'notes': notes,
        'sections': [
            dict(title='Statement', columns=['Line', 'Amount (UGX)', '% of revenue'], rows=statement,
                 emphasis={'Gross profit', 'Net profit'}),
            dict(title='By month', columns=['Month', 'Revenue', 'Cost of goods', 'Gross profit', 'Expenses',
                                            'Net profit', 'Net margin'], rows=monthly, total=monthly_total),
            dict(title='By category', columns=['Category', 'Quantity', 'Revenue', 'Cost of goods',
                                               'Gross profit', 'Margin'], rows=categories),
            dict(title='Top 10 products', columns=['Product', 'SKU', 'Quantity', 'Revenue', 'Cost of goods',
                                                   'Gross profit', 'Margin'], rows=products),
        ],
    }


def _csv(report):
    out = io.StringIO()
    w = csv.writer(out)
    w.writerow([report['title']])
    w.writerow([report['subtitle']])
    for section in report['sections']:
        w.writerow([])
        w.writerow([section['title']])
        w.writerow(section['columns'])
        w.writerows(section['rows'])
        if section.get('total'):
            w.writerow(section['total'])
    w.writerow([])
    for note in report['notes']:
        w.writerow([note])
    response = HttpResponse('﻿' + out.getvalue(), content_type='text/csv; charset=utf-8')
    response['Content-Disposition'] = f'attachment; filename="{report["filename"]}.csv"'
    return response


def _excel(report):
    import openpyxl
    from openpyxl.styles import Alignment, Font, PatternFill
    from openpyxl.utils import get_column_letter

    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = report.get('sheet', 'Profit and Loss')[:31]
    bold = Font(bold=True)
    head_fill = PatternFill(start_color='366092', end_color='366092', fill_type='solid')
    total_fill = PatternFill(start_color='F2F2F2', end_color='F2F2F2', fill_type='solid')
    ws.append([report['title']])
    ws['A1'].font = Font(bold=True, size=14)
    ws.append([report['subtitle']])
    widths = {}
    for section in report['sections']:
        ws.append([])
        ws.append([section['title']])
        ws.cell(ws.max_row, 1).font = Font(bold=True, size=12)
        ws.append(section['columns'])
        for cell in ws[ws.max_row]:
            cell.font = Font(bold=True, color='FFFFFF')
            cell.fill = head_fill
            cell.alignment = Alignment(horizontal='center', wrap_text=True)
        rows = list(section['rows']) + ([section['total']] if section.get('total') else [])
        for i, row in enumerate(rows):
            ws.append([int(v) if isinstance(v, Decimal) else v for v in row])
            is_total = section.get('total') and i == len(rows) - 1
            emphasised = row[0] in section.get('emphasis', ())
            for cell in ws[ws.max_row]:
                if isinstance(cell.value, int) and cell.column > 1:
                    cell.number_format = '#,##0;-#,##0'
                if is_total or emphasised:
                    cell.font = bold
                if is_total:
                    cell.fill = total_fill
        for col, value in enumerate(section['columns'], 1):
            widths[col] = max(widths.get(col, 0), len(str(value)) + 2,
                              *(len(f'{r[col - 1]:,}' if isinstance(r[col - 1], (int, Decimal)) else str(r[col - 1])) + 2
                                for r in rows if len(r) >= col))
    ws.append([])
    for note in report['notes']:
        ws.append([note])
        ws.cell(ws.max_row, 1).font = Font(italic=True)
    for col, width in widths.items():
        ws.column_dimensions[get_column_letter(col)].width = min(max(width, 12), 45)

    out = io.BytesIO()
    wb.save(out)
    response = HttpResponse(out.getvalue(),
                            content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')
    response['Content-Disposition'] = f'attachment; filename="{report["filename"]}.xlsx"'
    return response


def _pdf(report, organization=''):
    from reportlab.lib import colors
    from reportlab.lib.pagesizes import A4, landscape
    from reportlab.lib.styles import getSampleStyleSheet
    from reportlab.lib.units import mm
    from reportlab.platypus import Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle

    out = io.BytesIO()
    doc = SimpleDocTemplate(out, pagesize=landscape(A4), leftMargin=15 * mm, rightMargin=15 * mm,
                            topMargin=15 * mm, bottomMargin=15 * mm, title=report['title'])
    styles = getSampleStyleSheet()
    small = styles['BodyText'].clone('small', fontSize=8, leading=10)
    cell = styles['BodyText'].clone('cell', fontSize=8.5, leading=10)
    elements = []
    if organization:
        elements.append(Paragraph(organization, styles['Heading3']))
    elements += [Paragraph(report['title'], styles['Title']), Paragraph(report['subtitle'], styles['Normal']),
                 Spacer(1, 6 * mm)]

    def fmt(v):
        return f'{v:,}' if isinstance(v, (int, Decimal)) else str(v)

    for section in report['sections']:
        elements.append(Paragraph(section['title'], styles['Heading2']))
        if not section['rows']:
            elements += [Paragraph('Nothing in this period.', small), Spacer(1, 4 * mm)]
            continue
        rows = list(section['rows']) + ([section['total']] if section.get('total') else [])
        strong = {i for i, row in enumerate(rows, 1)
                  if row[0] in section.get('emphasis', ()) or (section.get('total') and i == len(rows))}
        data = [section['columns']] + [
            [Paragraph(f'<b>{fmt(row[0])}</b>' if i in strong else fmt(row[0]), cell)] + [fmt(v) for v in row[1:]]
            for i, row in enumerate(rows, 1)]
        width = doc.width if len(section['columns']) > 3 else doc.width * 0.6
        first = width * (0.34 if len(section['columns']) > 3 else 0.55)
        rest = (width - first) / (len(section['columns']) - 1)
        table = Table(data, colWidths=[first] + [rest] * (len(section['columns']) - 1), repeatRows=1, hAlign='LEFT')
        style = [
            ('FONT', (0, 0), (-1, 0), 'Helvetica-Bold', 8.5),
            ('FONT', (1, 1), (-1, -1), 'Helvetica', 8.5),
            ('BACKGROUND', (0, 0), (-1, 0), colors.HexColor('#e8e8e8')),
            ('ALIGN', (1, 0), (-1, -1), 'RIGHT'),
            ('VALIGN', (0, 0), (-1, -1), 'MIDDLE'),
            ('LINEBELOW', (0, 0), (-1, 0), 0.8, colors.black),
            ('LINEBELOW', (0, 1), (-1, -1), 0.25, colors.HexColor('#cccccc')),
        ]
        for i in strong:
            style += [('FONT', (1, i), (-1, i), 'Helvetica-Bold', 8.5),
                      ('LINEABOVE', (0, i), (-1, i), 0.8, colors.black)]
        table.setStyle(TableStyle(style))
        elements += [table, Spacer(1, 5 * mm)]
    for note in report['notes']:
        elements.append(Paragraph(note, small))
    elements.append(Paragraph(f'Printed {timezone.localtime():%Y-%m-%d %H:%M}', small))
    doc.build(elements)

    response = HttpResponse(out.getvalue(), content_type='application/pdf')
    response['Content-Disposition'] = f'attachment; filename="{report["filename"]}.pdf"'
    return response


@login_required
def export_profit_report(request, format):
    if format not in FORMATS:
        raise Http404('Unknown export format')
    start, end, store = report_scope(request)
    report = build_report(start, end, store)
    if format == 'csv':
        return _csv(report)
    if format == 'excel':
        return _excel(report)
    from app.models.organization import OrganizationSetting
    org = OrganizationSetting.objects.first()
    name = org.organization_name if org and org.organization_name not in ('', 'None') else ''
    return _pdf(report, name)
