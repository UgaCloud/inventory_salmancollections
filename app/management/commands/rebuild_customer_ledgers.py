"""
Rebuild every customer's ledger from their sales and payments.

    python manage.py rebuild_customer_ledgers --dry-run   # report only
    python manage.py rebuild_customer_ledgers             # apply

Older ledgers drifted from the records they summarise: sales with no SALE
debit, payments with no Payment record, duplicated rows. This rebuilds them
from the source records, in two steps per customer.

1. At-sale payments. For each non-cancelled sale, the amount paid AT the
   sale is amount_paid minus later customer payments allocated to it
   (PaymentAllocation). That amount should be one Payment with the receipt
   number as reference:
     * one already exists: nothing to do;
     * an older Payment without a reference, not allocated to any sale, of
       exactly that amount and on the sale date exists: it gets the receipt
       number as reference (so editing the sale later finds it instead of
       creating a duplicate);
     * otherwise a Payment is created, dated on the sale date.

2. Ledger. All of the customer's ledger rows are replaced by:
     * SALE debit of each sale's total ("Sale (Receipt: X)"), on the sale date;
     * for a cancelled sale, as cancelling does today: ADJUSTMENT credit of
       the total and, if a Payment carries its receipt number, a REFUND debit
       of that payment, on the cancellation date;
     * for each sales return, its ADJUSTMENT credit and REFUND debit
       (app/services/sales_returns.py return_ledger_rows);
     * PAYMENT credit of every Payment ("Payment received (Ref: X)", the
       wording the Payment signal uses), on the payment date.
   The stored balance is then recomputed (debits - credits).

The result is balance = sales owed - payments not tied to a sale, i.e. the
open sale balances minus any unallocated payments (customer credit).
Any ledger row that is not one of these kinds (e.g. a manual adjustment)
makes the command stop without changing anything. Safe to run
more than once: a second run produces the same ledger.
"""
import datetime
from collections import defaultdict

from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.db.models import Sum
from django.utils import timezone

from app.models.customers import Customer, CustomerLedger, Payment, PaymentAllocation
from app.models.transactions import Sales, SalesReturn
from app.services.sales_returns import return_ledger_rows


class DryRun(Exception):
    pass


def on_date(day):
    return timezone.make_aware(datetime.datetime.combine(day, datetime.time(12, 0)))


def at_sale_amount(sale):
    later = PaymentAllocation.objects.filter(sale=sale).exclude(
        payment__reference=sale.receipt_no).aggregate(t=Sum('amount'))['t'] or 0
    return int(sale.amount_paid) - int(later)


class Command(BaseCommand):
    help = "Rebuild customer ledgers from sales and payments (see module docstring)."

    def add_arguments(self, parser):
        parser.add_argument('--dry-run', action='store_true', help='Report changes without saving them.')

    def handle(self, *args, dry_run=False, **options):
        # Rows this command regenerates: SALE, PAYMENT and the reversal rows
        # cancelling a sale writes. Anything else (e.g. a manual adjustment)
        # would be lost, so stop.
        other = (CustomerLedger.objects.exclude(transaction_type__in=['SALE', 'PAYMENT'])
                 .exclude(transaction_type='ADJUSTMENT', description__startswith='Sale cancelled (Receipt: ')
                 .exclude(transaction_type='REFUND', description__startswith='Refund for cancelled sale (Receipt: ')
                 .exclude(transaction_type='ADJUSTMENT', description__startswith='Sales return ')
                 .exclude(transaction_type='REFUND', description__startswith='Refund for sales return '))
        if other.exists():
            raise CommandError(f'{other.count()} ledger row(s) are not sale, payment or cancellation '
                               f'rows; not rebuilding, they would be lost.')

        linked, created, review = [], [], []
        report = []
        try:
            with transaction.atomic():
                for customer in Customer.objects.order_by('pk'):
                    before = customer.balance  # creating a Payment below re-saves it
                    sales = list(Sales.objects.filter(customer=customer).order_by('sale_date', 'pk'))

                    # 1. at-sale payments
                    for sale in sales:
                        if sale.is_cancelled:
                            continue
                        amount = at_sale_amount(sale)
                        if amount <= 0 or Payment.objects.filter(reference=sale.receipt_no).exists():
                            continue
                        if not sale.items.exists():
                            review.append(f'{sale.receipt_no} ({customer.name}): no sale lines, total '
                                          f'{sale.total_amount}, paid {sale.amount_paid}')
                        old = (Payment.objects.filter(customer=customer, amount=amount,
                                                      payment_date__date=sale.sale_date,
                                                      allocations__isnull=True)
                               .filter(reference__isnull=True) | Payment.objects.filter(
                                   customer=customer, amount=amount, payment_date__date=sale.sale_date,
                                   allocations__isnull=True, reference='')).order_by('pk').first()
                        if old:
                            Payment.objects.filter(pk=old.pk).update(reference=sale.receipt_no)
                            linked.append(f'{sale.receipt_no} <- Payment #{old.pk} ({amount})')
                        elif sale.payment_method_id:
                            p = Payment.objects.create(customer=customer, amount=amount,
                                                       payment_method_id=sale.payment_method_id,
                                                       reference=sale.receipt_no,
                                                       note=f'Payment for sale {sale.receipt_no}')
                            Payment.objects.filter(pk=p.pk).update(payment_date=on_date(sale.sale_date))
                            created.append(f'{sale.receipt_no}: {amount}')
                        else:
                            review.append(f'{sale.receipt_no} ({customer.name}): paid {amount} at sale '
                                          f'but no payment method; no Payment created')

                    # 2. ledger
                    rows = []  # (date, type, description, debit, credit, note)
                    for sale in sales:
                        receipt = sale.receipt_no
                        rows.append((on_date(sale.sale_date), 'SALE', f'Sale (Receipt: {receipt})',
                                     sale.total_amount, 0, sale.note or ''))
                        if sale.is_cancelled:
                            when = sale.cancelled_at or on_date(sale.sale_date)
                            rows.append((when, 'ADJUSTMENT', f'Sale cancelled (Receipt: {receipt})',
                                         0, sale.total_amount, sale.cancellation_reason or ''))
                            refund = Payment.objects.filter(customer=customer, reference=receipt).aggregate(
                                t=Sum('amount'))['t'] or 0
                            if refund:
                                rows.append((when, 'REFUND', f'Refund for cancelled sale (Receipt: {receipt})',
                                             refund, 0, sale.cancellation_reason or ''))
                    for ret in SalesReturn.objects.filter(sale__customer=customer).select_related('sale'):
                        when = ret.created_at if timezone.localtime(ret.created_at).date() == ret.date \
                            else on_date(ret.date)
                        for kind, desc, debit, credit, note in return_ledger_rows(ret):
                            rows.append((when, kind, desc, debit, credit, note))
                    for p in Payment.objects.filter(customer=customer):
                        rows.append((p.payment_date, 'PAYMENT', f'Payment received (Ref: {p.reference})',
                                     0, p.amount, p.note or ''))

                    old_rows = customer.ledger_entries.count()
                    customer.ledger_entries.all().delete()
                    for when, kind, desc, debit, credit, note in sorted(rows, key=lambda r: r[0]):
                        entry = CustomerLedger.objects.create(customer=customer, transaction_type=kind,
                                                              description=desc, debit=debit, credit=credit,
                                                              note=note)
                        CustomerLedger.objects.filter(pk=entry.pk).update(date=when)

                    debit = sum(r[3] for r in rows)
                    credit = sum(r[4] for r in rows)
                    after = debit - credit
                    Customer.objects.filter(pk=customer.pk).update(balance=after)

                    open_balances = sum(s.balance for s in sales if not s.is_cancelled)
                    unallocated = defaultdict(int)
                    for p in Payment.objects.filter(customer=customer):
                        allocated = p.allocations.aggregate(t=Sum('amount'))['t'] or 0
                        tied = Sales.objects.filter(receipt_no=p.reference).exists() if p.reference else False
                        if not tied and p.amount > allocated:
                            unallocated[p.pk] = int(p.amount - allocated)
                    report.append((customer, before, after, old_rows, len(rows), open_balances, dict(unallocated)))

                if dry_run:
                    raise DryRun
        except DryRun:
            pass

        self.stdout.write(f"At-sale payments: {len(linked)} linked to an existing Payment, "
                          f"{len(created)} created.")
        for line in linked:
            self.stdout.write(f"  linked  {line}")
        for line in created:
            self.stdout.write(f"  created {line}")
        self.stdout.write(f"{'Would rebuild' if dry_run else 'Rebuilt'} ledgers (customer: balance before -> after; "
                          f"rows before -> after; open sale balances; unallocated payments):")
        for customer, before, after, old_rows, new_rows, open_balances, unallocated in report:
            extra = ', '.join(f'#{pk}: {amt}' for pk, amt in unallocated.items()) or '-'
            self.stdout.write(f"  {customer.name}: {before} -> {after}; {old_rows} -> {new_rows} rows; "
                              f"open {open_balances}; unallocated {extra}")
        if review:
            self.stdout.write(self.style.WARNING(f"{len(review)} item(s) for review:"))
            for line in review:
                self.stdout.write(f"  {line}")
        if dry_run:
            self.stdout.write(self.style.NOTICE("Dry run: nothing was saved."))
