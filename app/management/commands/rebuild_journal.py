"""
Regenerate every automatic journal entry from the business records
(app/services/accounting.py). Manual journal entries are kept.

    python manage.py rebuild_journal

Run it once after deploying the accounting module, and whenever costs were
corrected after the fact (a sale's cost of goods is worked out when it is
posted, from the purchase costs known for its date).
"""
from django.core.management.base import BaseCommand

from app.services import accounting


class Command(BaseCommand):
    help = 'Regenerate the automatic journal entries from sales, payments, purchases, expenses and bank records.'

    def handle(self, *args, **options):
        counts = accounting.rebuild_all()
        for label, n in counts.items():
            self.stdout.write(f'  {label}: {n}')
        tb = accounting.trial_balance()
        status = 'balanced' if tb['balanced'] else 'NOT BALANCED'
        self.stdout.write(self.style.SUCCESS(
            f"Trial balance: debits {tb['total_debit']:,} / credits {tb['total_credit']:,} ({status})"))
