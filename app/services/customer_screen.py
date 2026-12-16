"""
The customer screen: a TV in the shop showing which receipt numbers are
ready to collect (cashier step on, app/services/sale_flow.py).

Each store has its own address with a random key, opened without signing in:
staff sessions end after a few idle minutes, and a signed-in browser should
not stand in front of customers. Anyone with the address can open it, so it
shows receipt numbers only: no names, items or amounts. A manager can
replace the address (the old one stops working) or switch the screen off.
"""
import secrets

from django.utils import timezone

from app.services import sale_flow

READY_SHOWN, WAITING_SHOWN = 18, 12


def new_key(store):
    store.screen_key = secrets.token_urlsafe(32)
    store.save(update_fields=['screen_key'])


def switch_off(store):
    store.screen_key = None
    store.save(update_fields=['screen_key'])


def _numbers(sales, limit):
    """Receipt numbers split for display: ALP2026-0007 -> a small ALP2026 and a big 0007."""
    shown = []
    for pk, receipt_no in sales.values_list('pk', 'receipt_no')[:limit]:
        prefix, dash, tail = receipt_no.rpartition('-')
        shown.append({'id': pk, 'prefix': prefix, 'number': tail})
    return shown


def content(store):
    """Today's sales only: uncollected ones from earlier days would fill the screen."""
    today = timezone.localdate()
    ready = sale_flow.ready([store]).filter(approved_at__date=today).order_by('-approved_at')    # newest first
    waiting = sale_flow.awaiting([store]).filter(created_at__date=today)
    return {
        'ready': _numbers(ready, READY_SHOWN),
        'ready_more': max(0, ready.count() - READY_SHOWN),
        'waiting': _numbers(waiting, WAITING_SHOWN),
        'waiting_more': max(0, waiting.count() - WAITING_SHOWN),
    }
