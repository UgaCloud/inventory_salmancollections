from django.utils import timezone
from django.shortcuts import render, get_object_or_404, redirect
from django.contrib.auth.decorators import login_required
from django.urls import reverse
from app.models.expense import Expense, ExpenseCategory
from app.forms.expense_forms import ExpenseForm, ExpenseCategoryForm
from django.contrib import messages
from django.views.decorators.http import require_POST
from django.db.models import Count, Sum
from app.selectors.expense_selectors import *

@login_required
def expense_list_view(request):
    from app.models.finance import PaymentMethod
    from app.models.products import StoreLocation
    store = request.GET.get('store') or None
    start_date = request.GET.get('start_date') or None
    end_date = request.GET.get('end_date') or None
    method = request.GET.get('payment_method') or None

    expenses = Expense.objects.select_related('store', 'category', 'payment_method')
    if store:
        expenses = expenses.filter(store_id=store)
    if start_date:
        expenses = expenses.filter(date__gte=start_date)
    if end_date:
        expenses = expenses.filter(date__lte=end_date)
    if method:
        expenses = expenses.filter(payment_method_id=method)
    expenses = expenses.order_by('-date', '-id')

    context = {
        'expenses': expenses,
        'total_expenses': expenses.aggregate(t=Sum('amount'))['t'] or 0,
        'expenses_by_category': (expenses.values('category__name').annotate(total=Sum('amount'))
                                 .order_by('-total')),
        'form': ExpenseForm(),
        'stores': StoreLocation.objects.order_by('name'),
        'payment_methods': PaymentMethod.objects.order_by('name'),
        'selected_store': store or '',
        'selected_start_date': start_date or '',
        'selected_end_date': end_date or '',
        'selected_payment_method': method or '',
        'filtered': any([store, start_date, end_date, method]),
    }
    return render(request, 'expenses/expense_list.html', context)

@login_required
def expense_detail_view(request, pk):
    expense = get_object_or_404(Expense, pk=pk)
    
    linked_purchase_expenses = get_expenses_linked_to_purchase(expense.related_purchase) if expense.related_purchase else None
    
    linked_sale_expenses = get_expenses_linked_to_sale(expense.related_sale) if expense.related_sale else None
    
    linked_cashflow_expenses = get_expenses_linked_to_cashflow(expense.related_cashflow) if expense.related_cashflow else None
    
    form = ExpenseForm(instance=expense) 

    context = {
        'expense': expense,
        'linked_purchase_expenses': linked_purchase_expenses,
        'linked_sale_expenses': linked_sale_expenses,
        'linked_cashflow_expenses': linked_cashflow_expenses,
        'form': form
    }

    return render(request, 'expenses/expense_detail.html', context)

@login_required
def add_expense_view(request):
    if request.method == 'POST':
        form = ExpenseForm(request.POST, request.FILES)
        if form.is_valid():
            expense = form.save(commit=False)
            expense.user = request.user.username
            expense.save()
            messages.success(request, 'Expense created successfully.')
            return redirect(expense_list_view)
        # Show the errors instead of dropping them with a redirect
        messages.error(request, 'The expense was not saved. Please correct the errors below.')
    else:
        form = ExpenseForm()
    return render(request, 'expenses/expense_form.html', {'form': form})

@login_required
def expense_update_view(request, pk):
    expense = get_object_or_404(Expense, pk=pk)
    if request.method == 'POST':
        form = ExpenseForm(request.POST, request.FILES, instance=expense)
        if form.is_valid():
            form.save()
            messages.success(request, 'Expense updated successfully.')
            return redirect(expense_list_view)
        messages.error(request, 'The expense was not saved. Please correct the errors below.')
    else:
        form = ExpenseForm(instance=expense)
    return render(request, 'expenses/expense_form.html', {'form': form, 'expense': expense})

@login_required
@require_POST
def delete_expense_view(request, pk):
    expense = get_object_or_404(Expense, pk=pk)

    expense.delete()
    messages.success(request, 'Expense deleted successfully.')

    return redirect(expense_list_view)


@login_required
def expensecategory_list_view(request):
    context = {
        'categories': ExpenseCategory.objects.annotate(
            expense_count=Count('expenses'), total=Sum('expenses__amount')).order_by('name'),
        'form': ExpenseCategoryForm(),
    }
    return render(request, 'expenses/expense_category_list.html', context)


def _category_errors(form):
    return ' '.join(' '.join(errors) for errors in form.errors.values())


@login_required
@require_POST
def add_expensecategory_view(request):
    form = ExpenseCategoryForm(request.POST)
    if form.is_valid():
        form.save()
        messages.success(request, 'Expense category created successfully.')
    else:
        messages.error(request, f'Category not saved: {_category_errors(form)}')
    return redirect(expensecategory_list_view)


@login_required
@require_POST
def update_expensecategory_view(request, pk):
    category = get_object_or_404(ExpenseCategory, pk=pk)
    form = ExpenseCategoryForm(request.POST, instance=category)
    if form.is_valid():
        form.save()
        messages.success(request, 'Expense category updated successfully.')
    else:
        messages.error(request, f'Category not saved: {_category_errors(form)}')
    return redirect(expensecategory_list_view)


@login_required
@require_POST
def expensecategory_delete(request, pk):
    category = get_object_or_404(ExpenseCategory, pk=pk)
    used = category.expenses.count()
    category.delete()
    messages.success(request, 'Expense category deleted.' + (
        f' {used} expense{"s" if used != 1 else ""} now {"have" if used != 1 else "has"} no category.' if used else ''))
    return redirect(expensecategory_list_view)


@login_required
def expense_report_view(request):
    from datetime import date
    from app.models.products import StoreLocation
    from app.services.expense_report import expense_report

    def day(name, default):
        try:
            return date.fromisoformat(request.GET.get(name) or '') if request.GET.get(name) else default
        except ValueError:
            return default

    today = timezone.localdate()
    start = day('start', today.replace(month=1, day=1))
    end = day('end', today)
    if end < start:
        start, end = end, start
    store_id = request.GET.get('store') or ''
    store = StoreLocation.objects.filter(pk=store_id).first() if store_id.isdigit() else None
    data = expense_report(start, end, store)

    if request.GET.get('export') in ('csv', 'excel', 'pdf'):
        from app.views.accounting_views import _export
        r0 = lambda v: round(v or 0)
        pct = lambda v: f'{v:.1f}%' if v is not None else ''
        sections = [
            dict(title='By category', columns=['Category', 'Amount', 'Share', 'Previous period', 'Change'],
                 rows=[[c['name'], r0(c['total']), pct(c['share']), r0(c['previous']), r0(c['change'])]
                       for c in data['categories']],
                 total=['Total', r0(data['total']), '100%' if data['total'] else '', r0(data['previous_total']),
                        r0(data['change'])]),
            dict(title='By month', columns=['Category'] + [f'{m:%b %Y}' for m in data['months']],
                 rows=[[c['name']] + [r0(v) for v in c['months']] for c in data['categories']],
                 total=['Total'] + [r0(v) for v in data['month_totals']]),
            dict(title='By store', columns=['Store', 'Amount', 'Expenses', 'Share'],
                 rows=[[s['name'], r0(s['total']), s['count'], pct(s['share'])] for s in data['by_store']]),
            dict(title='By payment method', columns=['Paid by', 'Amount', 'Expenses', 'Share'],
                 rows=[[m['name'], r0(m['total']), m['count'], pct(m['share'])] for m in data['methods']]),
            dict(title='Largest expenses', columns=['Description', 'Date', 'Category', 'Store', 'Amount'],
                 rows=[[e.description or e.reference or '-', f'{e.date:%d %b %Y}', str(e.category or '-'),
                        e.store.name, r0(e.amount)] for e in data['largest']]),
        ]
        scope = f"{start:%d %b %Y} to {end:%d %b %Y}" + (f', {store.name}' if store else ', all stores')
        return _export(request, dict(title='Expense Report', subtitle=scope, sheet='Expenses',
                                     filename=f'expense-report-{start}-{end}',
                                     notes=[f"Previous period: {data['previous_start']:%d %b %Y} to "
                                            f"{data['previous_end']:%d %b %Y}."],
                                     sections=sections))
    params = request.GET.copy()
    params.pop('export', None)
    return render(request, 'expenses/expense_report.html', dict(
        data, stores=StoreLocation.objects.order_by('name'), selected_store=store_id, query=params.urlencode()))
