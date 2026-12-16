from app.models.organization import OrganizationSetting, Branch, Currency
from .models.transactions import TransferRequest
from app.forms.transaction_forms import *
from app.models.products import *
from app.models.human_resource import UserProfile
from app.utils.module_mapping import (
    user_has_module_access,
    get_module_id_for_url,
    user_has_url_access,
)


def organization_setting(request):
    settings = OrganizationSetting.load()
    
    user_roles = []
    user = request.user
    if user.is_authenticated:
        try:
            user_roles = list(user.profile.roles.values_list('name', flat=True))
        except UserProfile.DoesNotExist:
            user_roles = []
    
    return {
        'organization': settings,
        'is_admin': is_admin(user),
        'is_manager': is_manager(user),
        'is_accountant': is_accountant(user),
        'is_sales': is_sales(user),
        'is_stores': is_stores(user),
        'is_superuser': is_superuser(user), 
        'branches': Branch.objects.all(),
        'currencies': Currency.objects.all(),
        'user_roles': user_roles,
        # The header gear opens Settings, for those whose role includes it
        'can_open_settings': user.is_authenticated and user_has_url_access(user, 'settings_page'),
    }

def is_superuser(user):
    return user.is_authenticated and user.is_superuser

def is_admin(user):
    return user.is_authenticated and (user.is_superuser or user.groups.filter(name='Admin').exists())

def is_manager(user):
    return user.is_authenticated and user.groups.filter(name='Manager').exists()

def is_accountant(user):
    return user.is_authenticated and user.groups.filter(name='Accountant').exists()

def is_sales(user):
    return user.is_authenticated and user.groups.filter(name='Sales').exists()

def is_stores(user):
    return user.is_authenticated and user.groups.filter(name='Stores').exists()

# New context processor: builds a menu structure and filters it per user module access
def app_menu(request):
    user = request.user

    raw_menu = [
        {
            'label': 'Main Menu',
            'icon': 'ti ti-layout-grid fs-16 me-2',
            'children': [
                {
                    'label': 'Dashboard',
                    'children': [
                        {'label': 'Dashboard', 'url_name': 'index_page'},
                        # {'label': 'Admin Dashboard 2', 'url_name': 'index_page'},
                        # {'label': 'Sales Dashboard', 'url_name': 'under_maintenance_page'},
                    ],
                }
            ],
        },
        {
            'label': 'Inventory',
            'icon': 'ti ti-brand-unity fs-16 me-2',
            'children': [
                {'label': 'Branches', 'url_name': 'manage_branch_page'},
                {'label': 'Stores', 'url_name': 'all_stores_inventory'},
                {'label': 'Category', 'url_name': 'add_category_page'},
                {'label': 'Units', 'url_name': 'unit_of_measure_page'},
                {'label': 'Products', 'url_name': 'products_page'},
                {'label': 'Price List', 'url_name': 'price_list'},
                {'label': 'Compatibility', 'url_name': 'compatibility_list'},
            ],
        },
        {
            'label': 'Stock',
            'icon': 'ti ti-layout-grid fs-16 me-2',
            'children': [
                {'label': 'Manage Stock', 'url_name': 'purchase_order_list'},
                {'label': 'Stock Levels', 'url_name': 'stock_levels'},
                {'label': 'Request Stock', 'url_name': 'transfer_request_list'},
                {'label': 'Manage Requisitions', 'url_name': 'transfer_request_for_approval'},
                {'label': 'Stock Transfer', 'url_name': 'stock_transfer_list'},
                {'label': 'Stock Adjustment', 'url_name': 'stock_adjustment_list'},
                {'label': 'Supplier', 'url_name': 'supplier_page'},
            ],
        },
        {
            'label': 'Sales',
            'icon': 'ti ti-layout-grid fs-16 me-2',
            'children': [
                {'label': 'Record Sale', 'url_name': 'record_sale'},
                {'label': 'Sales List', 'url_name': 'sales_list'},
                {'label': 'Sales Board', 'url_name': 'sales_board', 'feature': 'sales_approval'},
                {'label': 'Cashier', 'url_name': 'sales_cashier', 'feature': 'sales_approval'},
                # Dispatch permission (stores staff may have it without Sales)
                {'label': 'To Dispatch', 'url_name': 'sales_dispatch', 'feature': 'sales_approval',
                 'badge': 'ready_to_dispatch'},
                {'label': 'Sales Return', 'url_name': 'sales_return_list'},
                {'label': 'House Blends', 'url_name': 'blend_recipe_list', 'feature': 'enable_blends'},
                {'label': 'Pour into Display', 'url_name': 'display_pours', 'feature': 'enable_blends'},
                {'label': 'Quotation', 'url_name': 'under_maintenance_page'},
                {
                    'label': 'Customer',
                    'children': [
                        {'label': 'Manage Customers', 'url_name': 'customer_list'},
                        {'label': 'Payments', 'url_name': 'customer_payment_list'},
                        {'label': 'Receivables', 'url_name': 'receivables'},
                        {'label': 'Customer Ledgers', 'url_name': 'customer_ledger_list'},
                    ],
                },
            ],
        },
        {
            'label': 'Finance',
            'icon': 'ti ti-users-group fs-16 me-2',
            'children': [
                {
                    'label': 'Expenses',
                    'children': [
                        {'label': 'Expenses', 'url_name': 'expense_list'},
                        {'label': 'Expense Report', 'url_name': 'expense_report'},
                        {'label': 'Expense Category', 'url_name': 'expensecategory_list'},
                    ],
                },
                {'label': 'Bank Accounts', 'url_name': 'bankaccount_list'},
                {'label': 'Bank Transactions', 'url_name': 'banktransaction_list'},
                {'label': 'Supplier Payments', 'url_name': 'supplier_payment_list'},
                {'label': 'Payables', 'url_name': 'payables'},
                {'label': 'Profit & Loss', 'url_name': 'income_statement'},
                {'label': 'Balance Sheet', 'url_name': 'balance_sheet'},
                {'label': 'Cash Flow Statement', 'url_name': 'cash_flow_statement'},
                {'label': 'VAT Return', 'url_name': 'vat_return', 'feature': 'vat_registered'},
                {'label': 'Profit Analysis', 'url_name': 'financial_details'},
                {
                    'label': 'Accounting',
                    'children': [
                        {'label': 'Chart of Accounts', 'url_name': 'chart_of_accounts'},
                        {'label': 'Journal', 'url_name': 'journal'},
                        {'label': 'Trial Balance', 'url_name': 'trial_balance'},
                        {'label': 'Closing Date', 'url_name': 'books_lock'},
                        {'label': 'Audit Trail', 'url_name': 'audit_log'},
                    ],
                },
                {'label': 'Cash Flow', 'url_name': 'cashflow_list'},
                {'label': 'Daily Cash', 'url_name': 'daily_cash_list', 'admin_only': True},
            ],
        },
        {
            'label': 'Staff',
            'icon': 'ti ti-page-break fs-16 me-2',
            'children': [
                {'label': 'Employees', 'url_name': 'employee_page'},
                {'label': 'Departments', 'url_name': 'department_page'},
                {'label': 'Designations', 'url_name': 'designation_page'},
            ],
        },
        {
            'label': 'User Management',
            'icon': 'ti ti-circle-plus fs-16 me-2',
            'children': [
                {'label': 'Users', 'url_name': 'users_list_page'},
                {'label': 'Roles & Permissions', 'url_name': 'roles_list_page'},
            ],
        },
       {
            'label': 'Reports',
            'icon': 'ti ti-chart-bar fs-16 me-2',
            'children': [
                
                # {'label': 'Report Dashboard', 'url_name': 'reports_dashboard'}, 
                # {'label': 'Report details', 'url_name': 'reports_details'},
                {'label': 'Sales Report', 'url_name': 'sales_details'},
                {'label': 'Blend Usage', 'url_name': 'blend_usage_report', 'feature': 'enable_blends'},
                {'label': 'Blend Sales', 'url_name': 'blend_sales_report', 'feature': 'enable_blends'},
                {'label': 'Purchase Report', 'url_name': 'purchase_details'},
                {'label': 'Inventory Report', 'url_name': 'inventory_details'},
                {'label': 'Transfer Report', 'url_name': 'transfer_details'},
                {'label': 'Stock Adjustment Report', 'url_name': 'stock_adjustment_details'},
                # {'label': 'Financial Report', 'url_name': 'financial_details'},
                {'label': 'Product Master Report', 'url_name': 'productmaster_details'},
                {'label': 'Stock Location Report', 'url_name': 'stocklocation_details'},
                # {'label': 'reorder Level Report', 'url_name': 'reorder_details'},
                # {'label': 'Product Pricing Report', 'url_name': 'productpricing_details'},
                
                
                
                
                # {'label': 'Branch Sales Report', 'url_name': 'branch_sales_report'},
                # {'label': 'Sales Item Report', 'url_name': 'sales_item_unit_report'},
                
            ],
        },
        {
            'label': 'Settings',
            'icon': 'ti ti-settings fs-16 me-2',
            'children': [
                {'label': 'Company Profile', 'url_name': 'settings_page'},
            ],
        },
    ]

    organization = OrganizationSetting.load()

    def item_allowed(item):
        """Check if menu item is allowed based on module access"""
        # Feature switched off for this business (OrganizationSetting flags)
        if item.get('feature') and not getattr(organization, item['feature'], False):
            return False

        # Superuser sees everything
        if getattr(user, 'is_superuser', False):
            return True

        if item.get('auth_required', True) and not user.is_authenticated:
            return False

        # Same rule as the page itself (closing the day is for admins only)
        if item.get('admin_only'):
            from app.services.daily_cash import is_admin_user
            return is_admin_user(user)

        url_name = item.get('url_name')
        if url_name:
            if url_name == 'under_maintenance_page':
                return False
            module_id = get_module_id_for_url(url_name)
            if module_id is None:
                return False
            return user_has_module_access(user, module_id)

        # Items without URL are only shown if they keep permitted children
        return False

    def filter_menu(items):
        """Recursively filter menu items based on module access"""
        out = []
        for it in items:
            # Shallow copy
            new_it = it.copy()
            children = it.get('children')
            if children:
                filtered_children = filter_menu(children)
                if filtered_children:
                    new_it['children'] = filtered_children
                else:
                    new_it.pop('children', None)
            
            # Decide if this item itself is allowed
            include_self = item_allowed(it)
            if include_self or new_it.get('children'):
                out.append(new_it)
        return out

    filtered = filter_menu(raw_menu)

    # Counts shown next to menu items
    def add_badges(items):
        for item in items:
            if item.get('badge') == 'ready_to_dispatch':
                from app.services import sale_flow
                from app.services.notifications import user_stores
                item['badge'] = sale_flow.ready(user_stores(user)).count() if user.is_authenticated else 0
            add_badges(item.get('children') or [])
    add_badges(filtered)

    return {
        'app_menu': filtered,
    }

def transfer_notifications(request):
    """Add transfer-related notifications to template context"""
    
    if request.user.is_authenticated:
        pending_approvals = TransferRequest.objects.filter(
            status='pending'
        ).count()
        
        pending_transfers = TransferRequest.objects.filter(
            status='approved',
            stock_transfers__isnull=True
        ).count()
        
        return {
            'pending_approvals': pending_approvals,
            'pending_transfers': pending_transfers,
        }
    
    return {}


def stock_transfer_forms(request):
    """Provide stock transfer forms to templates"""
    if request.user.is_authenticated:
        return {
            'stock_form': StockTransferForm(),
            'item_formset': StockTransferItemFormSet(),
            'products': Product.objects.filter(is_active=True),
            'units': UnitOfMeasure.objects.all(),
        }
    return {}












def restock_banner(request):
    """
    The low stock reminder banner at the top of the page: at most once a day
    per sign-in, only if the person has store restocking to do (not snoozed,
    not already on order). Worked out lazily, when base.html shows it, so
    pages and fragments that don't show it don't use up the day's reminder.
    """
    if not getattr(request, 'user', None) or not request.user.is_authenticated or request.method != 'GET' \
            or request.headers.get('x-requested-with') == 'XMLHttpRequest':
        return {}
    result = {}

    def banner():
        if 'value' in result:
            return result['value']
        import time
        from django.utils import timezone
        from app.services import notifications
        result['value'] = None
        session = request.session
        today = timezone.localdate().isoformat()
        # Shown today already, or checked in the last half hour with nothing to say
        if session.get('restock_banner_day') == today or time.time() - session.get('restock_banner_checked', 0) < 1800:
            return None
        session['restock_banner_checked'] = time.time()
        if not notifications.settings().alert_low_stock:
            return None
        alerts = notifications.stock_alerts(request.user, notifications.user_stores(request.user))
        if alerts:
            session['restock_banner_day'] = today
            result['value'] = {'alerts': alerts, 'out': sum(1 for a in alerts if a.level == 'danger')}
        return result['value']

    return {'restock_banner': banner}


def pending_receipt(request):
    """
    A receipt to print by itself on this page (after a sale is saved or
    paid; app/services/receipts.py). Worked out when base.html asks, so a
    page that doesn't show it doesn't use it up.
    """
    if not getattr(request, 'user', None) or not request.user.is_authenticated:
        return {}
    result = {}

    def link():
        if 'value' not in result:
            from app.services.receipts import pending_print
            result['value'] = pending_print(request)
        return result['value']

    return {'pending_receipt': link}
