"""
Inventory > Compatibility: the types (Vehicle, Pipe size, ...) and values
(Bajaj Boxer, 1/2 inch, ...) products can be marked as fitting.
"""
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import ValidationError
from django.db import IntegrityError
from django.db.models import Count, Prefetch
from django.shortcuts import get_object_or_404, redirect, render
from django.views.decorators.http import require_POST

from app.models.products import CompatibilityType, CompatibilityValue


def _back(type_id=None):
    response = redirect('compatibility_list')
    if type_id:
        response['Location'] += f'#type-{type_id}'
    return response


@login_required
def compatibility_list_view(request):
    values = CompatibilityValue.objects.annotate(product_count=Count('products')).order_by('name')
    types = CompatibilityType.objects.prefetch_related(Prefetch('values', queryset=values)).order_by('name')
    return render(request, 'products/compatibility.html', {'types': types})


@login_required
@require_POST
def compatibility_type_save_view(request, type_id=None):
    ctype = get_object_or_404(CompatibilityType, pk=type_id) if type_id else CompatibilityType()
    ctype.name = request.POST.get('name', '').strip()
    ctype.description = request.POST.get('description', '').strip()
    if not ctype.name:
        messages.error(request, 'Give the type a name, e.g. "Vehicle" or "Pipe size".')
        return _back()
    if CompatibilityType.objects.filter(name__iexact=ctype.name).exclude(pk=ctype.pk).exists():
        messages.error(request, f'There is already a type called "{ctype.name}".')
        return _back()
    ctype.save()
    messages.success(request, f'Type "{ctype.name}" saved.')
    return _back(ctype.pk)


@login_required
@require_POST
def compatibility_type_delete_view(request, type_id):
    ctype = get_object_or_404(CompatibilityType, pk=type_id)
    count = ctype.values.count()
    ctype.delete()
    messages.success(request, f'Type "{ctype.name}" deleted'
                     + (f' with its {count} value{"s" if count != 1 else ""}.' if count else '.'))
    return _back()


@login_required
@require_POST
def compatibility_values_add_view(request, type_id):
    """Add one value per line."""
    ctype = get_object_or_404(CompatibilityType, pk=type_id)
    added, skipped = [], []
    for raw in request.POST.get('names', '').splitlines():
        name = raw.strip()[:120]
        if not name:
            continue
        if ctype.values.filter(name__iexact=name).exists():
            skipped.append(name)
            continue
        CompatibilityValue.objects.create(type=ctype, name=name)
        added.append(name)
    if added:
        messages.success(request, f'Added to {ctype.name}: {", ".join(added)}.')
    if skipped:
        messages.warning(request, f'Already there: {", ".join(skipped)}.')
    if not added and not skipped:
        messages.error(request, 'Type at least one value.')
    return _back(ctype.pk)


@login_required
@require_POST
def compatibility_value_save_view(request, value_id):
    value = get_object_or_404(CompatibilityValue, pk=value_id)
    value.name = request.POST.get('name', '')
    try:
        value.full_clean()
        value.save()
        messages.success(request, f'Renamed to "{value.name}".')
    except (ValidationError, IntegrityError) as e:
        messages.error(request, ' '.join(getattr(e, 'messages', [str(e)])))
    return _back(value.type_id)


@login_required
@require_POST
def compatibility_value_delete_view(request, value_id):
    value = get_object_or_404(CompatibilityValue, pk=value_id)
    count = value.products.count()
    value.delete()
    messages.success(request, f'"{value.name}" deleted'
                     + (f'; {count} product{"s" if count != 1 else ""} no longer list it.' if count else '.'))
    return _back(value.type_id)
