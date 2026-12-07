"""
Regenerate every cash flow entry from the records it comes from
(app/services/cash_flows.py): sales count what was paid at the sale,
customers' later payments are added, purchase orders count what was paid.

Dry run by default (shows the totals before and after, then rolls back);
pass --apply to save. Re-closes nothing: re-close days on the Daily Cash
page if their figures should be refreshed.
"""
from django.core.management.base import BaseCommand
from django.db import transaction
from django.db.models import Count, Sum


def _totals():
    from app.models.finance import CashFlow
    rows = (CashFlow.objects.values('transaction_type', 'payment_method__name')
            .annotate(n=Count('id'), total=Sum('amount')).order_by('transaction_type', 'payment_method__name'))
    return {(r['transaction_type'], r['payment_method__name'] or '-'): (r['n'], int(r['total'] or 0)) for r in rows}


class Command(BaseCommand):
    help = 'Rebuild cash flow entries from sales, payments, purchases, expenses and bank transactions.'

    def add_arguments(self, parser):
        parser.add_argument('--apply', action='store_true', help='Save the changes (default: dry run).')

    def handle(self, *args, **options):
        from app.services.cash_flows import rebuild_all

        before = _totals()
        with transaction.atomic():
            counts = rebuild_all()
            after = _totals()
            if not options['apply']:
                transaction.set_rollback(True)

        self.stdout.write(f"{'type':12} {'method':14} {'before':>22} {'after':>22}")
        for key in sorted(set(before) | set(after)):
            b = before.get(key, (0, 0))
            a = after.get(key, (0, 0))
            self.stdout.write(f'{key[0]:12} {key[1]:14} {b[0]:5} {b[1]:>16,} {a[0]:5} {a[1]:>16,}')
        net_b = sum(v[1] for v in before.values())
        net_a = sum(v[1] for v in after.values())
        self.stdout.write(f"{'NET':27} {net_b:>22,} {net_a:>22,}")
        self.stdout.write(f'Sources: {counts}')
        self.stdout.write(self.style.SUCCESS('Applied.') if options['apply']
                          else self.style.WARNING('Dry run: nothing saved. Re-run with --apply.'))
