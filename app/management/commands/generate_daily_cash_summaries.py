from datetime import timedelta

from django.core.management.base import BaseCommand, CommandError
from django.utils import timezone
from django.utils.dateparse import parse_date

from app.models.finance import DailyCashSummary
from app.models.products import StoreLocation
from app.services.daily_cash import close_day


class Command(BaseCommand):
    help = (
        "Write each active store's daily cash summary (cash only) for a day: "
        "yesterday by default, by local date. Runs nightly from cron. A day an "
        "admin already closed with a cash count is left alone."
    )

    def add_arguments(self, parser):
        parser.add_argument('--date', help='Day to summarise, YYYY-MM-DD (default: yesterday)')

    def handle(self, *args, **options):
        if options.get('date'):
            day = parse_date(options['date'])
            if not day:
                raise CommandError('--date must be YYYY-MM-DD')
        else:
            day = timezone.localdate() - timedelta(days=1)
        if day > timezone.localdate():
            raise CommandError("Can't summarise a day that hasn't happened yet.")

        for store in StoreLocation.objects.filter(is_active=True).order_by('name'):
            if DailyCashSummary.objects.filter(store=store, date=day, cash_counted=True).exists():
                self.stdout.write(f"{store} {day}: already closed with a cash count, skipped")
                continue
            summary, figures = close_day(store, day, note='Automatic summary (cash not counted)')
            self.stdout.write(self.style.SUCCESS(
                f"{store} {day}: opening {int(figures.opening):,}, in {int(figures.cash_in):,}, "
                f"out {int(figures.cash_out):,}, expected {int(figures.expected):,}"
            ))
