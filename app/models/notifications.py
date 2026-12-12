"""
In-app notifications stored for one person: something happened that they
should know about (their transfer request was approved, stock they asked
for was received...). Live "needs attention" alerts (low stock, approvals
waiting) are not stored: app/services/notifications.py works them out on
each look, so they go away once dealt with.
"""
from django.contrib.auth.models import User
from django.db import models

__all__ = ["Notification", "StockAlertSnooze"]


class Notification(models.Model):
    TRANSFER = 'transfer'
    ADJUSTMENT = 'adjustment'
    STOCK = 'stock'
    SALE = 'sale'
    KIND_CHOICES = [
        (TRANSFER, 'Transfers'),
        (ADJUSTMENT, 'Stock adjustments'),
        (STOCK, 'Low stock'),
        (SALE, 'Sales'),
    ]

    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name='notifications')
    kind = models.CharField(max_length=20, choices=KIND_CHOICES)
    title = models.CharField(max_length=150)
    message = models.TextField(blank=True)
    url = models.CharField(max_length=300, blank=True)
    # Stops the same event notifying a person twice (e.g. a multi-line adjustment)
    key = models.CharField(max_length=120)
    is_read = models.BooleanField(default=False)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-created_at', '-id']
        constraints = [models.UniqueConstraint(fields=['user', 'key'], name='unique_notification_per_user')]
        indexes = [models.Index(fields=['user', 'is_read', '-created_at'])]

    def __str__(self):
        return f'{self.user}: {self.title}'


class StockAlertSnooze(models.Model):
    """One person hiding a store's low-stock alerts until a time ("Remind me tomorrow")."""
    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name='stock_alert_snoozes')
    store = models.ForeignKey('app.StoreLocation', on_delete=models.CASCADE, related_name='+')
    until = models.DateTimeField()

    class Meta:
        constraints = [models.UniqueConstraint(fields=['user', 'store'], name='unique_stock_snooze')]

    def __str__(self):
        return f'{self.user} snoozed {self.store} until {self.until}'
