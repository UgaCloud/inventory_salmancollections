"""
User and role management is open to admins and managers
(app/utils/module_mapping.py). Managers must not be able to make anyone an
admin, themselves included, or change an admin's account: only admins can
create, edit, delete or hand out roles marked superuser (the Admin role),
and only admins can edit, deactivate, delete or re-role an admin.
"""
from django.core.exceptions import PermissionDenied

from app.services.daily_cash import is_admin_user


def assignable_roles(actor, roles):
    """The roles this person may hand out: admins all, managers all but admin roles."""
    return roles if is_admin_user(actor) else roles.filter(is_superuser=False)


def limit_role_choices(form, actor, field='roles'):
    if field in form.fields:
        form.fields[field].queryset = assignable_roles(actor, form.fields[field].queryset)
    return form


def lock_superuser_flag(form, actor):
    """Managers see the role's superuser box but cannot change it."""
    if not is_admin_user(actor) and 'is_superuser' in form.fields:
        form.fields['is_superuser'].disabled = True
        form.fields['is_superuser'].help_text = 'Only admins can make a role an admin role.'
    return form


def check_role(actor, role):
    if role.is_superuser and not is_admin_user(actor):
        raise PermissionDenied(f'Only admins can change the "{role.name}" role or give it to anyone.')


def check_account(actor, user):
    if user is not None and is_admin_user(user) and not is_admin_user(actor):
        raise PermissionDenied(f'Only admins can change the account of {user.username}, an admin.')
