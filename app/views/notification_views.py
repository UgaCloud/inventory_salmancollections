"""The header bell and the Notifications page (app/services/notifications.py). Open to everyone signed in."""
from django.contrib.auth.decorators import login_required
from django.core.paginator import Paginator
from django.http import JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.utils.http import url_has_allowed_host_and_scheme
from django.views.decorators.http import require_POST

from app.models.notifications import Notification
from app.services import notifications, restock


@login_required
def notification_feed_view(request):
    """JSON for the bell: refreshed every minute by base.html."""
    from app.services.restock import maybe_escalate
    maybe_escalate()        # managers told about stock left low (at most hourly)
    return JsonResponse(notifications.feed(request.user))


@login_required
def notifications_view(request):
    user = request.user
    stores = notifications.user_stores(user)
    config = notifications.settings()
    page = Paginator(user.notifications.all(), 25).get_page(request.GET.get('page'))
    return render(request, 'notifications/notifications.html', {
        'alerts': notifications.live_alerts(user),
        'low_stock': notifications.low_stock_rows(stores) if config.alert_low_stock else [],
        'expiring': notifications.expiring_batches(stores, config.alert_expiry_days) if config.alert_expiry else [],
        'expiry_days': config.alert_expiry_days,
        'restock_page': 'restock_reorder' if restock.is_manager(user) else 'restock_request',
        'page': page,
        'unread': notifications.unread_count(user),
    })


@login_required
def notification_open_view(request, notification_id):
    """Mark it read and go to what it is about."""
    note = get_object_or_404(Notification, pk=notification_id, user=request.user)
    if not note.is_read:
        note.is_read = True
        note.save(update_fields=['is_read'])
    if note.url and url_has_allowed_host_and_scheme(note.url, allowed_hosts={request.get_host()}):
        return redirect(note.url)
    return redirect('notifications')


@login_required
@require_POST
def notifications_read_all_view(request):
    request.user.notifications.filter(is_read=False).update(is_read=True)
    if request.headers.get('x-requested-with') == 'XMLHttpRequest' or request.content_type == 'application/json':
        return JsonResponse({'ok': True})
    return redirect('notifications')
