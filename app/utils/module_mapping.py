"""
Module mapping for navigation and permission enforcement.
Maps URL names to module IDs for access control.
"""
from app.models.human_resource import get_module_name_by_id

# Map URL names to module IDs
# This determines which module each view belongs to. Each URL belongs to
# exactly ONE module: a dict literal silently keeps only the last value for
# a repeated key, so pages are listed once, under the module that applies.
# ModuleAccessMiddleware enforces this map on every request and the sidebar
# uses it to hide links, so the two always agree. URLs not listed here are
# open to any logged-in user (read-only lookups, the dashboard, profile).
MENU_MODULE_MAP = {
    # Main Menu / Dashboard - Module 1 (index_page is under 10 below)
    
    # Inventory - Module 2
    'manage_branch_page': 2,
    'all_stores_inventory': 2,
    'add_category_page': 2,
    'compatibility_list': 2,
    'compatibility_type_add': 2,
    'compatibility_type_edit': 2,
    'compatibility_type_delete': 2,
    'compatibility_values_add': 2,
    'compatibility_value_edit': 2,
    'compatibility_value_delete': 2,
    'edit_category_page': 2,
    'unit_of_measure_page': 2,
    'products_page': 2,
    'products_export': 2,      # and admins only (in the view)
    'add_products_page': 2,
    'edit_product_page': 2,
    'product_details_page': 2,
    'store_page': 2,
    'edit_store_page': 2,
    'add_inventory_page': 2,
    'add_product_unit_price_page': 2,
    'edit_product_unit_price_page': 2,
    'bulk_add_categories': 2,
    'bulk_add_products': 2,
    'bulk_add_product_unit_prices': 2,
    'price_list': 2,
    'price_list_save': 2,
    'price_list_export': 2,
    'delete_category': 2,
    'delete_product': 2,
    'edit_branch_page': 2,
    'delete_branch_page': 2,
    'edit_unit_of_measure_page': 2,
    
    # Stock - Module 3
    'purchase_order_list': 3,
    'purchase_order_detail': 3,
    'create_purchase_order': 3,
    'edit_purchase_order': 3,
    'delete_purchase_order': 3,
    'transfer_request_list': 3,
    'create_transfer_request': 3,
    'transfer_request_detail': 3,
    'edit_transfer_request': 3,
    'approve_transfer_request': 3,
    'reject_transfer_request': 3,
    'transfer_request_for_approval': 3,
    'stock_transfer_list': 3,
    'stock_transfer_create': 3,
    'create_transfer_from_request': 3,
    'direct_stock_transfer_create': 3,
    'stock_transfer_detail': 3,
    'stock_transfer_update': 3,
    'stock_adjustment_list': 3,
    'stock_levels': 3,
    'restock_reorder': 3,
    'stock_levels_export': 3,
    'create_stock_adjustment': 3,
    'edit_stock_adjustment': 3,
    'apply_stock_adjustment': 3,
    'delete_stock_adjustment': 3,
    'adjust_stock': 3,
    'mark_purchase_order_received': 3,
    'create_purchase_order_item': 3,
    'edit_purchase_order_item': 3,
    'delete_purchase_order_item': 3,
    'update_transfer_request': 3,
    'update_transfer_status': 3,
    'start_stock_transfer': 3,
    'complete_stock_transfer': 3,
    'create_bulk_transfers': 3,
    'api_transfer_request_create': 3,
    'api_transfer_request_approve': 3,
    'api_stock_transfer_create': 3,
    'api_stock_transfer_start': 3,
    'api_stock_transfer_complete': 3,
    
    # Sales - Module 4
    'record_sale': 4,
    'sales_list': 4,
    'sales_detail': 4,
    'sales_update_view': 4,
    'sales_delete_view': 4,
    'cancel_sale': 4,
    # 'sale_receipt' is checked in its view: Sales, Cashier or Dispatch
    # Cashier approval and handing the items over
    'sales_cashier': 17,
    'sales_take_payment': 17,
    'sales_dispatch': 18,
    'sales_mark_dispatched': 18,
    'customer_screens': 18,    # managers switch the links on and off (in the view)
    'sales_board': 4,          # own sales, or the store's for cashiers, dispatchers, managers
    # 'customer_screen' is public: the TV is not signed in, the address is the key
    'sales_return_list': 4,
    'sales_return_create': 4,
    'sales_return_delete': 4,
    'blend_recipe_list': 4,
    'blend_recipe_add': 4,
    'blend_recipe_edit': 4,
    'blend_recipe_delete': 4,
    'display_pours': 4,
    'display_pour_undo': 4,
    
    # Staff/HR - Module 5
    'employee_page': 5,
    'employee_profile_page': 5,
    'edit_employee_page': 5,
    'department_page': 5,
    'edit_department_page': 5,
    'designation_page': 5,
    'edit_designation_page': 5,
    
    # Finance - Module 6: no pages of its own; it grants all of 14 (expenses)
    # and 16 (bank, cash flow) through MODULE_UMBRELLAS below
    
    # User Management - Module 7
    'users_list_page': 7,
    'user_create_page': 7,
    'user_detail_page': 7,
    'user_edit_page': 7,
    'user_delete_page': 7,
    'user_assign_role_page': 7,
    'user_unassign_role_page': 7,
    
    # Reports - Module 8
    'branch_sales_report': 8,
    'branch_comparison_report': 8,
    'sales_item_unit_report': 8,
    'export_branch_sales_csv': 8,
    'export_branch_sales_pdf': 8,
    'export_sales_item_unit_csv': 8,
    'export_sales_item_unit_pdf': 8,
    'reports_dashboard': 8,
    'reports_details': 8,
    'sales_details': 8,
    'blend_usage_report': 8,
    'blend_sales_report': 8,
    'purchase_details': 8,
    'inventory_details': 8,
    'transfer_details': 8,
    'stock_adjustment_details': 8,
    'financial_details': 16,  # Finance menu: Profit & Loss
    'export_profit_report': 16,  # Finance menu: Profit & Loss
    'productmaster_details': 8,
    'stocklocation_details': 8,
    'reorder_details': 8,
    'productpricing_details': 8,
    'export_sales_csv': 8,
    'export_sales_pdf': 8,
    'export_sales_excel': 8,
    'export_purchase_csv': 8,
    'export_purchase_pdf': 8,
    'export_purchase_excel': 8,
    'export_inventory_pdf': 8,
    'export_transfer_pdf': 8,
    'export_stockadj_pdf': 8,
    'export_productmaster_pdf': 8,
    'export_stocklocation_pdf': 8,
    'export_reorder_pdf': 8,
    'productmaster_export': 8,
    'branch_sales_report_api': 8,
    
    # Settings - Module 9
    'settings_page': 9,
    'update_settings_page': 9,
    
    # Dashboard - Module 10 (same as Main Menu, but separate for clarity)
    'index_page': 10,
    
    # Batch Management - Module 11
    # (Add specific batch management URLs when available)
    
    # Supplier Management - Module 12
    'supplier_page': 12,
    'edit_supplier_view': 12,
    'edit_supplier_page': 12,
    
    # Customer Management - Module 13
    'customer_list': 13,
    'customer_create': 13,
    'customer_detail': 13,
    'customer_update': 13,
    'customer_delete': 13,
    'customer_add_payment': 13,
    'customer_ledger_list': 13,
    'customer_payment_list': 13,
    'receivables': 13,
    'customer_statement': 13,
    'customer_ledger_detail': 13,
    'create_customer_ajax': 13,
    
    # Expense Management - Module 14
    'expense_list': 14,
    'expense_report': 14,
    'add_expense_page': 14,
    'expense_detail_page': 14,
    'edit_expense_page': 14,
    'delete_expense_page': 14,
    'expensecategory_list': 14,
    'add_expense_category_page': 14,
    'edit_expense_category_page': 14,
    'delete_expensecategory_page': 14,
    
    # Role Management - Module 15
    'roles_list_page': 15,
    'role_create_page': 15,
    'role_detail_page': 15,
    'role_edit_page': 15,
    'role_delete_page': 15,
    'role_assign_to_user_page': 15,
    'role_unassign_from_user_page': 15,
    'role_bulk_assign_page': 15,
    'employee_manage_roles_page': 15,
    
    # Accounting - Module 16
    'bankaccount_list': 16,
    'add_bankaccount_page': 16,
    'edit_bankaccount_page': 16,
    'delete_bankaccount_view': 16,
    'banktransaction_list': 16,
    'bank_transfer': 16,
    'bank_statement': 16,
    'bank_reconcile': 16,
    'bank_reconcile_undo': 16,
    'add_banktransaction_page': 16,
    'edit_banktransaction_page': 16,
    'delete_banktransaction_view': 16,
    'delete_bankaccount_page': 16,
    'delete_banktransaction_page': 16,
    'cashflow_list': 16,
    'supplier_payment_list': 16,
    'delete_supplier_payment': 16,
    'payables': 16,
    'chart_of_accounts': 16,
    'account_ledger': 16,
    'delete_account': 16,
    'journal': 16,
    'journal_entry_new': 16,
    'journal_entry_edit': 16,
    'journal_entry_delete': 16,
    'trial_balance': 16,
    'balance_sheet': 16,
    'cash_flow_statement': 16,
    'vat_return': 16,
    'income_statement': 16,
    'books_lock': 16,
    'audit_log': 16,
    'supplier_statement': 16,
    'close_day': 16,
    'daily_cash_list': 16,
}

# A module that also grants other modules' pages. Finance (6) has no pages
# of its own: it covers everything in the Finance menu, i.e. Expense
# Management (14) and Accounting (16). Those can still be granted alone.
MODULE_UMBRELLAS = {
    6: {14, 16},
}

def get_module_id_for_url(url_name):
    """Get module ID for a given URL name"""
    return MENU_MODULE_MAP.get(url_name)

def get_module_name(module_id):
    """Get module name by ID"""
    return get_module_name_by_id(module_id)

# User Management (7) and Role Management (15): admins and managers only,
# whatever modules a role has ticked
ADMIN_AND_MANAGER_MODULES = {7, 15}


def user_has_module_access(user, module_id):
    """Check if user has access to a specific module (RBAC 2.0: uses effective_modules)"""
    if not user.is_authenticated:
        return False
    
    # Superusers have access to everything
    if user.is_superuser:
        return True

    if module_id in ADMIN_AND_MANAGER_MODULES:
        from app.services.restock import is_manager
        return is_manager(user)
    
    try:
        profile = user.profile
        if profile:
            # RBAC 2.0: Use effective_modules (union of all role modules)
            effective = set(profile.effective_modules)
            return module_id in effective or any(
                module_id in MODULE_UMBRELLAS.get(m, ()) for m in effective)
    except AttributeError:
        pass
    
    return False

def user_has_url_access(user, url_name):
    """Check if user has access to a specific URL"""
    module_id = get_module_id_for_url(url_name)
    if module_id is None:
        # If URL is not in map, allow access (backward compatibility)
        return True
    return user_has_module_access(user, module_id)

