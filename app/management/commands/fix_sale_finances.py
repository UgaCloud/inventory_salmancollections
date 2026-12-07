"""
One-off correction of historical sale money data (audit item 12).

    python manage.py fix_sale_finances --dry-run   # report only, change nothing
    python manage.py fix_sale_finances             # apply

For each sale:
  * Cancelled: add the reversing ledger / cash-flow entries that cancelling
    now creates (reverse_sale_finance; skipped if already present).
  * Not cancelled, with lines:
      - total_amount = sum(quantity x sale_price) of its lines;
      - a sale recorded as fully settled (balance 0 and status Fulfilled)
        stays fully paid: amount_paid = total. Otherwise amount_paid is
        capped at the total;
      - balance = total - amount_paid, status recomputed.
    Then its existing Payment / CustomerLedger / CashFlow rows are brought in
    line (sync_sale_finance with create_missing=False); the sale's own Payment
    is amount_paid minus later payments allocated to it. A paid customer sale
    with NO Payment record keeps its ledger rows as they are, so no false
    debt is created; it is listed for manual review.
  * Without lines: left untouched (nothing to recompute from).

Safe to run more than once: a second run changes nothing.
"""
from django.core.management.base import BaseCommand
from django.db import transaction

from app.models.customers import Payment
from app.models.transactions import Sales
from app.views.salehelp import reverse_sale_finance, sync_sale_finance


class DryRun(Exception):
    pass


class Command(BaseCommand):
    help = "Recompute sale totals/balances from their lines and resync payments, ledger and cash flow."

    def add_arguments(self, parser):
        parser.add_argument('--dry-run', action='store_true', help='Report changes without saving them.')

    def handle(self, *args, dry_run=False, **options):
        changed, cancelled, review = [], [], []
        try:
            with transaction.atomic():
                for sale in Sales.objects.select_related('customer').order_by('id'):
                    if sale.is_cancelled:
                        cancelled.append(sale.receipt_no)
                        reverse_sale_finance(sale)
                        continue

                    lines = list(sale.items.all())
                    if not lines:
                        continue

                    total = int(sum(item.amount() for item in lines))
                    settled = sale.balance == 0 and str(sale.status).upper() == 'FULFILLED'
                    paid = total if settled else min(max(int(sale.amount_paid), 0), total)
                    before = (sale.total_amount, sale.amount_paid, sale.balance, sale.status)

                    sale.total_amount = total
                    sale.amount_paid = paid
                    sale.balance = total - paid
                    sale.status = sale.resolve_status()
                    after = (sale.total_amount, sale.amount_paid, sale.balance, sale.status)
                    if before != after:
                        # .update(), not save(): Sales post_save recomputes the
                        # customer's balance from the ledger, which would
                        # rewrite balances whose ledger rows did not change
                        Sales.objects.filter(pk=sale.pk).update(
                            total_amount=total, amount_paid=paid, balance=total - paid, status=sale.status)
                        changed.append((sale.receipt_no, before, after))

                    has_payment = Payment.objects.filter(reference=sale.receipt_no).exists()
                    if sale.customer_id and sale.amount_paid > 0 and not has_payment:
                        review.append(sale.receipt_no)
                        continue
                    sync_sale_finance(sale, create_missing=False)

                if dry_run:
                    raise DryRun
        except DryRun:
            pass

        verb = 'Would change' if dry_run else 'Changed'
        self.stdout.write(f"{verb} {len(changed)} sale(s) (total, paid, balance, status):")
        for receipt, before, after in changed:
            self.stdout.write(f"  {receipt}: {before} -> {after}")
        self.stdout.write(f"{'Would reverse' if dry_run else 'Reversed'} finance for "
                          f"{len(cancelled)} cancelled sale(s): {', '.join(cancelled) or '-'}")
        if review:
            self.stdout.write(self.style.WARNING(
                f"{len(review)} paid customer sale(s) have no Payment record; their ledger rows were left "
                f"unchanged, review manually: {', '.join(review)}"))
        if dry_run:
            self.stdout.write(self.style.NOTICE("Dry run: nothing was saved."))
