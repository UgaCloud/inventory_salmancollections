from django.shortcuts import (
    render, redirect, 
    get_object_or_404, HttpResponseRedirect
)
from django.urls import reverse
from django.contrib.auth.decorators import login_required
from django.contrib import messages

from app.forms.organization_form import *
from app.selectors.organization_selectors import *
from app.models.organization import *


def _settings_context(organization_settings, active='company', bound=None):
    """One form per section (SETTINGS_SECTIONS); `bound` is the section form that has errors."""
    sections = []
    for key, (label, form_class, icon) in SETTINGS_SECTIONS.items():
        form = bound if (bound is not None and key == active) else form_class(instance=organization_settings)
        sections.append({'key': key, 'label': label, 'icon': icon, 'form': form,
                         'has_errors': bool(bound is not None and key == active and bound.errors)})
    return {
        "currencies": get_all_currencies(),
        "organization_settings": organization_settings,
        "sections": sections,
        "active": active if active in SETTINGS_SECTIONS else 'company',
    }


@login_required
def settings_page(request):
    return render(request, 'organization/settings_page.html',
                  _settings_context(OrganizationSetting.load(), request.GET.get('tab', 'company')))


@login_required
def update_organization_settings(request):
    """Save one section of the Settings page (or, from older pages, the whole form)."""
    organization_settings = OrganizationSetting.load()
    if request.method != 'POST':
        return HttpResponseRedirect(reverse('settings_page'))

    section = request.POST.get('section')
    if section not in SETTINGS_SECTIONS:
        form = OrganizationSettingForm(request.POST, request.FILES, instance=organization_settings)
        if form.is_valid():
            form.save()
            messages.success(request, SUCCESS_EDIT_MESSAGE)
        else:
            messages.error(request, FAILURE_MESSAGE)
        return HttpResponseRedirect(reverse('settings_page'))

    label, form_class, _ = SETTINGS_SECTIONS[section]
    form = form_class(request.POST, request.FILES, instance=organization_settings)
    if not form.is_valid():
        messages.error(request, f'{label} was not saved. Please correct the errors below.')
        return render(request, 'organization/settings_page.html',
                      _settings_context(organization_settings, section, form))
    form.save()
    message = f'{label} settings saved.'
    if section == 'stock' and form.cleaned_data.get('apply_to_existing'):
        from app.models.products import Inventory
        level = form.cleaned_data['default_reorder_level']
        from django.db.models import F
        from django.utils import timezone
        changed = Inventory.objects.exclude(reorder_level=level).update(reorder_level=level)
        # Keep "low since" right for the low stock reminders and escalation
        Inventory.objects.filter(low_since__isnull=True, quantity_in_stock__lte=F('reorder_level')).update(
            low_since=timezone.now())
        Inventory.objects.filter(quantity_in_stock__gt=F('reorder_level')).exclude(low_since__isnull=True).update(
            low_since=None, escalated_at=None)
        message += f' Reorder level set to {level:,} for {changed:,} product{"s" if changed != 1 else ""} in stores.'
    messages.success(request, message)
    return HttpResponseRedirect(f"{reverse('settings_page')}?tab={section}")


@login_required
def manage_branches(request):
    if request.method == 'POST':
        form = BranchForm(request.POST)
        if form.is_valid():
            form.save()
            messages.success(request, "Branch added successfully.")
        else:
            messages.error(request, "Please correct the errors below.")
    else:
        form = BranchForm()
    context = {
        'form': form,
        'branches': get_branches()
    }
    return render(request, 'organization/branches.html', context)

@login_required
def edit_branch(request, branch_id):
    branch = get_object_or_404(Branch, id=branch_id)
    if request.method == 'POST':
        form = BranchForm(request.POST, instance=branch)
        if form.is_valid():
            form.save()
            messages.success(request, "Branch updated successfully.")
            return redirect(manage_branches)
        else:
            messages.error(request, "Please correct the errors below.")
    else:
        form = BranchForm(instance=branch)
    context = {
        'form': form,
        'branch': branch
    }
    return render(request, 'organization/edit_branch.html', context)

@login_required
def delete_branch(request, branch_id):
    branch = get_object_or_404(Branch, id=branch_id)
    branch.delete()
    messages.success(request, "Branch deleted successfully.")
    
    return redirect(manage_branches)
    
@login_required
def add_currency(request):
    if request.POST:
        code = request.POST.get('code')
        desc = request.POST.get('desc')
        cost = request.POST.get('cost')

        school_settings_services.create_currency(code, desc, cost)
        messages.success(request, SUCCESS_ADD_MESSAGE)

        return HttpResponseRedirect(reverse('settings_page'))
    messages.error(request, 'You sent a get request')
    return HttpResponseRedirect(reverse('settings_page'))

@login_required
def edit_currency_page(request, currency_id):
    currency = school_settings_selectors.get_currency(currency_id)
    if request.POST:
        code = request.POST.get('code')
        desc = request.POST.get('desc')
        cost = request.POST.get('cost')
        school_settings_services.update_currency(currency, code, desc, cost)
        messages.success(request, SUCCESS_EDIT_MESSAGE)
        return HttpResponseRedirect(reverse('settings_page'))
    context = {
        "currency": currency
    }
    return render(request, 'settings/edit_currency.html', context)


def delete_currency(request, currency_id):
    currency = school_settings_selectors.get_currency(currency_id)
    currency.delete()
    messages.success(request, DELETE_MESSAGE)
    return HttpResponseRedirect(reverse('settings_page'))
