from django.db.models import Q
from django.http import JsonResponse
from app.models.products import Product
from django.views.decorators.http import require_GET
from django.contrib.auth.decorators import login_required

@require_GET
@login_required
def product_autocomplete(request):
    term = request.GET.get('term', '')
    # Name, SKU, or what the product fits (Inventory > Compatibility)
    products = Product.objects.filter(
        Q(name__icontains=term) | Q(sku__icontains=term) | Q(compatible_with__name__icontains=term)
    ).distinct().order_by('name')[:10]
    results = [
        {'label': p.name, 'value': p.name, 'id': p.id}
        for p in products
    ]
    return JsonResponse(results, safe=False)
