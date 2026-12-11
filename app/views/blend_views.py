"""House blends (named recipes) and the blend usage report. See app.services.blends."""
from django.utils import timezone
from datetime import date

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.db import transaction
from django.db.models import Count, F, Sum
from django.shortcuts import get_object_or_404, redirect, render
from django.utils.dateparse import parse_date
from django.views.decorators.http import require_POST

from app.forms.blend_forms import BlendRecipeForm, BlendRecipeItemFormSet
from app.models.blends import BlendRecipe
from app.models.products import StoreLocation
from app.models.transactions import SalesItem
from app.services.blends import blends_enabled, bottle_price


def _blends_off(request):
    if blends_enabled():
        return None
    messages.info(request, 'Blends are switched off. Turn on "Sell blends" in Settings > Company Profile.')
    return redirect('settings_page')


@login_required
def blend_recipe_list_view(request):
    if (off := _blends_off(request)):
        return off
    recipes = BlendRecipe.objects.select_related('bottle').prefetch_related('items__product')
    rows = []
    for recipe in recipes:
        unit, price, problem = bottle_price(recipe.bottle)
        rows.append({'recipe': recipe, 'price': price, 'problem': problem})
    return render(request, 'sales/blend_recipes.html', {'rows': rows})


@login_required
def blend_recipe_save_view(request, recipe_id=None):
    if (off := _blends_off(request)):
        return off
    recipe = get_object_or_404(BlendRecipe, pk=recipe_id) if recipe_id else BlendRecipe()
    if request.method == 'POST':
        form = BlendRecipeForm(request.POST, instance=recipe)
        if form.is_valid():
            recipe = form.save(commit=False)
            formset = BlendRecipeItemFormSet(request.POST, instance=recipe)
            if formset.is_valid():
                with transaction.atomic():
                    recipe.save()
                    formset.save()
                messages.success(request, f'House blend "{recipe.name}" saved.')
                return redirect('blend_recipe_list')
        else:
            formset = BlendRecipeItemFormSet(request.POST, instance=recipe)
            formset.is_valid()
    else:
        form = BlendRecipeForm(instance=recipe)
        formset = BlendRecipeItemFormSet(instance=recipe)
    bottles = {p.pk: p.blend_capacity for p in form.fields['bottle'].queryset}
    return render(request, 'sales/blend_recipe_form.html', {
        'form': form, 'formset': formset, 'recipe': recipe if recipe.pk else None, 'bottle_capacity': bottles,
    })


@login_required
@require_POST
def blend_recipe_delete_view(request, recipe_id):
    recipe = get_object_or_404(BlendRecipe, pk=recipe_id)
    name = recipe.name
    recipe.delete()  # sales keep the blend's name on their lines
    messages.success(request, f'House blend "{name}" deleted.')
    return redirect('blend_recipe_list')


@login_required
def blend_usage_report_view(request):
    """
    For a period: how much of each product went into blends (for reordering)
    and how many blends of each bottle were sold, for how much.
    """
    if (off := _blends_off(request)):
        return off
    today = timezone.localdate()
    start = parse_date(request.GET.get('start', '') or '') or today.replace(day=1)
    end = parse_date(request.GET.get('end', '') or '') or today
    store_id = request.GET.get('store', '')

    lines = SalesItem.objects.filter(is_cancelled=False, order__is_cancelled=False,
                                     order__sale_date__gte=start, order__sale_date__lte=end)
    if store_id.isdigit():
        lines = lines.filter(order__store_id=int(store_id))

    ingredients = (lines.filter(blend_parent__isnull=False)
                   .values('product_id', 'product__name', 'unit__name')
                   .annotate(used=Sum('base_quantity'), blends=Count('blend_parent', distinct=True))
                   .order_by('-used', 'product__name'))
    bottles = (lines.filter(is_blend=True)
               .values('product_id', 'product__name')
               .annotate(sold=Sum('quantity'), revenue=Sum(F('quantity') * F('sale_price')))
               .order_by('-sold', 'product__name'))
    named = (lines.filter(is_blend=True)
             .values('blend_name')
             .annotate(sold=Sum('quantity'))
             .order_by('-sold', 'blend_name'))
    return render(request, 'reports/blend_usage.html', {
        'ingredients': ingredients, 'bottles': bottles, 'named': named,
        'total_blends': sum(b['sold'] for b in bottles),
        'total_revenue': sum(b['revenue'] or 0 for b in bottles),
        'start': start, 'end': end, 'stores': StoreLocation.objects.order_by('name'),
        'selected_store': store_id,
    })
