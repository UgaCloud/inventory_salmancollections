"""
Closing date and audit trail for money records (app/services/controls.py).
pre_save loads the stored row once: the lock rule compares it with the new
values, and post_save logs what changed.
"""
from django.apps import apps
from django.db.models.signals import post_save, pre_delete, pre_save

from app.services import controls

WATCHED = set(controls.LOCK_RULES) | set(controls.AUDITED)


def _before_save(sender, instance, raw=False, **kwargs):
    if raw:
        return
    old = sender._base_manager.filter(pk=instance.pk).first() if instance.pk else None
    rule = controls.LOCK_RULES.get(sender.__name__)
    if rule:
        rule(old, instance)
    if sender.__name__ in controls.AUDITED:
        instance._audit_old = controls.snapshot(old) if old is not None else None


def _after_save(sender, instance, created, raw=False, **kwargs):
    if raw or sender.__name__ not in controls.AUDITED:
        return
    if sender.__name__ == 'JournalEntry':
        return            # manual entries are logged by save_manual_entry, once their lines exist
    old = getattr(instance, '_audit_old', None)
    new = controls.snapshot(instance)
    changes = controls.diff(sender, old or {}, new)
    if old is None:
        controls.log(instance, 'create', changes)
    elif changes:
        controls.log(instance, 'update', changes)
    instance._audit_old = new


def _before_delete(sender, instance, **kwargs):
    rule = controls.LOCK_RULES.get(sender.__name__)
    if rule:
        rule(instance, None)
    if sender.__name__ in controls.AUDITED and not (sender.__name__ == 'JournalEntry' and not instance.is_manual):
        controls.log(instance, 'delete', controls.diff(sender, controls.snapshot(instance), {}))


for name in WATCHED:
    model = apps.get_model('app', name)
    pre_save.connect(_before_save, sender=model, dispatch_uid=f'controls-pre-save-{name}')
    post_save.connect(_after_save, sender=model, dispatch_uid=f'controls-post-save-{name}')
    pre_delete.connect(_before_delete, sender=model, dispatch_uid=f'controls-pre-delete-{name}')
