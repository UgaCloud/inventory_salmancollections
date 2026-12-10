"""
Expense report for a period (optionally one store): totals by category,
month, store and payment method, the largest expenses, and the same
figures for the period just before, to compare.
"""
from collections import OrderedDict
from datetime import timedelta
from decimal import Decimal

from django.db.models import Count, Sum
from django.db.models.functions import TruncMonth

D0 = Decimal(0)


def _expenses(start, end, store=None):
    from app.models.expense import Expense
    qs = Expense.objects.filter(date__gte=start, date__lte=end)
    if store is not None:
        qs = qs.filter(store=store)
    return qs


def _months(start, end):
    months, day = [], start.replace(day=1)
    while day <= end:
        months.append(day)
        day = (day + timedelta(days=32)).replace(day=1)
    return months


def _pct(part, whole):
    return (Decimal(part) / Decimal(whole) * 100) if whole else None


def expense_report(start, end, store=None):
    qs = _expenses(start, end, store)
    total = Decimal(qs.aggregate(t=Sum('amount'))['t'] or 0)
    days = (end - start).days + 1
    prev_end = start - timedelta(days=1)
    prev_start = prev_end - timedelta(days=days - 1)
    prev_qs = _expenses(prev_start, prev_end, store)
    prev_total = Decimal(prev_qs.aggregate(t=Sum('amount'))['t'] or 0)
    prev_by_cat = {r['category_id']: Decimal(r['t'] or 0)
                   for r in prev_qs.values('category_id').annotate(t=Sum('amount'))}

    months = _months(start, end)
    monthly = {(r['category_id'], r['m'].date() if hasattr(r['m'], 'date') else r['m']): Decimal(r['t'] or 0)
               for r in qs.annotate(m=TruncMonth('date')).values('category_id', 'm').annotate(t=Sum('amount'))}

    categories = []
    for r in (qs.values('category_id', 'category__name').annotate(t=Sum('amount'), n=Count('id')).order_by('-t')):
        amount = Decimal(r['t'] or 0)
        before = prev_by_cat.get(r['category_id'], D0)
        categories.append(dict(
            id=r['category_id'], name=r['category__name'] or 'No category', total=amount, count=r['n'],
            share=_pct(amount, total), previous=before, change=amount - before,
            months=[monthly.get((r['category_id'], m), D0) for m in months]))
    # Categories that had spending before but none now
    for cat_id, before in prev_by_cat.items():
        if before and not any(c['id'] == cat_id for c in categories):
            from app.models.expense import ExpenseCategory
            name = ExpenseCategory.objects.filter(pk=cat_id).values_list('name', flat=True).first() or 'No category'
            categories.append(dict(id=cat_id, name=name, total=D0, count=0, share=_pct(0, total), previous=before,
                                   change=-before, months=[D0 for _ in months]))

    month_totals = [sum((c['months'][i] for c in categories), D0) for i in range(len(months))]

    def grouped(field, label):
        return [dict(name=r[field] or label, total=Decimal(r['t'] or 0), count=r['n'],
                     share=_pct(r['t'] or 0, total))
                for r in qs.values(field).annotate(t=Sum('amount'), n=Count('id')).order_by('-t')]

    return {
        'start': start, 'end': end, 'store': store, 'days': days,
        'total': total, 'count': qs.count(), 'per_day': total / days if days else D0,
        'previous_start': prev_start, 'previous_end': prev_end, 'previous_total': prev_total,
        'change': total - prev_total, 'change_pct': _pct(total - prev_total, prev_total),
        'categories': categories, 'months': months, 'month_totals': month_totals,
        'by_store': grouped('store__name', 'No store'),
        'methods': grouped('payment_method__name', 'Not recorded'),
        'largest': list(qs.select_related('category', 'store', 'payment_method').order_by('-amount', '-date')[:10]),
    }
