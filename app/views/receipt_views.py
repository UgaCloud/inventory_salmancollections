"""The printable receipt or order slip of a sale (app/services/receipts.py)."""
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied
from django.http import Http404
from django.shortcuts import get_object_or_404, render
from django.utils import timezone

from app.models.organization import OrganizationSetting
from app.models.receipts import SalePrint
from app.models.transactions import Sales
from app.services import receipts, vat


def can_print_receipts(user):
    """Sales staff, cashiers (who print on payment) and dispatchers (who check receipts)."""
    from app.utils.module_mapping import user_has_module_access
    return any(user_has_module_access(user, m) for m in (4, 17, 18))


@login_required
def sale_receipt_view(request, pk):
    if not can_print_receipts(request.user):
        raise PermissionDenied('Your role does not include printing receipts.')
    sale = get_object_or_404(Sales.objects.select_related('customer', 'store', 'recorded_by', 'approved_by',
                                                          'payment_method'), pk=pk)
    kind = receipts.kind_for(sale, request.GET.get('kind'))
    if not receipts.can_print(sale, kind):
        raise Http404('Order slips are switched off in Settings > Receipts.')
    settings = receipts.config()
    paper = request.GET.get('paper')
    if paper not in dict(OrganizationSetting.RECEIPT_PAPER_CHOICES):
        paper = settings.receipt_paper
    copies_before = receipts.record_print(sale, request.user, kind)
    return render(request, 'sales/receipt.html', {
        'sale': sale,
        'kind': kind,
        'is_slip': kind == SalePrint.SLIP,
        'copy_number': copies_before + 1 if kind == SalePrint.RECEIPT and copies_before else 0,
        'lines': receipts.lines(sale),
        'vat_amount': vat.sale_vat(sale),
        'barcode': receipts.barcode_svg(sale.receipt_no),
        'paper': paper,
        'settings': settings,
        'auto': request.GET.get('auto') == '1',
        'printed_at': timezone.localtime(),
    })
