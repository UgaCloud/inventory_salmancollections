from django.utils import timezone
from django.shortcuts import render, redirect
from django.urls import reverse
from django.contrib.auth import login, logout
from django.contrib.auth.forms import AuthenticationForm, UserCreationForm
from django.contrib.auth.decorators import login_required
from django.http import JsonResponse
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_http_methods
import json
import time

from app.selectors.organization_selectors import *
from app.selectors.product_selectors import *
from app.selectors.transaction_selectors import *
from app.selectors.expense_selectors import get_total_expenses, get_all_expenses
from app.selectors.customer_selectors import *
from app.selectors.product_selectors import get_top_categories_by_sales
from app.selectors.supplier_selectors import *

from app.models.human_resource import UserProfile
from app.models.expense import Expense
from django.db.models import Sum

# In your views.py
from django.contrib import messages
from django.contrib.auth.models import User
from datetime import datetime




@login_required
def index_view(request):
    from app.selectors.transaction_selectors import get_order_statistics
    from django.core.serializers import serialize
    from django.db.models import QuerySet
    from decimal import Decimal
    import json
    from datetime import date, timedelta

    user = request.user

    # Helper function to serialize querysets
    def serialize_queryset(queryset, fields=None):
        if not queryset:
            return []
        if isinstance(queryset, QuerySet):
            return list(queryset.values(*fields) if fields else queryset.values())
        return []

    # Helper function to handle decimals
    def decimal_to_float(obj):
        if isinstance(obj, Decimal):
            return float(obj)
        return obj

    # Lists for the dashboard templates. They are passed as model objects /
    # value rows because the templates read related fields and format dates
    # (e.g. sale.customer.name, purchase.supplier.name, expense.date|date).
    from app.models.transactions import Sales, SalesItem, PurchaseOrder
    top_selling_products = list(
        SalesItem.objects.filter(order__is_cancelled=False, is_cancelled=False)
        .values('product__id', 'product__name').annotate(total_sold=Sum('base_quantity'))
        .order_by('-total_sold')[:5]
    )
    low_stock_products = list(get_low_stock_products(limit=8))
    recent_stock_adjustments = list(get_recent_stock_adjustments(10))
    # Admin dashboard: everyone's sales; Sales dashboard: this user's
    recent_sales_transactions = list(
        Sales.objects.filter(is_cancelled=False).select_related('customer').order_by('-created_at')[:5]
    )
    recent_sales = list(
        Sales.objects.filter(is_cancelled=False, recorded_by=user).select_related('customer').order_by('-created_at')[:5]
    )
    recent_purchase_orders = list(PurchaseOrder.objects.select_related('supplier').order_by('-purchase_date', '-id')[:5])
    recent_expenses = list(get_all_expenses().select_related('category', 'store').order_by('-date', '-id')[:5])

    # Get top customers
    top_customers_qs = get_top_customers(limit=5)
    top_customers = []
    for customer in top_customers_qs:
        top_customers.append({
            'id': customer.id,
            'name': customer.name,
            'email': customer.email,
            'phone': customer.phone,
            'total_sales': decimal_to_float(customer.total_sales) if hasattr(customer, 'total_sales') else 0,
            'total_orders': customer.total_orders if hasattr(customer, 'total_orders') else 0,
        })

    # Get top categories
    top_categories_qs = get_top_categories_by_sales(limit=3)
    top_categories = []
    for category in top_categories_qs:
        top_categories.append({
            'id': category.id,
            'name': category.name,
            'total_sales': decimal_to_float(category.total_sales) if hasattr(category, 'total_sales') else 0,
            'no_of_products': category.no_of_products,
        })

    # Get order statistics
    # The admin dashboard shows the whole business, not only this user's sales
    order_stats_data = get_order_statistics(days=7)
    order_stats = []
    for stat in order_stats_data:
        order_stats.append({
            'date': stat['date'],
            'count': stat['count'],
            'total': decimal_to_float(stat['total']),
        })

    # Real data for the dashboard charts and the cards' trend badges
    from app.selectors.dashboard_selectors import (
        get_month_to_date_changes, get_sales_purchases_last_12_months,
        get_revenue_expenses_for_year, get_first_time_vs_returning_customers,
    )
    sales_chart_data = get_sales_purchases_last_12_months()
    revenue_chart_data = get_revenue_expenses_for_year()

    # Prepare top categories chart
    top_categories_chart = {
        'labels': [c['name'] for c in top_categories],
        'data': [c['total_sales'] for c in top_categories],
    }

    customer_chart_data = get_first_time_vs_returning_customers(days=30)

    context = {
        "organization_details": get_organization_settings(),
        "stores": serialize_queryset(get_stores(), ['id', 'name', 'branch_id', 'is_active']),

        # Financials
        "total_sales_per_user": decimal_to_float(get_total_sales_per_user(user)),
        "total_sales": decimal_to_float(get_total_sales()),
        "total_purchases": decimal_to_float(get_total_purchases()),
        "total_expenses": decimal_to_float(get_total_expenses()),
        "net_profit": decimal_to_float(get_net_profit()),
        "net_profit_per_user": decimal_to_float((get_total_sales_per_user(user) or 0) - (get_total_expenses() or 0)),
        "total_revenue": decimal_to_float(get_total_revenue()),
        "total_payments_received": decimal_to_float(get_total_payments_received(user)),

        # Counts
        "total_customers": get_number_of_customers(),
        "total_suppliers": get_number_of_suppliers(),
        "total_sale_orders": get_all_sales(user).count(),  # this user's (Sales dashboard)
        "total_sale_orders_all": get_all_sales().count(),  # everyone's (Admin dashboard)

        # Today's sales metrics
        "todays_number_sales": get_todays_number_of_sales(user),
        "todays_collection_rate": decimal_to_float(get_todays_collection_rate(user)),
        "todays_fully_paid_sales": get_todays_fully_paid_sales(user),
        "todays_partially_paid_sales": get_todays_partially_paid_sales(user),

        # Products
        "recent_sales": recent_sales,
        "low_stock_products": low_stock_products,
        "low_stock_count": get_low_stock_products(limit=None).count(),
        "top_selling_products": top_selling_products,

        # Stock Adjustments
        "todays_stock_adjustments_count": get_todays_stock_adjustments().count(),
        "pending_stock_adjustments_count": get_pending_stock_adjustments_count(),
        "recent_stock_adjustments": recent_stock_adjustments,

        # Top Customers
        "top_customers": top_customers,

        # Top Categories
        "top_categories": top_categories,
        "total_categories": get_all_categories().count(),
        "total_products": get_all_products().count(),

        "hide_sidebar": True,
        
        # Chart data (JSON serialized)
        "order_stats_json": json.dumps(order_stats),
        "order_stats": order_stats,   # admin calendar
        "current_month": timezone.localdate(),                      # admin calendar heading
        "selected_end_date": timezone.localdate().isoformat(),      # admin close-day form default
        "sales_chart_data": sales_chart_data,
        "revenue_chart_data": revenue_chart_data,
        "top_categories_chart_json": json.dumps(top_categories_chart),
        "customer_chart_data": customer_chart_data,
        "trends": get_month_to_date_changes(),

        # Recent Transactions
        "recent_sales_transactions": recent_sales_transactions,
        "recent_purchase_orders": recent_purchase_orders,
        "recent_expenses": recent_expenses,
        "recent_quotations": [],  # Add if you have quotations
        "recent_invoices": [],    # Add if you have invoices
    }

    from app.selectors.dashboard_selectors import get_sales_dashboard_figures, get_stores_dashboard_figures
    context.update(get_sales_dashboard_figures(user))
    stores_figures = get_stores_dashboard_figures(user)
    # weekly_sales on the Stores dashboard is all stores; the Sales dashboard's is this user's
    context['store_weekly_sales'] = stores_figures.pop('weekly_sales')
    context.update(stores_figures)

    # Dashboard modules logic remains the same
    dashboard_templates = []
    dashboard_info = []

    try:
        from app.utils.dashboard_assignment import (
            get_dashboard_templates_for_modules,
            get_dashboard_info_for_modules,
        )
        modules = user.profile.effective_modules
        dashboard_info = get_dashboard_info_for_modules(modules)
        dashboard_templates = [item["template"] for item in dashboard_info]
    except (UserProfile.DoesNotExist, AttributeError):
        pass

    if user.is_superuser and not dashboard_templates:
        from app.utils.dashboard_assignment import DASHBOARD_TEMPLATE_MAP
        dashboard_templates = list(DASHBOARD_TEMPLATE_MAP.values())
        dashboard_info = [
            {"name": name, "template": template}
            for name, template in DASHBOARD_TEMPLATE_MAP.items()
        ]

    # Enforce admin dashboard visibility restriction:
    # Only superusers should see the admin dashboard template.
    if not user.is_superuser and dashboard_templates:
        filtered_templates = []
        filtered_info = []
        for info in dashboard_info:
            template_path = info.get("template") or ""
            if "dashboards/admin.html" in template_path:
                continue
            filtered_templates.append(template_path)
            filtered_info.append(info)
        dashboard_templates = filtered_templates
        dashboard_info = filtered_info

    if any("dashboards/admin.html" in (t or "") for t in dashboard_templates):
        from app.selectors.dashboard_selectors import get_admin_dashboard_cards
        context.update(get_admin_dashboard_cards())

    context.update({
        "dashboard_templates": dashboard_templates,
        "dashboard_info": dashboard_info,
    })

    return render(request, "basic/index.html", context)





@login_required
def orders_by_date(request):
    """Sales on one day, for the admin dashboard's Orders Calendar."""
    from app.models.transactions import Sales
    try:
        day = datetime.strptime(request.GET.get('date', ''), '%Y-%m-%d').date()
    except ValueError:
        return JsonResponse({'orders': []})
    sales = (
        Sales.objects.filter(sale_date=day, is_cancelled=False)
        .select_related('customer').order_by('-id')
    )
    if not request.user.is_superuser:  # the admin dashboard is superuser-only
        sales = sales.filter(recorded_by=request.user)
    sales = sales[:10]
    status_colors = {'FULFILLED': 'success', 'PARTIALLY_PAID': 'warning', 'PENDING': 'danger'}
    orders_data = [{
        'id': sale.id,
        'receipt_no': sale.receipt_no,
        'customer': str(sale.customer) if sale.customer else 'Walk-in',
        'total': float(sale.total_amount or 0),
        'status': sale.get_status_display(),
        'status_color': status_colors.get(sale.status, 'secondary'),
    } for sale in sales]
    return JsonResponse({'orders': orders_data})


def login_view(request):
    # Check if user was redirected due to session timeout
    timeout_message = None
    if request.GET.get('timeout'):
        timeout_message = "Your session has expired due to inactivity. Please log in again."
    
    # Check for messages from password reset
    default_password_notification = None
    username_for_reset = None
    
    # Check session for reset success
    if request.session.get('password_reset_success'):
        default_password_notification = request.session.get('password_reset_message')
        username_for_reset = request.session.get('reset_username')
        # Clear session data
        request.session.pop('password_reset_success', None)
        request.session.pop('password_reset_message', None)
        request.session.pop('reset_username', None)
    
    if request.method == "POST":
        # Only handle login POST requests
        form = AuthenticationForm(request, data=request.POST)
        
        if form.is_valid():
            user = form.get_user()
            login(request, user)
            # Clear any timeout warnings from session
            request.session.pop('timeout_warning', None)
            return redirect(index_view)
    
    else:
        # GET request - show empty form
        form = AuthenticationForm()
    
    context = {
        'form': form,
        'timeout_message': timeout_message,
        'default_password_notification': default_password_notification,
        'username': username_for_reset
    }
    
    return render(request, 'registration/login.html', context)



def reset_password_view(request):
    """Handle password reset AJAX requests"""
    if request.method == 'POST':
        username = request.POST.get('username', '').strip()
        
        if not username:
            return JsonResponse({
                'success': False,
                'error': 'Please enter a username'
            })
        
        try:
            user = User.objects.get(username=username)
            # Set default password
            DEFAULT_PASSWORD = 'user_1234'
            user.set_password(DEFAULT_PASSWORD)
            user.save()
            
            # Store success in session for login page
            request.session['password_reset_success'] = True
            request.session['password_reset_message'] = f'Password has been reset for {username}. Default password: {DEFAULT_PASSWORD}'
            request.session['reset_username'] = username
            
            return JsonResponse({
                'success': True,
                'message': f'Password has been reset for {username}',
                'username': username,
                'default_password': DEFAULT_PASSWORD
            })
            
        except User.DoesNotExist:
            return JsonResponse({
                'success': False,
                'error': f'User "{username}" not found. Please check the username.'
            })
    
    return JsonResponse({
        'success': False,
        'error': 'Invalid request method'
    })


@login_required
def sign_up_view(request):
    message = ''
    if request.method == "POST":
        form = UserCreationForm(request.POST)

        if form.is_valid():
            user = form.save(commit=False)
            user.set_password('user1234')
            user.save()
            message = 'Data has been succeefully stored in the database. Default password is user1234.'
            return redirect('login')
    else:
        form = UserCreationForm()

    context = {
        'form':form,
        'message':message
    }
    return render(request, 'registration/sign_up.html', context)

@login_required
def under_maintenance_view(request):
    return render(request, 'under_maintenance.html')

@login_required
@require_http_methods(["POST"])
def extend_session_view(request):
    """
    Extend the user's session when they explicitly request it.
    """
    try:
        # Update session activity
        request.session['last_activity'] = time.time()
        request.session.set_expiry(None)  # Reset to default session age
        
        return JsonResponse({'success': True, 'message': 'Session extended successfully'})
    except Exception as e:
        return JsonResponse({'success': False, 'error': str(e)})

@login_required  
def logout_view(request):
    """
    Custom logout view with session cleanup.
    """
    # Clear session data
    request.session.flush()
    logout(request)
    # Straight to the login page with no ?next=, so signing in again starts at the dashboard
    login_url = reverse('login')
    return redirect(f'{login_url}?timeout=1' if request.GET.get('timeout') else login_url)






