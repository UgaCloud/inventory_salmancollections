"""
Tell managers about stock left low with nothing ordered (app/services/restock.py).

The header bell already runs this check at most once an hour while anyone
is signed in; schedule this command (e.g. a daily cron job) to cover days
when nobody is.
"""
from django.core.management.base import BaseCommand

from app.services.restock import escalate


class Command(BaseCommand):
    help = 'Notify managers about products low for too long with nothing on order.'

    def handle(self, *args, **options):
        count = escalate()
        self.stdout.write(self.style.SUCCESS(f'{count} low product{"s" if count != 1 else ""} reported to managers.'))
