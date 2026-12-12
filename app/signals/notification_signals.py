"""
Stored notifications when a transfer request, a stock transfer or a stock
adjustment moves on (app/services/notifications.py). The status before the
save is read in pre_save, so a notification goes out once, on the change.
"""
from django.db.models.signals import post_save, pre_save
from django.dispatch import receiver
from django.urls import reverse

from app.models.notifications import Notification
from app.models.transactions import StockAdjustment, StockTransfer, TransferRequest
from app.services.notifications import notify


def _remember_status(sender, instance, **kwargs):
    instance._notify_old_status = (sender.objects.filter(pk=instance.pk).values_list('status', flat=True).first()
                            if instance.pk else None)


for model in (TransferRequest, StockTransfer, StockAdjustment):
    pre_save.connect(_remember_status, sender=model, dispatch_uid=f'notify_status_{model.__name__}')


def _changed_to(instance):
    new = instance.status
    return new if new != getattr(instance, '_notify_old_status', None) else None


def _name(user):
    return (user.get_full_name() or user.username) if user else 'someone'


@receiver(post_save, sender=TransferRequest, dispatch_uid='notify_transfer_request')
def transfer_request_changed(sender, instance, created, **kwargs):
    status = _changed_to(instance)
    if status not in ('approved', 'rejected'):
        return
    url = reverse('transfer_request_detail', args=[instance.pk])
    route = f'{instance.from_store.name} to {instance.to_store.name}'
    if status == 'approved':
        notify([instance.requested_by], Notification.TRANSFER, f'request-{instance.pk}-approved',
               f'Transfer request #{instance.pk} approved',
               f'Your request for stock from {route} was approved by {_name(instance.approved_by)}.', url)
    else:
        reason = (instance.note or '').rsplit('Rejection Reason:', 1)
        reason = reason[1].strip() if len(reason) == 2 else ''
        notify([instance.requested_by], Notification.TRANSFER, f'request-{instance.pk}-rejected',
               f'Transfer request #{instance.pk} rejected',
               f'Your request for stock from {route} was rejected by {_name(instance.approved_by)}.'
               + (f' Reason: {reason}' if reason else ''), url)


@receiver(post_save, sender=StockTransfer, dispatch_uid='notify_stock_transfer')
def stock_transfer_changed(sender, instance, created, **kwargs):
    status = _changed_to(instance)
    messages = {
        'in_transit': ('Stock on its way', f'is on its way from {instance.from_store.name} to {instance.to_store.name}.'),
        'completed': ('Stock received', f'from {instance.from_store.name} was received at {instance.to_store.name}.'),
        'cancelled': ('Transfer cancelled', f'from {instance.from_store.name} to {instance.to_store.name} was cancelled.'),
    }
    if status not in messages:
        return
    title, text = messages[status]
    request = instance.transfer_request
    people = [request.requested_by if request else None, instance.created_by]
    label = f'ST{instance.pk:04d}' + (f' (request #{request.pk})' if request else '')
    notify(people, Notification.TRANSFER, f'transfer-{instance.pk}-{status}', f'{title}: {label}',
           f'Transfer {label} {text}', reverse('stock_transfer_detail', args=[instance.pk]))


@receiver(post_save, sender=StockAdjustment, dispatch_uid='notify_stock_adjustment')
def stock_adjustment_changed(sender, instance, created, **kwargs):
    if _changed_to(instance) != 'applied':
        return
    ref = instance.reference or f'ADJ-{instance.pk}'
    # One notification per adjustment, however many products it has
    notify([instance.created_by], Notification.ADJUSTMENT, f'adjustment-{instance.store_id}-{ref}-applied',
           f'Stock adjustment {ref} applied',
           f'Your stock adjustment {ref} at {instance.store.name} was applied; stock has been updated.',
           reverse('stock_adjustment_detail', args=[instance.pk]))
