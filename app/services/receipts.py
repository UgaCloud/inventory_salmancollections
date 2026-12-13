"""
Sales receipts and order slips, printed from the browser (any printer with
a driver: 80 or 58 mm thermal rolls, or A4). Settings > Receipts.

- A receipt shows what was paid. Reprints say COPY and how many times the
  receipt was printed, so one receipt can't be used to collect goods twice.
- An order slip (cashier step on, sale awaiting payment) says it is not a
  receipt: the customer takes it to the cashier.

Every print is logged (SalePrint). After a sale is saved or paid, the next
page prints it by itself (pending_print / the print_receipt context).
"""
import re

from django.urls import reverse

from app.models.receipts import SalePrint
from app.models.transactions import Sales

SESSION_KEY = 'print_receipt'


def config():
    from app.models.organization import OrganizationSetting
    return OrganizationSetting.load()


def kind_for(sale, asked=None):
    """What can be printed for this sale now: an unpaid sale awaiting the cashier gets a slip."""
    if sale.stage == Sales.AWAITING_PAYMENT and not sale.is_cancelled:
        return SalePrint.SLIP
    return SalePrint.SLIP if asked == SalePrint.SLIP else SalePrint.RECEIPT


def record_print(sale, user, kind):
    """Log a print; returns how many of this kind were printed before (0 = the original)."""
    before = sale.prints.filter(kind=kind).count()
    SalePrint.objects.create(sale=sale, kind=kind, printed_by=user if user and user.is_authenticated else None)
    return before


def barcode_svg(value, height=34):
    """The receipt number as a Code 128 barcode (inline SVG), for scanning at the cashier or dispatch."""
    from reportlab.graphics import renderSVG
    from reportlab.graphics.barcode import createBarcodeDrawing
    drawing = createBarcodeDrawing('Code128', value=value, barHeight=height, barWidth=1.0,
                                   humanReadable=False, quiet=False)
    svg = renderSVG.drawToString(drawing)
    svg = svg[svg.index('<svg'):]                                     # drop the XML prolog and doctype
    return re.sub(r'<svg width="[^"]*" height="[^"]*"', '<svg class="barcode"', svg, count=1)


def lines(sale):
    """The receipt's lines: normal lines and blend bottles (their contents nested)."""
    return (sale.items.filter(blend_parent__isnull=True, is_cancelled=False).order_by('id')
            .select_related('product', 'unit')
            .prefetch_related('blend_ingredients__product', 'blend_ingredients__unit'))


def url(sale, kind=None, auto=False):
    query = []
    if kind_for(sale, kind) == SalePrint.SLIP:
        query.append('kind=slip')
    if auto:
        query.append('auto=1')
    return reverse('sale_receipt', args=[sale.pk]) + ('?' + '&'.join(query) if query else '')


def can_print(sale, kind=None):
    """An order slip only when slips are switched on; receipts always."""
    return kind_for(sale, kind) == SalePrint.RECEIPT or config().order_slips


def auto_url(sale, kind=None):
    """The address that prints this sale by itself, if "Print automatically" is on."""
    if not config().receipt_auto_print or not can_print(sale, kind):
        return None
    return url(sale, kind, auto=True)


def print_next_page(request, sale, kind=None):
    """Have the next page print this sale (when "Print automatically" is on)."""
    link = auto_url(sale, kind)
    if link:
        request.session[SESSION_KEY] = link
    return link


def pending_print(request):
    """The receipt to print on this page, once (see print_next_page)."""
    if not getattr(request, 'session', None) or request.headers.get('x-requested-with') == 'XMLHttpRequest':
        return None
    return request.session.pop(SESSION_KEY, None)
