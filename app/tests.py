"""Regression tests for stock-integrity fixes (see git history, Nov 2026)."""
import json
from django.test import TestCase
from django.contrib.auth.models import User
from django.urls import reverse

from app.models.products import Product, UnitOfMeasure, ProductUnitPrice, StoreLocation, Inventory
from app.models.transactions import (
    InventoryBatch, PurchaseOrder, PurchaseOrderItem, Sales, SalesItem, StockTransfer,
    StockTransferItem, TransferRequest, StockAdjustment, StockMovement,
)
from app.models.suppliers import Supplier
from decimal import Decimal


class StockIntegrityRegressionTests(TestCase):
    """Transfer item deletion, sale deletion and atomic transfer completion."""

    def setUp(self):
        self.user = User.objects.create_superuser('t', 't@example.com', 'pw')
        self.client.force_login(self.user)
        self.piece = UnitOfMeasure.objects.create(name='Piece', abbreviation='pc')
        self.carton = UnitOfMeasure.objects.create(name='Carton', abbreviation='ctn')
        self.p = Product.objects.create(name='Sugar')
        ProductUnitPrice.objects.create(product=self.p, unit=self.piece, conversion_factor=1, price=100)
        ProductUnitPrice.objects.create(product=self.p, unit=self.carton, conversion_factor=10, price=1000)
        self.a = StoreLocation.objects.create(name='Alpha')
        self.b = StoreLocation.objects.create(name='Beta')
        Inventory.objects.create(product=self.p, store=self.a, quantity_in_stock=100)
        InventoryBatch.objects.create(product=self.p, store=self.a, quantity=100,
                                      remaining_quantity=100, unit_cost=50)

    def stock(self, store):
        return Inventory.objects.get(product=self.p, store=store).quantity_in_stock

    # Fix 1 -------------------------------------------------------------
    def test_deleting_pending_transfer_item_does_not_create_stock(self):
        st = StockTransfer.objects.create(from_store=self.a, to_store=self.b, status='pending')
        item = StockTransferItem.objects.create(stock_transfer=st, product=self.p, quantity=2, units=self.carton)
        self.assertEqual(self.stock(self.a), 100)
        item.delete()
        self.assertEqual(self.stock(self.a), 100)
        st.delete()
        self.assertEqual(self.stock(self.a), 100)

    # Fix 2 -------------------------------------------------------------
    def make_sale(self):
        sale = Sales.objects.create(store=self.a, recorded_by=self.user, total_amount=2000, balance=2000)
        SalesItem.objects.create(order=sale, product=self.p, unit=self.carton, quantity=2, sale_price=1000)
        return sale

    def test_delete_sale_returns_base_units(self):
        sale = self.make_sale()
        self.assertEqual(self.stock(self.a), 80)
        r = self.client.post(reverse('sales_delete_view', args=[sale.pk]))
        self.assertEqual(r.status_code, 302)
        self.assertFalse(Sales.objects.filter(pk=sale.pk).exists())
        self.assertEqual(self.stock(self.a), 100)  # was 82 before the fix

    def test_delete_sale_via_get_is_refused(self):
        sale = self.make_sale()
        self.client.get(reverse('sales_delete_view', args=[sale.pk]))
        self.assertTrue(Sales.objects.filter(pk=sale.pk).exists())
        self.assertEqual(self.stock(self.a), 80)

    # Item 10 -----------------------------------------------------------
    def stock_value(self, store):
        return sum(b.remaining_quantity * b.unit_cost
                   for b in InventoryBatch.objects.filter(product=self.p, store=store))

    def test_cancelled_sale_returns_stock_at_batch_cost(self):
        self.assertEqual(self.stock_value(self.a), 5000)   # 100 pcs @ 50
        sale = self.make_sale()                             # 2 ctn = 20 pcs
        self.assertEqual(self.stock_value(self.a), 4000)
        ok, msg = sale.cancel_sale(self.user, 'test')
        self.assertTrue(ok, msg)
        self.assertEqual(self.stock(self.a), 100)
        returned = InventoryBatch.objects.filter(product=self.p, store=self.a).latest('id')
        self.assertEqual(returned.remaining_quantity, 20)
        self.assertEqual(returned.unit_cost, 50)             # was 0
        self.assertEqual(self.stock_value(self.a), 5000)     # was 4000

    def test_cancelling_twice_does_not_return_stock_twice(self):
        sale = self.make_sale()
        sale.cancel_sale(self.user, 'test')
        ok, _ = Sales.objects.get(pk=sale.pk).cancel_sale(self.user, 'again')
        self.assertFalse(ok)
        self.assertEqual(self.stock(self.a), 100)

    def test_cancelled_sale_not_double_returned(self):
        sale = self.make_sale()
        ok, msg = sale.cancel_sale(self.user, 'test')
        self.assertTrue(ok, msg)
        self.assertEqual(self.stock(self.a), 100)
        self.client.post(reverse('sales_delete_view', args=[sale.pk]))
        self.assertTrue(Sales.objects.filter(pk=sale.pk).exists())
        sale.delete()  # even a direct delete must not return stock again
        self.assertEqual(self.stock(self.a), 100)

    # Fix 3 -------------------------------------------------------------
    def post_status(self, st, status):
        return self.client.post(reverse('update_transfer_status', args=[st.pk]),
                                data=json.dumps({'status': status}), content_type='application/json')

    def test_complete_transfer_moves_stock_and_syncs_request(self):
        tr = TransferRequest.objects.create(requested_by=self.user, from_store=self.a, to_store=self.b,
                                            status='in_transit')
        st = StockTransfer.objects.create(from_store=self.a, to_store=self.b, status='in_transit',
                                          transfer_request=tr)
        StockTransferItem.objects.create(stock_transfer=st, product=self.p, quantity=3, units=self.carton)
        r = self.post_status(st, 'completed')
        self.assertEqual(r.status_code, 200, r.content)
        st.refresh_from_db(); tr.refresh_from_db()
        self.assertEqual(st.status, 'completed')
        self.assertTrue(st.inventory_changes_applied)
        self.assertEqual(tr.status, 'completed')
        self.assertEqual(self.stock(self.a), 70)
        self.assertEqual(self.stock(self.b), 30)

    def test_failed_completion_rolls_back_status(self):
        InventoryBatch.objects.all().update(remaining_quantity=5)  # batches out of sync
        tr = TransferRequest.objects.create(requested_by=self.user, from_store=self.a, to_store=self.b,
                                            status='in_transit')
        st = StockTransfer.objects.create(from_store=self.a, to_store=self.b, status='in_transit',
                                          transfer_request=tr)
        StockTransferItem.objects.create(stock_transfer=st, product=self.p, quantity=3, units=self.carton)
        r = self.post_status(st, 'completed')
        self.assertEqual(r.status_code, 400)
        st.refresh_from_db(); tr.refresh_from_db()
        self.assertEqual(st.status, 'in_transit')  # still retryable
        self.assertFalse(st.inventory_changes_applied)
        self.assertEqual(tr.status, 'in_transit')
        self.assertEqual(self.stock(self.a), 100)


class DirectTransferCreateTests(TestCase):
    """Item 15: a rejected direct transfer saves nothing; checks are in base units."""

    setUp = StockIntegrityRegressionTests.setUp
    stock = StockIntegrityRegressionTests.stock

    def post(self, *lines):
        data = {'from_store': self.a.pk, 'to_store': self.b.pk, 'status': 'pending', 'note': '',
                'items-TOTAL_FORMS': str(len(lines)), 'items-INITIAL_FORMS': '0',
                'items-MIN_NUM_FORMS': '0', 'items-MAX_NUM_FORMS': '1000'}
        for i, line in enumerate(lines):
            unit, qty = line[0], line[1]
            product = line[2] if len(line) > 2 else self.p
            data.update({f'items-{i}-product': product.pk, f'items-{i}-units': unit.pk,
                         f'items-{i}-quantity': qty})
        return self.client.post(reverse('direct_stock_transfer_create'), data)

    def test_valid_transfer_is_created(self):
        self.post((self.carton, 3))
        t = StockTransfer.objects.get()
        self.assertEqual(t.items.get().base_quantity, 30)

    def test_cartons_checked_in_base_units(self):
        self.post((self.carton, 11))                      # 110 pieces > 100
        self.assertFalse(StockTransfer.objects.exists())

    def test_rejected_transfer_saves_nothing(self):
        # Line 1 is fine, line 2 is short. Line 1 and the transfer used to be
        # saved anyway, behind the "Insufficient stock" error message.
        oil = Product.objects.create(name='Oil')
        ProductUnitPrice.objects.create(product=oil, unit=self.piece, conversion_factor=1, price=10)
        Inventory.objects.create(product=oil, store=self.a, quantity_in_stock=5)
        self.post((self.piece, 60), (self.piece, 10, oil))
        self.assertFalse(StockTransfer.objects.exists())
        self.assertFalse(StockTransferItem.objects.exists())
        self.assertEqual(self.stock(self.a), 100)


class SaleStockUnitConversionTests(TestCase):
    """Sales stock checks and committed stock must compare in BASE units."""

    def setUp(self):
        self.user = User.objects.create_superuser('s', 's@example.com', 'pw')
        self.client.force_login(self.user)
        self.piece = UnitOfMeasure.objects.create(name='Piece', abbreviation='pc')
        self.carton = UnitOfMeasure.objects.create(name='Carton', abbreviation='ctn')
        self.p = Product.objects.create(name='Sugar')
        ProductUnitPrice.objects.create(product=self.p, unit=self.piece, conversion_factor=1, price=100)
        ProductUnitPrice.objects.create(product=self.p, unit=self.carton, conversion_factor=10, price=1000)
        self.a = StoreLocation.objects.create(name='Alpha')
        self.b = StoreLocation.objects.create(name='Beta')
        Inventory.objects.create(product=self.p, store=self.a, quantity_in_stock=100)
        InventoryBatch.objects.create(product=self.p, store=self.a, quantity=100,
                                      remaining_quantity=100, unit_cost=50)
        from app.models.finance import PaymentMethod
        self.cash = PaymentMethod.objects.create(name='Cash')

    def stock(self):
        return Inventory.objects.get(product=self.p, store=self.a).quantity_in_stock

    def sale_post(self, lines, total, existing=0):
        data = {
            # fully paid in cash so no customer is required
            'store': self.a.pk, 'amount_paid': total, 'balance': 0, 'amount_received': total,
            'change': 0, 'total_amount': total, 'payment_method': self.cash.pk,
            'items-TOTAL_FORMS': len(lines), 'items-INITIAL_FORMS': existing,
            'items-MIN_NUM_FORMS': 0, 'items-MAX_NUM_FORMS': 1000,
        }
        for i, line in enumerate(lines):
            for k, v in line.items():
                data[f'items-{i}-{k}'] = v
        return data

    def line(self, unit, qty, **extra):
        return {'product': self.p.pk, 'unit': unit.pk, 'quantity': qty, 'sale_price': 1000, **extra}

    # Item 8 ------------------------------------------------------------
    def test_committed_stock_counts_base_units(self):
        from app.views.sales_views import get_available_stock_for_product
        st = StockTransfer.objects.create(from_store=self.a, to_store=self.b, status='in_transit')
        StockTransferItem.objects.create(stock_transfer=st, product=self.p, quantity=3, units=self.carton)
        # 3 cartons = 30 pieces reserved, not 3
        self.assertEqual(get_available_stock_for_product(self.p.pk, self.a.pk), 70)

    # Item 7 ------------------------------------------------------------
    def test_record_sale_rejects_cartons_beyond_base_stock(self):
        # 11 cartons = 110 pieces > 100 (old check compared 11 <= 100 and passed)
        r = self.client.post(reverse('record_sale'), self.sale_post([self.line(self.carton, 11)], 11000))
        self.assertEqual(r.status_code, 200)  # re-rendered with errors
        self.assertFalse(Sales.objects.exists())
        self.assertIn('Requested: 110', r.content.decode())
        self.assertEqual(self.stock(), 100)

    def test_record_sale_allows_cartons_within_base_stock(self):
        r = self.client.post(reverse('record_sale'), self.sale_post([self.line(self.carton, 10)], 10000))
        self.assertEqual(r.status_code, 302, [str(m) for m in r.context['messages']] if r.context else '')
        self.assertEqual(self.stock(), 0)

    def test_record_sale_sums_lines_of_same_product(self):
        # 6 cartons + 50 pieces = 110 > 100; each line alone would fit
        lines = [self.line(self.carton, 6), self.line(self.piece, 50, sale_price=100)]
        r = self.client.post(reverse('record_sale'), self.sale_post(lines, 11000))
        self.assertEqual(r.status_code, 200)
        self.assertFalse(Sales.objects.exists())
        self.assertEqual(self.stock(), 100)

    def test_update_sale_adds_back_held_base_units(self):
        sale = Sales.objects.create(store=self.a, recorded_by=self.user, total_amount=5000, balance=5000)
        item = SalesItem.objects.create(order=sale, product=self.p, unit=self.carton, quantity=5, sale_price=1000)
        self.assertEqual(self.stock(), 50)
        # 10 cartons = 100 pieces; 50 free + 50 already held by this sale = 100 -> allowed
        data = self.sale_post([self.line(self.carton, 10, id=item.pk)], 10000, existing=1)
        r = self.client.post(reverse('sales_update_view', args=[sale.pk]), data)
        self.assertEqual(r.status_code, 302, [str(m) for m in r.context['messages']] if r.context else '')
        item.refresh_from_db()
        self.assertEqual(item.quantity, 10)
        self.assertEqual(self.stock(), 0)

    def test_update_sale_page_shows_existing_lines(self):
        sale = Sales.objects.create(store=self.a, recorded_by=self.user, total_amount=2000, balance=2000)
        SalesItem.objects.create(order=sale, product=self.p, unit=self.carton, quantity=2, sale_price=1000)
        r = self.client.get(reverse('sales_update_view', args=[sale.pk]))
        self.assertEqual(r.context['formset'].total_form_count(), 1)

    # Item 11 -----------------------------------------------------------
    def stock_in(self, product, store):
        inv = Inventory.objects.filter(product=product, store=store).first()
        return inv.quantity_in_stock if inv else 0

    def test_changing_line_unit_adjusts_base_stock(self):
        sale = Sales.objects.create(store=self.a, recorded_by=self.user, total_amount=2000, balance=2000)
        item = SalesItem.objects.create(order=sale, product=self.p, unit=self.carton, quantity=2, sale_price=1000)
        self.assertEqual(self.stock(), 80)
        item.unit = self.piece          # 2 ctn -> 2 pc: typed qty unchanged
        item.save()
        self.assertEqual(self.stock(), 98)  # was 80: 18 pcs never returned

    def test_changing_line_product_restores_old_product(self):
        salt = Product.objects.create(name='Salt')
        ProductUnitPrice.objects.create(product=salt, unit=self.piece, conversion_factor=1, price=10)
        Inventory.objects.create(product=salt, store=self.a, quantity_in_stock=50)
        InventoryBatch.objects.create(product=salt, store=self.a, quantity=50, remaining_quantity=50, unit_cost=5)
        sale = Sales.objects.create(store=self.a, recorded_by=self.user, total_amount=2000, balance=2000)
        item = SalesItem.objects.create(order=sale, product=self.p, unit=self.carton, quantity=2, sale_price=1000)
        self.assertEqual(self.stock(), 80)
        item.product, item.unit, item.quantity = salt, self.piece, 3
        item.save()
        self.assertEqual(self.stock(), 100)                # sugar fully restored
        self.assertEqual(self.stock_in(salt, self.a), 47)  # salt: 3 taken

    def test_cancelled_line_save_does_not_move_stock(self):
        sale = Sales.objects.create(store=self.a, recorded_by=self.user, total_amount=2000, balance=2000)
        sale.items.create(product=self.p, unit=self.carton, quantity=2, sale_price=1000)
        sale.cancel_sale(self.user, 'x')
        self.assertEqual(self.stock(), 100)

    def test_changing_sale_store_moves_unchanged_lines(self):
        Inventory.objects.create(product=self.p, store=self.b, quantity_in_stock=100)
        InventoryBatch.objects.create(product=self.p, store=self.b, quantity=100, remaining_quantity=100, unit_cost=50)
        sale = Sales.objects.create(store=self.a, recorded_by=self.user, total_amount=2000, balance=2000)
        item = SalesItem.objects.create(order=sale, product=self.p, unit=self.carton, quantity=2, sale_price=1000)
        data = self.sale_post([self.line(self.carton, 2, id=item.pk)], 2000, existing=1)
        data['store'] = self.b.pk   # line itself unchanged
        r = self.client.post(reverse('sales_update_view', args=[sale.pk]), data)
        self.assertEqual(r.status_code, 302, [str(m) for m in r.context['messages']] if r.context else '')
        self.assertEqual(self.stock_in(self.p, self.a), 100)  # was 80
        self.assertEqual(self.stock_in(self.p, self.b), 80)   # was 100


class SaleMoneyTests(TestCase):
    """Item 12: sale money fields come from the lines; edits keep Payment/ledger in step."""

    # Reuse the sale fixtures/helpers without re-running that class's tests
    setUp = SaleStockUnitConversionTests.setUp
    sale_post = SaleStockUnitConversionTests.sale_post
    line = SaleStockUnitConversionTests.line

    def customer(self):
        from app.models.customers import Customer
        return Customer.objects.create(name='Jane')

    def record(self, lines, total, paid, received=None, customer=None):
        data = self.sale_post(lines, total)
        data.update({'amount_paid': paid, 'amount_received': received if received is not None else paid,
                     'balance': total - paid})
        if customer:
            data['customer'] = customer.pk
        r = self.client.post(reverse('record_sale'), data)
        self.assertEqual(r.status_code, 302, [str(m) for m in r.context['messages']] if r.context else '')
        return Sales.objects.latest('id')

    def test_browser_total_is_ignored(self):
        sale = self.record([self.line(self.carton, 2)], total=1, paid=1)  # lines are worth 2000
        self.assertEqual(sale.total_amount, 2000)
        self.assertEqual(sale.balance, 1999)
        self.assertEqual(sale.status, 'PARTIALLY_PAID')

    def test_overpayment_is_change_not_negative_balance(self):
        sale = self.record([self.line(self.carton, 2)], total=2000, paid=2500)
        self.assertEqual((sale.amount_paid, sale.balance, sale.change), (2000, 0, 500))
        self.assertEqual(sale.status, 'FULFILLED')   # was PARTIALLY_PAID with balance -500

    def test_edit_updates_payment_and_ledger(self):
        from app.models.customers import Payment, CustomerLedger
        jane = self.customer()
        sale = self.record([self.line(self.carton, 2)], total=2000, paid=2000, customer=jane)
        self.assertEqual(Payment.objects.get(reference=sale.receipt_no).amount, 2000)
        item = sale.items.get()

        data = self.sale_post([self.line(self.carton, 1, id=item.pk)], 1000, existing=1)
        data.update({'amount_paid': 1000, 'amount_received': 1000, 'balance': 0, 'customer': jane.pk})
        r = self.client.post(reverse('sales_update_view', args=[sale.pk]), data)
        self.assertEqual(r.status_code, 302, [str(m) for m in r.context['messages']] if r.context else '')

        sale.refresh_from_db(); jane.refresh_from_db()
        self.assertEqual((sale.total_amount, sale.amount_paid, sale.balance), (1000, 1000, 0))
        self.assertEqual(Payment.objects.get(reference=sale.receipt_no).amount, 1000)  # was 2000
        ledger = CustomerLedger.objects.filter(customer=jane)
        self.assertEqual(ledger.get(transaction_type='SALE').debit, 1000)              # was 2000
        self.assertEqual(ledger.get(transaction_type='PAYMENT').credit, 1000)          # was 2000
        self.assertEqual(jane.balance, 0)

    def test_edit_to_unpaid_removes_payment(self):
        from app.models.customers import Payment
        jane = self.customer()
        sale = self.record([self.line(self.carton, 2)], total=2000, paid=2000, customer=jane)
        item = sale.items.get()
        data = self.sale_post([self.line(self.carton, 2, id=item.pk)], 2000, existing=1)
        data.update({'amount_paid': 0, 'amount_received': 0, 'balance': 2000, 'customer': jane.pk})
        r = self.client.post(reverse('sales_update_view', args=[sale.pk]), data)
        self.assertEqual(r.status_code, 302, [str(m) for m in r.context['messages']] if r.context else '')
        jane.refresh_from_db()
        self.assertFalse(Payment.objects.filter(reference=sale.receipt_no).exists())
        self.assertEqual(jane.balance, 2000)   # owes the full sale


class SaleFinanceCorrectionTests(TestCase):
    """Cancelling voids the sale's ledger/cash flow; fix_sale_finances repairs old data."""

    setUp = SaleStockUnitConversionTests.setUp
    sale_post = SaleStockUnitConversionTests.sale_post
    line = SaleStockUnitConversionTests.line
    customer = SaleMoneyTests.customer
    record = SaleMoneyTests.record

    def test_cancel_reverses_ledger_and_cash_flow(self):
        from app.models.customers import CustomerLedger
        from app.models.finance import CashFlow
        jane = self.customer()
        sale = self.record([self.line(self.carton, 2)], total=2000, paid=500, customer=jane)
        jane.refresh_from_db()
        self.assertEqual(jane.balance, 1500)
        ok, msg = sale.cancel_sale(self.user, 'wrong item')
        self.assertTrue(ok, msg)
        jane.refresh_from_db()
        self.assertEqual(jane.balance, 0)                                  # was 1500
        net = sum(c.amount for c in CashFlow.objects.filter(reference__startswith=sale.receipt_no))
        self.assertEqual(net, 0)                                           # was 2000
        # history kept: original rows + reversals
        self.assertEqual(CustomerLedger.objects.filter(customer=jane).count(), 4)
        # a second call adds nothing
        from app.views.salehelp import reverse_sale_finance
        reverse_sale_finance(Sales.objects.get(pk=sale.pk))
        self.assertEqual(CustomerLedger.objects.filter(customer=jane).count(), 4)

    def run_fix(self, *args):
        from io import StringIO
        from django.core.management import call_command
        out = StringIO()
        call_command('fix_sale_finances', *args, stdout=out)
        return out.getvalue()

    def test_fix_recomputes_legacy_sales(self):
        from app.models.customers import Payment
        # legacy: total 0, fully settled; lines worth 2000
        legacy = Sales.objects.create(store=self.a, recorded_by=self.user, total_amount=0,
                                      amount_paid=0, balance=0)
        SalesItem.objects.create(order=legacy, product=self.p, unit=self.carton, quantity=2, sale_price=1000)
        Sales.objects.filter(pk=legacy.pk).update(total_amount=0, balance=0, status='Fulfilled')
        # paid edited to 1000 but Payment left at 400 (the old edit bug)
        jane = self.customer()
        edited = self.record([self.line(self.piece, 10, sale_price=100)], total=1000, paid=400, customer=jane)
        Sales.objects.filter(pk=edited.pk).update(amount_paid=1000, balance=0, status='FULFILLED')
        # no lines: left alone
        empty = Sales.objects.create(store=self.a, recorded_by=self.user, total_amount=0, amount_paid=500, balance=0)

        out = self.run_fix('--dry-run')
        self.assertIn('Dry run', out)
        legacy.refresh_from_db()
        self.assertEqual(legacy.total_amount, 0)                # dry run saved nothing

        self.run_fix()
        legacy.refresh_from_db(); edited.refresh_from_db(); empty.refresh_from_db(); jane.refresh_from_db()
        self.assertEqual((legacy.total_amount, legacy.amount_paid, legacy.balance, legacy.status),
                         (2000, 2000, 0, 'FULFILLED'))          # stays settled, not a new debt
        self.assertEqual(Payment.objects.get(reference=edited.receipt_no).amount, 1000)
        self.assertEqual(jane.balance, 0)
        self.assertEqual((empty.total_amount, empty.amount_paid), (0, 500))

        self.assertIn('Changed 0 sale', self.run_fix())         # second run: no-op

    def test_later_payments_are_not_counted_twice(self):
        from app.models.customers import Payment
        from app.services.customer_transactions import allocate_bulk_payment_to_sales
        jane = self.customer()
        sale = self.record([self.line(self.carton, 1)], total=1000, paid=400, customer=jane)
        allocate_bulk_payment_to_sales(jane, 600, self.cash, reference='', note='later')
        sale.refresh_from_db()
        self.assertEqual(sale.amount_paid, 1000)               # 400 at sale + 600 later
        self.run_fix()
        jane.refresh_from_db()
        self.assertEqual(Payment.objects.get(reference=sale.receipt_no).amount, 400)  # not 1000
        self.assertEqual(jane.balance, 0)                      # not -600


class TransferRequestFlowTests(TestCase):
    """Request status after a transfer is created, and bulk creation."""

    def setUp(self):
        self.user = User.objects.create_superuser('r', 'r@example.com', 'pw')
        self.client.force_login(self.user)
        self.piece = UnitOfMeasure.objects.create(name='Piece', abbreviation='pc')
        self.carton = UnitOfMeasure.objects.create(name='Carton', abbreviation='ctn')
        self.p = Product.objects.create(name='Sugar')
        ProductUnitPrice.objects.create(product=self.p, unit=self.piece, conversion_factor=1, price=100)
        ProductUnitPrice.objects.create(product=self.p, unit=self.carton, conversion_factor=10, price=1000)
        self.a = StoreLocation.objects.create(name='Alpha')
        self.b = StoreLocation.objects.create(name='Beta')
        Inventory.objects.create(product=self.p, store=self.a, quantity_in_stock=100)

    def approved_request(self, cartons=3):
        from app.models.transactions import TransferRequestItem
        tr = TransferRequest.objects.create(requested_by=self.user, from_store=self.a,
                                            to_store=self.b, status='approved')
        TransferRequestItem.objects.create(transfer_request=tr, product=self.p,
                                           quantity=cartons, units=self.carton)
        return tr

    def xhr_post(self, url, data=None):
        return self.client.post(url, data or {}, HTTP_X_REQUESTED_WITH='XMLHttpRequest')

    # Item 6 ------------------------------------------------------------
    def test_request_stays_approved_after_transfer_created(self):
        tr = self.approved_request()
        r = self.xhr_post(reverse('create_transfer_from_request', args=[tr.pk]))
        self.assertEqual(r.status_code, 200, r.content)
        tr.refresh_from_db()
        self.assertEqual(tr.status, 'approved')  # was reset to 'pending'
        # Visiting the request list (runs the status sync) must not reset it either
        self.client.get(reverse('transfer_request_list'))
        tr.refresh_from_db()
        self.assertEqual(tr.status, 'approved')

    def test_sync_repairs_request_wrongly_reset_to_pending(self):
        tr = self.approved_request()
        StockTransfer.objects.create(transfer_request=tr, from_store=self.a, to_store=self.b, status='pending')
        TransferRequest.objects.filter(pk=tr.pk).update(status='pending')  # old buggy state
        self.client.get(reverse('transfer_request_list'))
        tr.refresh_from_db()
        self.assertEqual(tr.status, 'approved')

    def test_request_with_transfer_cannot_be_approved_again(self):
        tr = self.approved_request()
        StockTransfer.objects.create(transfer_request=tr, from_store=self.a, to_store=self.b, status='pending')
        TransferRequest.objects.filter(pk=tr.pk).update(status='pending')
        r = self.client.post(reverse('approve_transfer_request', args=[tr.pk]), {'approve': 'true'})
        self.assertEqual(r.status_code, 404)

    def test_in_transit_transfer_still_mirrored_to_request(self):
        tr = self.approved_request()
        StockTransfer.objects.create(transfer_request=tr, from_store=self.a, to_store=self.b, status='in_transit')
        self.client.get(reverse('transfer_request_list'))
        tr.refresh_from_db()
        self.assertEqual(tr.status, 'in_transit')

    # Item 5 ------------------------------------------------------------
    def test_bulk_create_transfers(self):
        tr1, tr2 = self.approved_request(3), self.approved_request(2)
        r = self.xhr_post(reverse('create_bulk_transfers'), {'request_ids': [tr1.pk, tr2.pk]})
        data = r.json()
        self.assertTrue(data['success'], data)
        self.assertEqual(data['created'], 2)
        self.assertEqual(data['errors'], [])
        item = StockTransferItem.objects.get(stock_transfer__transfer_request=tr1)
        self.assertEqual((item.quantity, item.base_quantity), (3, 30))  # no double conversion
        tr1.refresh_from_db()
        self.assertEqual(tr1.status, 'approved')

    def test_bulk_create_reports_failure(self):
        tr = self.approved_request()
        self.xhr_post(reverse('create_bulk_transfers'), {'request_ids': [tr.pk]})
        r = self.xhr_post(reverse('create_bulk_transfers'), {'request_ids': [tr.pk]})
        data = r.json()
        self.assertFalse(data['success'])
        self.assertEqual(data['created'], 0)
        self.assertIn('already exists', data['error'])
        self.assertEqual(StockTransfer.objects.filter(transfer_request=tr).count(), 1)

    def test_model_approve_creates_transfer(self):
        from app.models.transactions import TransferRequestItem
        tr = TransferRequest.objects.create(requested_by=self.user, from_store=self.a, to_store=self.b)
        TransferRequestItem.objects.create(transfer_request=tr, product=self.p, quantity=3, units=self.carton)
        st = tr.approve(self.user)
        self.assertEqual(st.items.get().base_quantity, 30)


class PurchaseCostUnitTests(TestCase):
    """Item 9: purchase unit_cost is per CHOSEN unit; batches are valued per base unit."""

    def setUp(self):
        self.user = User.objects.create_superuser('p', 'p@example.com', 'pw')
        self.client.force_login(self.user)
        self.piece = UnitOfMeasure.objects.create(name='Piece', abbreviation='pc')
        self.carton = UnitOfMeasure.objects.create(name='Carton', abbreviation='ctn')
        self.dozen = UnitOfMeasure.objects.create(name='Dozen', abbreviation='dz')
        self.p = Product.objects.create(name='Soap')
        ProductUnitPrice.objects.create(product=self.p, unit=self.piece, conversion_factor=1, price=100)
        ProductUnitPrice.objects.create(product=self.p, unit=self.carton, conversion_factor=10, price=1000)
        ProductUnitPrice.objects.create(product=self.p, unit=self.dozen, conversion_factor=12, price=1200)
        self.store = StoreLocation.objects.create(name='Main')
        self.supplier = Supplier.objects.create(name='Acme')
        # A received order: lines added to it go straight into stock (item 13)
        self.order = PurchaseOrder.objects.create(supplier=self.supplier, store=self.store,
                                                  status='RECEIVED', recorded_by='p')
        self.order.apply_stock_status()

    def add(self, unit, qty, cost):
        return PurchaseOrderItem.objects.create(order=self.order, product=self.p, unit=unit,
                                                quantity=qty, unit_cost=cost)

    def test_carton_purchase_batch_valued_per_piece(self):
        item = self.add(self.carton, 2, 1000)
        batch = InventoryBatch.objects.get(purchase_order_item=item)
        self.assertEqual(batch.quantity, 20)
        self.assertEqual(batch.unit_cost, Decimal('100.00'))  # was 1000 (10x)
        self.assertEqual(item.cost, 2000)
        self.order.refresh_from_db()
        self.assertEqual(self.order.total_cost, 2000)  # was 20000

    def test_fractional_base_cost_is_kept(self):
        item = self.add(self.dozen, 1, 1000)
        batch = InventoryBatch.objects.get(purchase_order_item=item)
        batch.refresh_from_db()
        self.assertEqual(batch.unit_cost, Decimal('83.33'))

    def test_piece_purchase_unchanged(self):
        item = self.add(self.piece, 5, 100)
        self.assertEqual(InventoryBatch.objects.get(purchase_order_item=item).unit_cost, 100)
        self.order.refresh_from_db()
        self.assertEqual(self.order.total_cost, 500)

    # Item 13 -----------------------------------------------------------
    def stock(self):
        inv = Inventory.objects.filter(product=self.p, store=self.store).first()
        return inv.quantity_in_stock if inv else 0

    def pending_order(self):
        order = PurchaseOrder.objects.create(supplier=self.supplier, store=self.store,
                                             status='PENDING', recorded_by='p')
        PurchaseOrderItem.objects.create(order=order, product=self.p, unit=self.carton, quantity=3, unit_cost=1000)
        return order

    def test_pending_order_adds_no_stock(self):
        order = self.pending_order()
        self.assertEqual(self.stock(), 0)                 # was 30
        self.assertFalse(InventoryBatch.objects.filter(purchase_order_item__order=order).exists())

    def test_receiving_adds_stock_once(self):
        order = self.pending_order()
        order.status = 'RECEIVED'; order.save()
        order.apply_stock_status()
        order.apply_stock_status()                        # second call: no-op
        self.assertEqual(self.stock(), 30)
        batch = InventoryBatch.objects.get(purchase_order_item__order=order)
        self.assertEqual((batch.remaining_quantity, batch.unit_cost), (30, Decimal('100.00')))

    def test_back_to_pending_removes_stock(self):
        order = self.pending_order()
        order.status = 'RECEIVED'; order.save(); order.apply_stock_status()
        order.status = 'PENDING'; order.save(); order.apply_stock_status()
        self.assertEqual(self.stock(), 0)
        order.refresh_from_db()
        self.assertFalse(order.stock_received)

    def test_back_to_pending_refused_once_stock_is_used(self):
        from django.core.exceptions import ValidationError
        order = self.pending_order()
        order.status = 'RECEIVED'; order.save(); order.apply_stock_status()
        sale = Sales.objects.create(store=self.store, recorded_by=self.user, total_amount=100, balance=100)
        SalesItem.objects.create(order=sale, product=self.p, unit=self.piece, quantity=5, sale_price=100)
        order.status = 'PENDING'; order.save()
        with self.assertRaises(ValidationError):
            order.apply_stock_status()

    def test_edit_view_receives_stock(self):
        order = self.pending_order()
        item = order.items.get()
        data = {
            'supplier': self.supplier.pk, 'store': self.store.pk, 'status': 'RECEIVED',
            'total_cost': '0', 'note': '',
            'items-TOTAL_FORMS': '1', 'items-INITIAL_FORMS': '1',
            'items-MIN_NUM_FORMS': '0', 'items-MAX_NUM_FORMS': '1000',
            'items-0-id': item.pk, 'items-0-product': self.p.pk, 'items-0-unit': self.carton.pk,
            'items-0-quantity': 3, 'items-0-unit_cost': 1000, 'items-0-expiry_date': '',
        }
        r = self.client.post(reverse('edit_purchase_order', args=[order.pk]), data)
        self.assertEqual(r.status_code, 302)
        self.assertEqual(self.stock(), 30)

    def test_mark_received_button_adds_stock_once(self):
        order = self.pending_order()
        url = reverse('mark_purchase_order_received', args=[order.pk])
        self.assertEqual(self.client.post(url).status_code, 302)
        self.client.post(url)                             # double click: no-op
        order.refresh_from_db()
        self.assertEqual((order.status, order.stock_received), ('RECEIVED', True))
        self.assertEqual(self.stock(), 30)

    def test_mark_received_legacy_pending_order_adds_nothing(self):
        # Orders from before item 13 already added their stock on save
        order = self.pending_order()
        PurchaseOrder.objects.filter(pk=order.pk).update(stock_received=True)
        add_before = self.stock()
        self.client.post(reverse('mark_purchase_order_received', args=[order.pk]))
        self.assertEqual(self.stock(), add_before)

    def test_mark_received_requires_post(self):
        order = self.pending_order()
        self.client.get(reverse('mark_purchase_order_received', args=[order.pk]))
        order.refresh_from_db()
        self.assertEqual(order.status, 'PENDING')

    def test_deleting_received_order_removes_its_stock(self):
        order = self.pending_order()
        order.status = 'RECEIVED'; order.save(); order.apply_stock_status()
        r = self.client.post(reverse('delete_purchase_order', args=[order.pk]))
        self.assertEqual(r.status_code, 302)
        self.assertFalse(PurchaseOrder.objects.filter(pk=order.pk).exists())
        self.assertEqual(self.stock(), 0)

    def test_edit_total_includes_unchanged_lines(self):
        a = self.add(self.carton, 2, 1000)   # 2000, left unchanged
        b = self.add(self.piece, 5, 100)     # 500 -> 6 x 100 = 600
        data = {
            'supplier': self.supplier.pk, 'store': self.store.pk, 'status': 'PENDING',
            'total_cost': '0', 'note': '',
            'items-TOTAL_FORMS': '2', 'items-INITIAL_FORMS': '2',
            'items-MIN_NUM_FORMS': '0', 'items-MAX_NUM_FORMS': '1000',
        }
        for i, (it, qty) in enumerate(((a, 2), (b, 6))):
            data.update({f'items-{i}-id': it.pk, f'items-{i}-product': self.p.pk,
                         f'items-{i}-unit': it.unit.pk, f'items-{i}-quantity': qty,
                         f'items-{i}-unit_cost': int(it.unit_cost), f'items-{i}-expiry_date': ''})
        r = self.client.post(reverse('edit_purchase_order', args=[self.order.pk]), data)
        self.assertEqual(r.status_code, 302)
        self.order.refresh_from_db()
        self.assertEqual(self.order.total_cost, 2600)  # was 600: unchanged line dropped


class StockAdjustmentTests(TestCase):
    """Item 14: adjustments use the chosen unit and never clamp silently."""

    def setUp(self):
        self.user = User.objects.create_superuser('a', 'a@example.com', 'pw')
        self.client.force_login(self.user)
        self.kg = UnitOfMeasure.objects.create(name='Kilogram', abbreviation='kg')
        self.sack = UnitOfMeasure.objects.create(name='Sack 25', abbreviation='s25')
        self.p = Product.objects.create(name='Sugar')
        ProductUnitPrice.objects.create(product=self.p, unit=self.kg, conversion_factor=1, price=100)
        ProductUnitPrice.objects.create(product=self.p, unit=self.sack, conversion_factor=25, price=2500)
        self.store = StoreLocation.objects.create(name='Main')
        self.inv = Inventory.objects.create(product=self.p, store=self.store, quantity_in_stock=60)
        InventoryBatch.objects.create(product=self.p, store=self.store, quantity=60,
                                      remaining_quantity=60, unit_cost=90)

    def adjust(self, unit, qty, cost=''):
        return self.client.post(reverse('adjust_stock'), {
            'store': self.store.pk, 'product': self.p.pk, 'unit': unit.pk,
            'quantity_change': qty, 'unit_cost': cost, 'reference': '', 'reason': 'test',
        }, HTTP_REFERER='/')

    def stock(self):
        self.inv.refresh_from_db()
        return self.inv.quantity_in_stock

    def batches_left(self):
        return sum(InventoryBatch.objects.filter(product=self.p, store=self.store)
                   .values_list('remaining_quantity', flat=True))

    def test_decrease_in_sacks_uses_conversion(self):
        self.adjust(self.sack, -2)
        self.assertEqual(self.stock(), 10)                # 60 - 50 (was 60 - 2)
        self.assertEqual(self.batches_left(), 10)         # batches drawn down too
        mv = StockMovement.objects.filter(transaction_type='ADJUSTMENT').get()
        self.assertEqual((mv.quantity, mv.units_in_stock), (-50, 10))

    def test_decrease_beyond_stock_is_refused_not_clamped(self):
        r = self.adjust(self.sack, -3)                    # 75 kg > 60 in stock
        self.assertEqual(r.status_code, 302)
        self.assertEqual(self.stock(), 60)
        self.assertFalse(StockAdjustment.objects.exists())   # rolled back
        self.assertFalse(StockMovement.objects.filter(transaction_type='ADJUSTMENT').exists())

    def test_increase_in_sacks_costs_batch_per_base_unit(self):
        self.adjust(self.sack, 1, 2500)
        self.assertEqual(self.stock(), 85)
        batch = InventoryBatch.objects.exclude(unit_cost=90).get()
        self.assertEqual((batch.quantity, batch.unit_cost), (25, Decimal('100.00')))

    def test_batch_reference_applies_all_or_nothing(self):
        a = StockAdjustment.objects.create(store=self.store, product=self.p, unit=self.kg, reference='R1',
                                           quantity_change=10, created_by=self.user)
        StockAdjustment.objects.create(store=self.store, product=self.p, unit=self.sack, reference='R1',
                                       quantity_change=-100, created_by=self.user)
        from django.core.exceptions import ValidationError
        with self.assertRaises(ValidationError):
            a.apply()
        self.assertEqual(self.stock(), 60)
        self.assertFalse(StockAdjustment.objects.filter(status='applied').exists())


class ModelPropertyTests(TestCase):
    """Properties that used to raise on every saved object."""

    def setUp(self):
        self.user = User.objects.create_superuser('mp', 'mp@example.com', 'pw')
        self.piece = UnitOfMeasure.objects.create(name='Piece', abbreviation='pc')
        self.carton = UnitOfMeasure.objects.create(name='Carton', abbreviation='ctn')
        self.p = Product.objects.create(name='Sugar')
        ProductUnitPrice.objects.create(product=self.p, unit=self.piece, conversion_factor=1, price=100)
        ProductUnitPrice.objects.create(product=self.p, unit=self.carton, conversion_factor=10, price=1000)
        self.a = StoreLocation.objects.create(name='Alpha')
        self.b = StoreLocation.objects.create(name='Beta')
        Inventory.objects.create(product=self.p, store=self.a, quantity_in_stock=100)
        self.batch = InventoryBatch.objects.create(product=self.p, store=self.a, quantity=100,
                                                   remaining_quantity=100, unit_cost=50)
        InventoryBatch.objects.create(product=self.p, store=self.b, quantity=5,
                                      remaining_quantity=5, unit_cost=7)

    def test_total_sales_quantity_in_base_units_without_cancelled(self):
        sale = Sales.objects.create(store=self.a, recorded_by=self.user, total_amount=2100, balance=2100)
        SalesItem.objects.create(order=sale, product=self.p, unit=self.carton, quantity=2, sale_price=1000)
        SalesItem.objects.create(order=sale, product=self.p, unit=self.piece, quantity=1, sale_price=100)
        self.assertEqual(self.p.total_sales_quantity, 21)
        SalesItem.objects.filter(unit=self.piece).update(is_cancelled=True)
        self.assertEqual(self.p.total_sales_quantity, 20)

    def test_batch_total_inventory_value_is_its_store(self):
        self.assertEqual(self.batch.total_inventory_value, 5000)


class ModuleAccessTests(TestCase):
    """Roles are enforced on the server, not just by hiding menu links."""

    def setUp(self):
        from app.models.human_resource import Role, RoleModule, UserProfile
        self.Role = Role
        self.sales_role = Role.objects.create(name='Sales Person')
        RoleModule.objects.create(role=self.sales_role, module_id=4, module_name='Sales')
        self.admin_role = Role.objects.create(name='Admin', is_superuser=True)
        self.user = User.objects.create_user('seller', 's@example.com', 'pw')
        profile, _ = UserProfile.objects.get_or_create(user=self.user)
        profile.roles.add(self.sales_role)
        self.profile = profile
        self.client.force_login(self.user)

    def test_page_outside_role_is_forbidden(self):
        self.assertEqual(self.client.get(reverse('users_list_page')).status_code, 403)
        self.assertEqual(self.client.get(reverse('purchase_order_list')).status_code, 403)
        self.assertEqual(self.client.get(reverse('inventory_details')).status_code, 403)

    def test_cannot_assign_self_admin_role(self):
        r = self.client.post(reverse('role_assign_to_user_page', args=[self.admin_role.pk, self.user.pk]))
        self.assertEqual(r.status_code, 403)
        self.assertFalse(self.profile.roles.filter(pk=self.admin_role.pk).exists())

    def test_page_inside_role_and_dashboard_are_allowed(self):
        self.assertEqual(self.client.get(reverse('sales_list')).status_code, 200)
        self.assertEqual(self.client.get(reverse('index_page')).status_code, 200)

    def test_superuser_is_not_restricted(self):
        self.client.force_login(User.objects.create_superuser('boss', 'b@example.com', 'pw'))
        self.assertEqual(self.client.get(reverse('users_list_page')).status_code, 200)


class PendingApprovalPageTests(TestCase):
    def test_manage_requisitions_page_lists_pending_requests(self):
        user = User.objects.create_superuser('ap', 'ap@example.com', 'pw')
        self.client.force_login(user)
        a = StoreLocation.objects.create(name='Alpha')
        b = StoreLocation.objects.create(name='Beta')
        req = TransferRequest.objects.create(from_store=a, to_store=b, requested_by=user, status='pending')
        r = self.client.get(reverse('transfer_request_for_approval'))
        self.assertEqual(r.status_code, 200)
        self.assertContains(r, reverse('approve_transfer_request', args=[req.id]))


class ReceiptNumberTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_superuser('rn', 'rn@example.com', 'pw')
        self.store = StoreLocation.objects.create(name='Alpha')

    def new_sale(self):
        return Sales(store=self.store, recorded_by=self.user, total_amount=0, balance=0)

    def test_numbers_increase_per_store_and_year(self):
        a, b = self.new_sale(), self.new_sale()
        a.save(); b.save()
        self.assertEqual(int(b.receipt_no.split('-')[1]), int(a.receipt_no.split('-')[1]) + 1)

    def test_collision_with_concurrent_sale_retries_with_next_number(self):
        from unittest import mock
        first = self.new_sale(); first.save()
        real = Sales._next_receipt_no
        calls = []

        def stale_then_real(sale):
            calls.append(1)
            # first call returns the number the "other" sale just took
            return first.receipt_no if len(calls) == 1 else real(sale)

        with mock.patch.object(Sales, '_next_receipt_no', stale_then_real):
            second = self.new_sale()
            second.save()
        self.assertEqual(len(calls), 2)
        self.assertNotEqual(second.receipt_no, first.receipt_no)
        self.assertEqual(Sales.objects.count(), 2)


class ReportBaseUnitTests(TestCase):
    """Report quantity totals and COGS cost are in base units."""

    setUp = PurchaseCostUnitTests.setUp
    add = PurchaseCostUnitTests.add

    def test_items_sold_total_is_in_base_units(self):
        from app.selectors.sales_selectors import get_total_items_sold, get_top_selling_products
        self.add(self.carton, 5, 1000)                      # 50 pieces in stock
        sale = Sales.objects.create(store=self.store, recorded_by=self.user, total_amount=0, balance=0)
        SalesItem.objects.create(order=sale, product=self.p, unit=self.carton, quantity=2, sale_price=1000)
        SalesItem.objects.create(order=sale, product=self.p, unit=self.piece, quantity=3, sale_price=100)
        self.assertEqual(get_total_items_sold(), 23)        # was 5 (2 cartons + 3 pieces)
        self.assertEqual(get_top_selling_products()[0]['total_sold'], 23)

    def test_purchase_cost_per_base_unit_weights_by_quantity(self):
        from app.views.reports.inventory_reports import purchase_cost_per_base_unit
        self.add(self.carton, 2, 1000)                      # 20 pieces for 2000
        self.add(self.piece, 10, 80)                        # 10 pieces for 800
        cost = purchase_cost_per_base_unit(PurchaseOrderItem.objects.filter(product=self.p))
        self.assertEqual(cost.quantize(Decimal('0.01')), Decimal('93.33'))   # 2800 / 30, was avg(1000, 80)


class PurchaseExportTests(TestCase):
    """CSV/Excel purchase exports crashed on every period (date().date())
    and on Q4 (month 13)."""

    setUp = PurchaseCostUnitTests.setUp
    add = PurchaseCostUnitTests.add

    def test_exports_work_for_each_period_type(self):
        self.add(self.carton, 2, 1000)
        for name in ('export_purchase_csv', 'export_purchase_excel'):
            for q in ('', '?report_type=monthly&period=2025-12', '?report_type=quarterly&period=2025-Q4',
                      '?report_type=yearly&period=2025'):
                with self.subTest(name=name, q=q):
                    self.assertEqual(self.client.get(reverse(name) + q).status_code, 200)


class RebuildCustomerLedgersTests(TestCase):
    """rebuild_customer_ledgers: ledger = sales and payments, balance = what is owed."""

    setUp = SaleStockUnitConversionTests.setUp
    sale_post = SaleStockUnitConversionTests.sale_post
    line = SaleStockUnitConversionTests.line
    customer = SaleMoneyTests.customer
    record = SaleMoneyTests.record

    def run_cmd(self):
        from io import StringIO
        from django.core.management import call_command
        out = StringIO()
        call_command('rebuild_customer_ledgers', stdout=out)
        return out.getvalue()

    def make_old_style(self, sale):
        """Old data: at-sale Payment without reference, no SALE debit in the ledger."""
        from app.models.customers import CustomerLedger, Payment
        Payment.objects.filter(reference=sale.receipt_no).update(reference=None)
        CustomerLedger.objects.filter(transaction_type='SALE').delete()

    def test_old_payment_is_linked_and_balance_is_what_is_owed(self):
        from app.models.customers import CustomerLedger, Payment
        jane = self.customer()
        sale = self.record([self.line(self.carton, 2)], total=2000, paid=1500, customer=jane)
        self.make_old_style(sale)
        self.run_cmd()
        jane.refresh_from_db()
        self.assertEqual(jane.balance, 500)                                  # was -1500
        self.assertEqual(Payment.objects.filter(customer=jane).count(), 1)   # linked, not duplicated
        self.assertEqual(Payment.objects.get(customer=jane).reference, sale.receipt_no)
        rows = CustomerLedger.objects.filter(customer=jane).count()
        self.run_cmd()                                                       # second run: same result
        jane.refresh_from_db()
        self.assertEqual((jane.balance, CustomerLedger.objects.filter(customer=jane).count()), (500, rows))

    def test_missing_payment_is_created_and_unallocated_payment_is_credit(self):
        from app.models.customers import Payment
        jane = self.customer()
        sale = self.record([self.line(self.carton, 2)], total=2000, paid=2000, customer=jane)
        Payment.objects.filter(reference=sale.receipt_no).delete()
        Payment.objects.create(customer=jane, amount=300, payment_method=self.cash)   # not allocated
        self.run_cmd()
        jane.refresh_from_db()
        self.assertEqual(jane.balance, -300)
        self.assertEqual(Payment.objects.get(reference=sale.receipt_no).amount, 2000)

    def test_cancelled_sale_with_its_payment_nets_to_zero(self):
        jane = self.customer()
        sale = self.record([self.line(self.carton, 2)], total=2000, paid=2000, customer=jane)
        ok, msg = sale.cancel_sale(self.user, 'wrong item')
        self.assertTrue(ok, msg)
        self.run_cmd()
        jane.refresh_from_db()
        self.assertEqual(jane.balance, 0)


class CustomerLedgerDetailTests(TestCase):
    setUp = SaleStockUnitConversionTests.setUp
    sale_post = SaleStockUnitConversionTests.sale_post
    line = SaleStockUnitConversionTests.line
    customer = SaleMoneyTests.customer
    record = SaleMoneyTests.record

    def test_entry_page_shows_related_sale_payment_and_running_balance(self):
        from app.models.customers import CustomerLedger
        jane = self.customer()
        sale = self.record([self.line(self.carton, 2)], total=2000, paid=500, customer=jane)
        debit = CustomerLedger.objects.get(customer=jane, transaction_type='SALE')
        credit = CustomerLedger.objects.get(customer=jane, transaction_type='PAYMENT')

        r = self.client.get(reverse('customer_ledger_detail', args=[debit.pk]))
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.context['sale'], sale)
        self.assertEqual(r.context['balance_after'], 2000)

        r = self.client.get(reverse('customer_ledger_detail', args=[credit.pk]))
        self.assertEqual(r.context['payment'].reference, sale.receipt_no)
        self.assertEqual(r.context['balance_after'], 1500)

        r = self.client.get(reverse('customer_ledger_list'))
        self.assertContains(r, reverse('customer_ledger_detail', args=[debit.pk]))


class PurchasePdfExportTests(TestCase):
    """The purchase PDF export uses the report page's filters (it used to
    read only date_from/date_to and default to the current month)."""

    setUp = PurchaseCostUnitTests.setUp
    add = PurchaseCostUnitTests.add

    def pdf_tables(self, query=''):
        from unittest import mock
        from reportlab.platypus import SimpleDocTemplate, Table
        captured = []
        orig = SimpleDocTemplate.build

        def build(doc, flowables, *a, **k):
            captured.extend(flowables)
            return orig(doc, flowables, *a, **k)

        with mock.patch.object(SimpleDocTemplate, 'build', build):
            r = self.client.get(reverse('export_purchase_pdf') + query)
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r['Content-Type'], 'application/pdf')
        return [f._cellvalues for f in captured if isinstance(f, Table)]

    def test_pdf_follows_page_filters(self):
        self.add(self.carton, 2, 1000)
        other = PurchaseOrder.objects.create(supplier=self.supplier, store=self.store,
                                             status='PENDING', recorded_by='p')
        PurchaseOrderItem.objects.create(order=other, product=self.p, unit=self.piece, quantity=5, unit_cost=90)
        PurchaseOrder.objects.filter(pk=other.pk).update(purchase_date='2020-01-15')

        summary = dict(self.pdf_tables()[0][1:])                      # no filter: all orders
        self.assertEqual(summary['Total Purchase Orders'], '2')
        summary = dict(self.pdf_tables('?daterange=2020-01-01 - 2020-01-31')[0][1:])
        self.assertEqual(summary['Total Purchase Orders'], '1')
        summary = dict(self.pdf_tables('?status=RECEIVED')[0][1:])
        self.assertEqual(summary['Total Purchase Orders'], '1')

    def test_report_page_pdf_links_to_server_export(self):
        r = self.client.get(reverse('purchase_details'))
        self.assertContains(r, reverse('export_purchase_pdf'))


class FinanceModuleTests(TestCase):
    """Finance (6) grants the whole Finance menu: expenses (14) and accounting (16)."""

    def login_with_modules(self, *module_ids):
        from app.models.human_resource import Role, RoleModule, UserProfile
        role = Role.objects.create(name='R' + ''.join(map(str, module_ids)))
        for m in module_ids:
            RoleModule.objects.create(role=role, module_id=m, module_name=str(m))
        user = User.objects.create_user('u' + role.name, 'u@example.com', 'pw')
        profile, _ = UserProfile.objects.get_or_create(user=user)
        profile.roles.add(role)
        self.client.force_login(user)

    def test_finance_opens_expense_and_accounting_pages(self):
        self.login_with_modules(6)
        for name in ('expense_list', 'expensecategory_list', 'bankaccount_list',
                     'banktransaction_list', 'cashflow_list'):
            with self.subTest(name=name):
                self.assertEqual(self.client.get(reverse(name)).status_code, 200)
        self.assertEqual(self.client.get(reverse('sales_list')).status_code, 403)

    def test_expense_module_alone_does_not_open_accounting(self):
        self.login_with_modules(14)
        self.assertEqual(self.client.get(reverse('expense_list')).status_code, 200)
        self.assertEqual(self.client.get(reverse('bankaccount_list')).status_code, 403)

    def test_sidebar_shows_finance_menu_for_finance_module(self):
        self.login_with_modules(6)
        r = self.client.get(reverse('index_page'))
        self.assertContains(r, reverse('cashflow_list'))
        self.assertContains(r, reverse('expense_list'))


class ExpenseFormTests(TestCase):
    def setUp(self):
        from app.models.expense import ExpenseCategory
        from app.models.finance import PaymentMethod
        self.user = User.objects.create_superuser('ex', 'ex@example.com', 'pw')
        self.client.force_login(self.user)
        self.store = StoreLocation.objects.create(name='Main')
        self.fuel = ExpenseCategory.objects.create(name='Fuel')
        self.cash = PaymentMethod.objects.create(name='Cash')

    def data(self, **extra):
        return {'store': self.store.pk, 'category': self.fuel.pk, 'amount': '5000',
                'payment_method': self.cash.pk, 'description': 'Generator', 'user': 'ex', **extra}

    def test_add_creates_expense_and_its_cash_flow(self):
        from app.models.expense import Expense
        r = self.client.post(reverse('add_expense_page'), self.data())
        self.assertRedirects(r, reverse('expense_list'))
        e = Expense.objects.get()
        self.assertEqual(e.related_cashflow.amount, -5000)

    def test_invalid_add_shows_errors_instead_of_redirecting(self):
        from app.models.expense import Expense
        r = self.client.post(reverse('add_expense_page'), self.data(amount='0'))
        self.assertEqual(r.status_code, 200)
        self.assertContains(r, 'Amount must be greater than zero.')
        self.assertFalse(Expense.objects.exists())

    def test_edit_page_loads_and_saves(self):
        from app.models.expense import Expense
        self.client.post(reverse('add_expense_page'), self.data())
        e = Expense.objects.get()
        self.assertEqual(self.client.get(reverse('edit_expense_page', args=[e.pk])).status_code, 200)
        r = self.client.post(reverse('edit_expense_page', args=[e.pk]), self.data(amount='7000'))
        self.assertRedirects(r, reverse('expense_list'))
        e.refresh_from_db()
        self.assertEqual((e.amount, e.related_cashflow.amount), (7000, -7000))
        self.assertEqual(self.client.get(reverse('expense_detail_page', args=[e.pk])).status_code, 200)

    def test_delete_needs_post(self):
        from app.models.expense import Expense
        self.client.post(reverse('add_expense_page'), self.data())
        e = Expense.objects.get()
        self.assertEqual(self.client.get(reverse('delete_expense_page', args=[e.pk])).status_code, 405)
        self.assertTrue(Expense.objects.exists())
        self.client.post(reverse('delete_expense_page', args=[e.pk]))
        self.assertFalse(Expense.objects.exists())

    def test_form_does_not_offer_cash_flow_link(self):
        r = self.client.get(reverse('expense_list'))
        self.assertNotContains(r, 'name="related_cashflow"')
        self.assertContains(r, reverse('add_expense_page'))


class ProductsPagePerformanceTests(TestCase):
    """The products page must not do per-product queries or render a form per product."""

    def setUp(self):
        self.user = User.objects.create_superuser('pp', 'pp@example.com', 'pw')
        self.client.force_login(self.user)
        self.piece = UnitOfMeasure.objects.create(name='Piece', abbreviation='pc')
        self.store = StoreLocation.objects.create(name='Main')

    def make_products(self, n, start=0):
        for i in range(start, start + n):
            p = Product.objects.create(name=f'P{i}', sku=f'SKU{i}')
            ProductUnitPrice.objects.create(product=p, unit=self.piece, conversion_factor=1, price=100 + i)
            Inventory.objects.create(product=p, store=self.store, quantity_in_stock=10)

    def count_queries(self):
        from django.test.utils import CaptureQueriesContext
        from django.db import connection
        with CaptureQueriesContext(connection) as ctx:
            r = self.client.get(reverse('products_page'))
        self.assertEqual(r.status_code, 200)
        return len(ctx.captured_queries), r

    def test_query_count_does_not_grow_with_products(self):
        self.make_products(3)
        self.count_queries()                     # warm-up: session/settings caching
        few, _ = self.count_queries()
        self.make_products(30, start=3)
        many, r = self.count_queries()
        self.assertEqual(few, many)
        self.assertContains(r, 'id="edit-product-modal"', count=1)   # one shared edit modal

    def test_page_data_and_edit_still_work(self):
        self.make_products(1)
        p = Product.objects.get()
        _, r = self.count_queries()
        data = json.loads(r.context['products_json'])
        self.assertEqual((data[0]['total_physical_stock'], data[0]['default_price']), (10, 100))
        r = self.client.post(reverse('edit_product_page', args=[p.pk]),
                             {'name': 'Renamed', 'sku': p.sku, 'is_active': 'on'})
        p.refresh_from_db()
        self.assertEqual(p.name, 'Renamed')


class DashboardValueTests(TestCase):
    """Dashboard figures: paid not cash handed over, real order counts, profit after COGS."""

    setUp = SaleStockUnitConversionTests.setUp
    sale_post = SaleStockUnitConversionTests.sale_post
    line = SaleStockUnitConversionTests.line
    customer = SaleMoneyTests.customer
    record = SaleMoneyTests.record

    def test_payments_and_collection_rate_exclude_change(self):
        from app.selectors import transaction_selectors as ts
        # 2,000 sale, 1,500 paid, customer hands over 2,000 (500 change)
        self.record([self.line(self.carton, 2)], total=2000, paid=1500, received=2000, customer=self.customer())
        self.assertEqual(ts.get_total_payments_received(self.user), 1500)   # was 2000
        self.assertEqual(ts.get_todays_collection_rate(self.user), 75)      # was 100
        self.assertEqual(ts.get_todays_partially_paid_sales(self.user)['total_received'], 1500)

    def test_top_customers_count_sales_not_sum_ids(self):
        from app.selectors.customer_selectors import get_top_customers
        jane = self.customer()
        for _ in range(3):
            self.record([self.line(self.carton, 1)], total=1000, paid=1000, customer=jane)
        top = get_top_customers()[0]
        self.assertEqual(top.total_orders, 3)
        self.assertEqual(top.total_sales, 3000)

    def test_net_profit_deducts_cost_of_goods_and_expenses(self):
        from app.selectors.transaction_selectors import get_total_cogs, get_net_profit, get_total_revenue
        from app.models.expense import Expense
        order = PurchaseOrder.objects.create(supplier=Supplier.objects.create(name='Acme'), store=self.a,
                                             status='PENDING', recorded_by='s')
        PurchaseOrderItem.objects.create(order=order, product=self.p, unit=self.carton, quantity=1, unit_cost=600)
        self.record([self.line(self.carton, 2)], total=2000, paid=2000)   # 20 pieces at 60 each
        Expense.objects.create(store=self.a, amount=100, user='s')
        self.assertEqual(get_total_revenue(), 2000)
        self.assertEqual(get_total_cogs(), 1200)
        self.assertEqual(get_net_profit(), 700)

    def test_admin_dashboard_counts_everyones_sales(self):
        other = User.objects.create_user('o', 'o@example.com', 'pw')
        Sales.objects.create(store=self.a, recorded_by=other, total_amount=0, balance=0)
        Sales.objects.create(store=self.a, recorded_by=self.user, total_amount=0, balance=0)
        r = self.client.get('/')
        self.assertEqual(r.context['total_sale_orders'], 1)       # Sales dashboard: mine
        self.assertEqual(r.context['total_sale_orders_all'], 2)   # Admin dashboard: everyone


class DashboardChartTests(TestCase):
    """Dashboard charts and trend badges come from real data, not placeholders."""

    setUp = SaleStockUnitConversionTests.setUp

    def sale(self, day, amount, customer=None):
        s = Sales.objects.create(store=self.a, recorded_by=self.user, total_amount=amount, balance=0,
                                 amount_paid=amount, customer=customer)
        Sales.objects.filter(pk=s.pk).update(sale_date=day)   # sale_date is auto_now_add
        return s

    def test_month_to_date_change(self):
        from datetime import date
        from app.selectors.dashboard_selectors import get_month_to_date_changes
        self.sale(date(2026, 5, 10), 1000)
        self.sale(date(2026, 5, 25), 9999)      # after the 20th: not in the comparison window
        self.sale(date(2026, 6, 15), 1500)
        t = get_month_to_date_changes(today=date(2026, 6, 20))
        self.assertEqual(t['sales'], 50.0)
        self.assertIsNone(t['expenses'])        # nothing last month -> no badge

    def test_month_to_date_clamps_short_months(self):
        from datetime import date
        from app.selectors.dashboard_selectors import get_month_to_date_changes
        self.assertIn('01 Feb–28 Feb', get_month_to_date_changes(today=date(2026, 3, 31))['period'])

    def test_monthly_series_and_customer_split(self):
        from datetime import date
        from app.models.customers import Customer
        from app.selectors.dashboard_selectors import (
            get_sales_purchases_last_12_months, get_revenue_expenses_for_year,
            get_first_time_vs_returning_customers)
        old, new = Customer.objects.create(name='Old'), Customer.objects.create(name='New')
        self.sale(date(2026, 1, 5), 100, old)
        self.sale(date(2026, 6, 10), 200, old)
        self.sale(date(2026, 6, 12), 300, new)
        year = get_revenue_expenses_for_year(2026)
        self.assertEqual(year['revenue'][0], 100)
        self.assertEqual(year['revenue'][5], 500)
        self.assertEqual(year['total_revenue'], 600)
        last12 = get_sales_purchases_last_12_months(today=date(2026, 6, 30))
        self.assertEqual(last12['labels'][-1], 'Jun 2026')
        self.assertEqual(last12['total_sales'], 600)
        split = get_first_time_vs_returning_customers(30, today=date(2026, 6, 30))
        self.assertEqual((split['first_time'], split['returning']), (1, 1))

    def test_dashboard_has_no_placeholder_figures(self):
        html = self.client.get('/').content.decode()
        for fake in ['+22%', '-22%', '5.5K', '3.5K', '[5500, 3500]', '>2021<']:
            self.assertNotIn(fake, html)


class PriceLevelTests(TestCase):
    """Retail / Wholesale price levels on product unit prices and sale lines."""

    setUp = SaleStockUnitConversionTests.setUp          # Sugar: Piece 100 (CF 1), Carton 1000 (CF 10), stock 100 in Alpha
    sale_post = SaleStockUnitConversionTests.sale_post
    line = SaleStockUnitConversionTests.line

    def wholesale_carton(self, price=900, cf=10):
        return ProductUnitPrice.objects.create(product=self.p, unit=self.carton, conversion_factor=cf,
                                               price=price, price_level='WHOLESALE')

    def test_defaults_to_retail_and_one_row_per_level(self):
        from django.db import IntegrityError, transaction
        self.assertEqual(ProductUnitPrice.objects.get(product=self.p, unit=self.carton).price_level, 'RETAIL')
        self.wholesale_carton()
        with self.assertRaises(IntegrityError), transaction.atomic():
            self.wholesale_carton(price=800)

    def test_levels_must_share_conversion_factor(self):
        from django.core.exceptions import ValidationError
        from app.forms.product_forms import ProductUnitPriceForm
        with self.assertRaises(ValidationError):
            self.wholesale_carton(cf=12)
        form = ProductUnitPriceForm({'product': self.p.pk, 'unit': self.carton.pk, 'conversion_factor': 12,
                                     'price': 900, 'price_level': 'WHOLESALE'})
        self.assertFalse(form.is_valid())
        self.assertIn('conversion_factor', form.errors)

    def test_lookups_use_retail_unless_asked(self):
        from app.utils.utils import convert_to_base_units
        self.wholesale_carton()
        self.assertEqual(ProductUnitPrice.for_unit(self.p, self.carton).price, 1000)
        self.assertEqual(ProductUnitPrice.for_unit(self.p, self.carton, 'WHOLESALE').price, 900)
        self.assertEqual(ProductUnitPrice.for_unit(self.p, self.piece, 'WHOLESALE').price, 100)  # falls back to Retail
        self.assertEqual(convert_to_base_units(self.p, self.carton, 3), 30)
        self.assertEqual(self.p.unit_prices.filter(conversion_factor=10).first().price_level, 'RETAIL')

    def test_transfer_from_request_and_unit_lists(self):
        from app.models.transactions import TransferRequestItem
        self.wholesale_carton()
        tr = TransferRequest.objects.create(requested_by=self.user, from_store=self.a, to_store=self.b, status='approved')
        TransferRequestItem.objects.create(transfer_request=tr, product=self.p, quantity=2, units=self.carton)
        r = self.client.post(reverse('create_transfer_from_request', args=[tr.pk]), HTTP_X_REQUESTED_WITH='XMLHttpRequest')
        self.assertEqual(r.status_code, 200, r.content)
        self.assertEqual(StockTransferItem.objects.get(stock_transfer__transfer_request=tr).base_quantity, 20)
        units = self.client.get(reverse('product_units', args=[self.p.pk])).json()['units']
        self.assertEqual([u['unit_name'] for u in units], ['Piece', 'Carton'])     # purchases/transfers: once each
        sale_units = self.client.get(reverse('product_stock_info', args=[self.p.pk]), {'store_id': self.a.pk}).json()['unit_prices']
        self.assertEqual([u['label'] for u in sale_units], ['Piece', 'Carton - Retail', 'Carton - Wholesale'])

    def test_sale_at_wholesale_records_the_level(self):
        self.wholesale_carton()
        r = self.client.post(reverse('record_sale'), self.sale_post(
            [self.line(self.carton, 2, sale_price=900, price_level='WHOLESALE')], 1800))
        self.assertEqual(r.status_code, 302)
        item = SalesItem.objects.latest('id')
        self.assertEqual((item.price_level, item.sale_price, item.base_quantity), ('WHOLESALE', 900, 20))

    def test_retail_line_cannot_use_the_wholesale_price(self):
        self.wholesale_carton()
        n = Sales.objects.count()
        self.client.post(reverse('record_sale'), self.sale_post(
            [self.line(self.carton, 2, sale_price=900, price_level='RETAIL')], 1800))
        self.assertEqual(Sales.objects.count(), n)        # below the Retail floor of 1000

    def test_sale_without_level_is_retail(self):
        self.client.post(reverse('record_sale'), self.sale_post([self.line(self.carton, 1)], 1000))
        self.assertEqual(SalesItem.objects.latest('id').price_level, 'RETAIL')

    def test_bulk_upload_with_price_level(self):
        from django.core.files.uploadedfile import SimpleUploadedFile
        self.p.sku = 'SUG'; self.p.save()
        csv_file = SimpleUploadedFile('p.csv', b'product_sku,unit,conversion_factor,price,price_level\n'
                                               b'SUG,Carton,10,1100,Retail\nSUG,Carton,10,950,Wholesale\n')
        self.client.post(reverse('bulk_add_product_unit_prices'), {'csv_file': csv_file})
        rows = dict(ProductUnitPrice.objects.filter(product=self.p, unit=self.carton).values_list('price_level', 'price'))
        self.assertEqual(rows, {'RETAIL': 1100, 'WHOLESALE': 950})

    def test_edit_unit_price_keeps_level(self):
        w = self.wholesale_carton()
        self.client.post(reverse('edit_product_unit_price_page', args=[w.pk]),
                         {'unit': self.carton.pk, 'price': 850, 'conversion_factor': 10, 'price_level': 'WHOLESALE'})
        w.refresh_from_db()
        self.assertEqual((w.price, w.price_level), (850, 'WHOLESALE'))


class SalesAndStoresDashboardTests(TestCase):
    """Sales / Stores dashboard values that used to be missing (always 0 / empty)."""

    setUp = SaleStockUnitConversionTests.setUp      # Sugar, stock 100 in Alpha, user 's'

    def sale(self, day, total, paid, customer=None, user=None):
        s = Sales.objects.create(store=self.a, recorded_by=user or self.user, total_amount=total,
                                 amount_paid=paid, balance=total - paid, customer=customer)
        Sales.objects.filter(pk=s.pk).update(sale_date=day)
        return s

    def test_sales_figures(self):
        from datetime import date
        from app.models.customers import Customer
        from app.selectors.dashboard_selectors import get_sales_dashboard_figures
        jane, joe = Customer.objects.create(name='Jane', phone='0700'), Customer.objects.create(name='Joe')
        today = date(2026, 6, 20)
        self.sale(today, 1000, 1000)                       # fully paid
        self.sale(today, 2000, 500, jane)                  # credit
        self.sale(today, 3000, 0, joe)                     # unpaid
        self.sale(date(2026, 6, 2), 4000, 4000)            # this month, not this week
        self.sale(date(2026, 4, 1), 5000, 1000, jane)      # 80 days old, overdue
        other = User.objects.create_user('o', 'o@example.com', 'pw')
        self.sale(today, 9999, 0, joe, user=other)         # someone else's: excluded
        f = get_sales_dashboard_figures(self.user, today=today)
        self.assertEqual(f['total_outstanding_balances'], 1500 + 3000 + 4000)
        self.assertEqual((f['todays_credit_sales'], f['today_credit_count']), (4500, 2))
        self.assertEqual(f['todays_unpaid_sales'], {'count': 1, 'total_amount': 3000})
        self.assertEqual((f['weekly_sales'], f['weekly_payments']), (6000, 1500))
        self.assertEqual((f['monthly_sales'], f['monthly_payments']), (10000, 5500))
        self.assertEqual(f['collection_target_percentage'], 55.0)
        self.assertEqual(f['payment_efficiency'], 50.0)       # 2 of 4 June sales fully paid
        self.assertEqual(f['customers_with_balance'], 2)
        self.assertEqual(f['top_outstanding_customers'][0], {'name': 'Jane', 'phone': '0700', 'balance': 5500})
        self.assertEqual(f['overdue_payments'], [{'name': 'Jane', 'balance': 4000}])
        self.assertEqual(f['total_overdue_amount'], 4000)
        self.assertEqual(f['average_days_outstanding'], round((0 + 0 + 80) / 3))

    def test_stores_figures(self):
        from datetime import date
        from django.utils import timezone
        from app.selectors.dashboard_selectors import get_stores_dashboard_figures, get_inventory_value
        today = timezone.localdate()
        s = self.sale(today, 2000, 2000)
        SalesItem.objects.create(order=s, product=self.p, unit=self.carton, quantity=2, sale_price=1000)
        order = PurchaseOrder.objects.create(supplier=Supplier.objects.create(name='Acme'), store=self.a,
                                             status='PENDING', recorded_by='s')
        PurchaseOrderItem.objects.create(order=order, product=self.p, unit=self.carton, quantity=1, unit_cost=600)
        TransferRequest.objects.create(requested_by=self.user, from_store=self.a, to_store=self.b)
        f = get_stores_dashboard_figures(self.user)
        self.assertEqual((f['today_sales'], f['sales_count_today'], f['stock_sold_today']), (2000, 1, 20))
        self.assertEqual(f['top_moving_products'], [{'product__name': 'Sugar', 'total_sold': 20}])
        stock = Inventory.objects.get(product=self.p, store=self.a).quantity_in_stock
        self.assertEqual(get_inventory_value(), stock * 60)          # 600 per carton of 10
        self.assertEqual(f['daily_customers'], 1)
        self.assertEqual([r.pk for r in f['my_transfer_requests']], [TransferRequest.objects.get().pk])
        self.assertIn('Transfer requests', [a['title'] for a in f['critical_alerts']])

    def test_dashboard_lists_show_names_and_dates(self):
        from app.models.customers import Customer
        Inventory.objects.filter(product=self.p).update(quantity_in_stock=1, reorder_level=10)
        Sales.objects.create(store=self.a, recorded_by=self.user, total_amount=500, amount_paid=500,
                             customer=Customer.objects.create(name='Jane Buyer'))
        html = self.client.get('/').content.decode()
        self.assertNotIn('ID : #<', html.replace(' ', ' '))
        self.assertIn('Jane Buyer', html)              # recent sales: customer name, not "Walk-in"
        self.assertIn('Sugar', html)                   # low stock / top selling product names


class InventoryBatchSyncTests(TestCase):
    """Batch remaining quantities must add up to stock for every product/store."""

    setUp = SaleStockUnitConversionTests.setUp      # Sugar: 100 in stock + one 100-unit batch in Alpha

    def batches(self, store=None):
        from django.db.models import Sum
        return InventoryBatch.objects.filter(product=self.p, store=store or self.a).aggregate(
            q=Sum('remaining_quantity'))['q'] or 0

    def stock(self, store=None):
        inv = Inventory.objects.filter(product=self.p, store=store or self.a).first()
        return inv.quantity_in_stock if inv else 0

    def test_sale_draws_down_expired_batches(self):
        from datetime import date, timedelta
        InventoryBatch.objects.update(expiry_date=date.today() - timedelta(days=1))
        s = Sales.objects.create(store=self.a, recorded_by=self.user, total_amount=500, amount_paid=500)
        SalesItem.objects.create(order=s, product=self.p, unit=self.piece, quantity=5, sale_price=100)
        self.assertEqual((self.stock(), self.batches()), (95, 95))

    def test_adjustment_without_cost_adds_batch(self):
        InventoryBatch.objects.update(unit_cost=70)
        adj = StockAdjustment.objects.create(store=self.a, product=self.p, unit=self.piece, quantity_change=12,
                                             created_by=self.user)
        adj.apply()
        self.assertEqual((self.stock(), self.batches()), (112, 112))
        self.assertEqual(InventoryBatch.objects.order_by('-id').first().unit_cost, 70)   # latest known cost

    def test_opening_stock_from_product_page_adds_batch(self):
        self.client.post('/inventory/', {'product': self.p.pk, 'store': self.b.pk, 'quantity_in_stock': 30,
                                         'reorder_level': 5})
        self.assertEqual((self.stock(self.b), self.batches(self.b)), (30, 30))

    def test_reconcile_command(self):
        from io import StringIO
        from django.core.management import call_command
        # Alpha: two leftover copies of the batch (stock 100, batches 300); the newest is kept
        old1 = InventoryBatch.objects.get()
        old2 = InventoryBatch.objects.create(product=self.p, store=self.a, quantity=100, remaining_quantity=100, unit_cost=50)
        newest = InventoryBatch.objects.create(product=self.p, store=self.a, quantity=100, remaining_quantity=100, unit_cost=55)
        # Beta: stock with no batch
        Inventory.objects.create(product=self.p, store=self.b, quantity_in_stock=8)

        call_command('reconcile_inventory_batches', '--dry-run', stdout=StringIO())
        self.assertEqual(self.batches(), 300)                         # dry run changes nothing

        out = StringIO()
        call_command('reconcile_inventory_batches', stdout=out)
        self.assertEqual((self.batches(), self.batches(self.b)), (100, 8))
        self.assertEqual([b.remaining_quantity for b in (old1, old2, newest) if not b.refresh_from_db()], [0, 0, 100])
        self.assertEqual(InventoryBatch.objects.get(store=self.b).unit_cost, 55)
        self.assertIn('Adjusted 2 of 2', out.getvalue())

        out = StringIO()
        call_command('reconcile_inventory_batches', stdout=out)
        self.assertIn('Adjusted 0 of 2', out.getvalue())             # idempotent


class ProductDetailsPageTests(TestCase):
    """Product details page: readable history, filters, unit-price delete, tab redirects."""

    def setUp(self):
        self.user = User.objects.create_superuser('pd', 'pd@example.com', 'pw')
        self.client.force_login(self.user)
        self.piece = UnitOfMeasure.objects.create(name='Piece', abbreviation='pc')
        self.carton = UnitOfMeasure.objects.create(name='Carton', abbreviation='ctn')
        self.p = Product.objects.create(name='Sugar')
        self.base = ProductUnitPrice.objects.create(product=self.p, unit=self.piece, conversion_factor=1, price=100)
        self.big = ProductUnitPrice.objects.create(product=self.p, unit=self.carton, conversion_factor=10, price=900)
        self.a = StoreLocation.objects.create(name='Alpha')
        self.b = StoreLocation.objects.create(name='Beta')
        Inventory.objects.create(product=self.p, store=self.a, quantity_in_stock=100)
        InventoryBatch.objects.create(product=self.p, store=self.a, quantity=100, remaining_quantity=100, unit_cost=50)
        self.url = reverse('product_details_page', args=[self.p.pk])

    def test_history_labels_sale_with_receipt_link(self):
        sale = Sales.objects.create(store=self.a, recorded_by=self.user, total_amount=900, balance=900)
        SalesItem.objects.create(order=sale, product=self.p, unit=self.carton, quantity=1, sale_price=900)
        r = self.client.get(self.url)
        self.assertEqual(r.status_code, 200)
        movements = r.context['stock_movements']
        sale_row = next(m for m in movements if m.transaction_id == sale.pk and m.quantity < 0)
        self.assertEqual(sale_row.label, 'Sale')
        self.assertEqual(sale_row.reference, sale.receipt_no)
        self.assertEqual(sale_row.reference_url, reverse('sales_detail', args=[sale.pk]))
        self.assertEqual(movements[0].pk, max(m.pk for m in movements))  # newest first
        self.assertEqual(r.context['base_unit'], self.piece)
        self.assertEqual(r.context['total_physical_stock'], 90)

    def test_history_store_filter_keeps_selection(self):
        r = self.client.get(self.url, {'store': self.b.pk})
        self.assertEqual(r.context['selected_store'], self.b)
        self.assertEqual(r.context['stock_movements'], [])
        self.assertContains(r, f'<option value="{self.b.pk}" selected>')

    def test_bad_date_filter_is_ignored(self):
        self.assertEqual(self.client.get(self.url, {'date_from': 'nope'}).status_code, 200)

    def test_delete_unit_price(self):
        r = self.client.post(reverse('delete_product_unit_price_page', args=[self.big.pk]))
        self.assertRedirects(r, self.url + '#prices', fetch_redirect_response=False)
        self.assertFalse(ProductUnitPrice.objects.filter(pk=self.big.pk).exists())

    def test_cannot_delete_base_unit_while_other_units_use_it(self):
        self.client.post(reverse('delete_product_unit_price_page', args=[self.base.pk]))
        self.assertTrue(ProductUnitPrice.objects.filter(pk=self.base.pk).exists())

    def test_delete_unit_price_needs_post(self):
        r = self.client.get(reverse('delete_product_unit_price_page', args=[self.big.pk]))
        self.assertEqual(r.status_code, 405)

    def test_add_inventory_returns_to_inventory_tab(self):
        r = self.client.post(reverse('add_inventory_page'), {
            'product': self.p.pk, 'store': self.b.pk, 'quantity_in_stock': 5, 'reorder_level': 1})
        self.assertRedirects(r, self.url + '#inventory', fetch_redirect_response=False)
        self.assertEqual(Inventory.objects.get(product=self.p, store=self.b).quantity_in_stock, 5)

    def test_add_inventory_only_offers_stores_without_this_product(self):
        stores = list(self.client.get(self.url).context['inventory_form'].fields['store'].queryset)
        self.assertEqual(stores, [self.b])


class ProductStockChartTests(TestCase):
    """Stock level / in-vs-out chart data on the product details page."""

    def setUp(self):
        from datetime import timedelta
        from django.utils import timezone
        self.piece = UnitOfMeasure.objects.create(name='Piece', abbreviation='pc')
        self.p = Product.objects.create(name='Salt')
        ProductUnitPrice.objects.create(product=self.p, unit=self.piece, conversion_factor=1, price=10)
        self.a = StoreLocation.objects.create(name='Alpha')
        self.b = StoreLocation.objects.create(name='Beta')
        now = timezone.now()

        def move(store, kind, qty, balance, days_ago, note=''):
            m = StockMovement.objects.create(product=self.p, store=store, transaction_type=kind, quantity=qty,
                                             units_in_stock=balance, note=note, user='t')
            StockMovement.objects.filter(pk=m.pk).update(timestamp=now - timedelta(days=days_ago))

        move(self.a, 'IN', 50, 50, 20, 'Purchase Order')
        move(self.b, 'IN', 30, 30, 15, 'Purchase Order')
        move(self.a, 'stock_transfer_out', -10, 40, 10)
        move(self.b, 'stock_transfer_in', 10, 40, 10)
        move(self.a, 'OUT', -5, 35, 5, 'Sale')

    def test_all_stores_level_carries_each_store_forward(self):
        from app.services.stock_movements import stock_chart_data
        data = stock_chart_data(self.p)
        self.assertEqual([p['y'] for p in data['level']], [50, 80, 70, 80, 75, 75])

    def test_all_stores_flow_leaves_out_transfers_between_stores(self):
        from app.services.stock_movements import stock_chart_data
        flow = stock_chart_data(self.p)['flow']
        self.assertEqual(flow['bucket'], 'week')
        self.assertEqual(sum(flow['stock_in']), 80)
        self.assertEqual(sum(flow['stock_out']), -5)

    def test_one_store_counts_its_transfers_and_has_reorder_level(self):
        from app.services.stock_movements import stock_chart_data
        Inventory.objects.create(product=self.p, store=self.a, quantity_in_stock=35, reorder_level=12)
        data = stock_chart_data(self.p, store=self.a)
        self.assertEqual(data['level'][-1]['y'], 35)
        self.assertEqual(sum(data['flow']['stock_out']), -15)
        self.assertEqual(data['reorder_level'], 12)

    def test_date_range_starts_from_the_balance_at_that_moment(self):
        from datetime import timedelta
        from django.utils import timezone
        from app.services.stock_movements import stock_chart_data
        start = timezone.localdate() - timedelta(days=12)
        data = stock_chart_data(self.p, date_from=start, date_to=timezone.localdate())
        self.assertEqual(data['level'][0]['y'], 80)  # both purchases happened before the range
        self.assertEqual(sum(data['flow']['stock_in']), 0)


class DailyCashSummaryTests(TestCase):
    """Close the day: cash only, admins only, balances carried forward."""

    def setUp(self):
        from datetime import timedelta
        from django.utils import timezone
        from app.models.finance import PaymentMethod
        from app.models.customers import Customer
        self.admin = User.objects.create_superuser('boss', 'b@example.com', 'pw')
        self.clerk = User.objects.create_user('clerk', 'c@example.com', 'pw')
        self.cash = PaymentMethod.objects.create(name='Cash')
        self.momo = PaymentMethod.objects.create(name='Mobile Money')
        self.store = StoreLocation.objects.create(name='Alpha')
        self.other = StoreLocation.objects.create(name='Beta')
        self.customer = Customer.objects.create(name='Jane')
        self.today = timezone.localdate()
        self.yesterday = self.today - timedelta(days=1)

    def sale(self, paid, method, total=None, store=None, customer=None):
        return Sales.objects.create(store=store or self.store, recorded_by=self.admin, payment_method=method,
                                    total_amount=total if total is not None else paid, amount_paid=paid,
                                    balance=(total or paid) - paid, customer=customer)

    def test_counts_cash_only(self):
        from app.services.daily_cash import compute_day
        from app.models.expense import Expense
        self.sale(1000, self.cash)
        self.sale(5000, self.momo)                    # not cash
        self.sale(300, self.cash, total=2000)         # credit sale: only what was paid
        self.sale(700, self.cash, store=self.other)   # other store
        Expense.objects.create(store=self.store, amount=200, user='boss', payment_method=self.cash)
        Expense.objects.create(store=self.store, amount=900, user='boss', payment_method=self.momo)
        figures = compute_day(self.store, self.today)
        self.assertEqual((figures.cash_sales, figures.expenses), (1300, 200))
        self.assertEqual(figures.expected, 1100)

    def test_later_cash_payment_counts_for_the_store_of_the_sale(self):
        from app.services.daily_cash import compute_day
        from app.models.customers import Payment, PaymentAllocation
        credit = self.sale(0, self.cash, total=4000, customer=self.customer)
        payment = Payment.objects.create(customer=self.customer, amount=1500, payment_method=self.cash)
        PaymentAllocation.objects.create(payment=payment, sale=credit, amount=1500)
        lone = Payment.objects.create(customer=self.customer, amount=999, payment_method=self.cash)
        figures = compute_day(self.store, self.today)
        self.assertEqual(figures.customer_payments, 1500)
        self.assertEqual(figures.unassigned_payments, [lone])
        self.assertEqual(compute_day(self.other, self.today).customer_payments, 0)

    def test_cancelled_cash_sale_is_refunded(self):
        from django.utils import timezone
        from app.services.daily_cash import compute_day
        sale = self.sale(800, self.cash)
        ok, msg = sale.cancel_sale(self.admin, 'test')
        self.assertTrue(ok, msg)
        figures = compute_day(self.store, self.today)
        self.assertEqual((figures.cash_sales, figures.refunds, figures.expected), (800, 800, 0))

    def test_opening_is_latest_earlier_closing_and_later_days_follow(self):
        from datetime import timedelta
        from app.models.finance import DailyCashSummary
        from app.services.daily_cash import close_day
        three_days_ago = self.today - timedelta(days=3)
        close_day(self.store, three_days_ago, user=self.admin, counted=5000)
        later, _ = close_day(self.store, self.yesterday)          # skips a day: still opens at 5000
        self.assertEqual(later.opening_balance, 5000)
        close_day(self.store, three_days_ago, user=self.admin, counted=6000)  # recount the earlier day
        later.refresh_from_db()
        self.assertEqual((later.opening_balance, later.closing_balance), (6000, 6000))
        self.assertEqual(DailyCashSummary.objects.count(), 2)

    def test_counted_cash_gives_discrepancy(self):
        from app.services.daily_cash import close_day
        self.sale(1000, self.cash)
        summary, _ = close_day(self.store, self.today, user=self.admin, counted=900)
        self.assertTrue(summary.cash_counted)
        self.assertEqual((summary.calculated_balance, summary.closing_balance, summary.discrepancy), (1000, 900, -100))

    def post_close(self, user=None, **data):
        if user:
            self.client.force_login(user)
        payload = {'store_id': self.store.pk, 'date': self.today.isoformat(), 'counted_cash': '0'}
        payload.update(data)
        return self.client.post(reverse('close_day'), payload)

    def test_logged_out_user_cannot_close(self):
        from app.models.finance import DailyCashSummary
        r = self.post_close()
        self.assertEqual(r.status_code, 302)
        self.assertFalse(DailyCashSummary.objects.exists())

    def test_only_admins_can_close(self):
        from app.models.finance import DailyCashSummary
        from app.services.daily_cash import is_admin_user
        self.assertFalse(is_admin_user(self.clerk))
        r = self.post_close(self.clerk)
        self.assertIn(r.status_code, (403,))
        self.assertFalse(DailyCashSummary.objects.exists())

    def test_admin_role_counts_as_admin(self):
        from app.models.human_resource import Role, UserProfile
        from app.services.daily_cash import is_admin_user
        role = Role.objects.create(name='Admin', is_superuser=True)
        profile, _ = UserProfile.objects.get_or_create(user=self.clerk)
        profile.roles.add(role)
        self.clerk.refresh_from_db()
        self.assertTrue(is_admin_user(self.clerk))

    def test_future_date_and_bad_count_are_refused(self):
        from datetime import timedelta
        r = self.post_close(self.admin, date=(self.today + timedelta(days=1)).isoformat())
        self.assertEqual(r.status_code, 400)
        r = self.post_close(self.admin, counted_cash='')
        self.assertEqual(r.status_code, 400)

    def test_reclosing_a_counted_day_needs_confirmation(self):
        from app.models.finance import DailyCashSummary
        self.assertEqual(self.post_close(self.admin, counted_cash='500').json()['summary']['counted'], 500)
        r = self.post_close(counted_cash='700')
        self.assertEqual(r.status_code, 409)
        self.assertTrue(r.json()['needs_confirmation'])
        self.assertEqual(DailyCashSummary.objects.get().closing_balance, 500)
        r = self.post_close(counted_cash='700', confirm_overwrite='1')
        self.assertEqual(r.json()['summary']['counted'], 700)

    def test_daily_cash_page_is_admin_only(self):
        self.client.force_login(self.clerk)
        self.assertEqual(self.client.get(reverse('daily_cash_list')).status_code, 403)
        self.client.force_login(self.admin)
        self.assertEqual(self.client.get(reverse('daily_cash_list')).status_code, 200)

    def test_nightly_command_summarises_yesterday_and_keeps_counted_days(self):
        from io import StringIO
        from django.core.management import call_command
        from app.models.finance import DailyCashSummary
        from app.services.daily_cash import close_day
        close_day(self.other, self.yesterday, user=self.admin, counted=1234)
        call_command('generate_daily_cash_summaries', stdout=StringIO())
        auto = DailyCashSummary.objects.get(store=self.store, date=self.yesterday)
        self.assertFalse(auto.cash_counted)
        self.assertEqual(DailyCashSummary.objects.get(store=self.other).closing_balance, 1234)


class CashFlowTests(DailyCashSummaryTests.__base__):
    """Cash flow = money actually received / paid (app/services/cash_flows.py)."""

    setUp = DailyCashSummaryTests.setUp
    sale = DailyCashSummaryTests.sale

    def entries(self, source=None):
        from app.models.finance import CashFlow
        qs = CashFlow.objects.all()
        if source:
            qs = qs.filter(source=source)
        return sorted((e.store.name if e.store else None, e.payment_method.name if e.payment_method else None,
                       int(e.amount)) for e in qs)

    def test_credit_sale_counts_what_was_paid_then_later_payment(self):
        from app.services.customer_transactions import allocate_bulk_payment_to_sales
        credit = self.sale(400, self.cash, total=1000, customer=self.customer)
        self.assertEqual(self.entries('sale'), [('Alpha', 'Cash', 400)])
        allocate_bulk_payment_to_sales(self.customer, 600, self.momo)
        credit.refresh_from_db()
        self.assertEqual(credit.amount_paid, 1000)
        self.assertEqual(self.entries('sale'), [('Alpha', 'Cash', 400)])        # still what was paid at the sale
        self.assertEqual(self.entries('payment'), [('Alpha', 'Mobile Money', 600)])

    def test_payment_split_over_stores_and_unallocated_payment_has_no_store(self):
        from app.models.customers import Payment, PaymentAllocation
        a = self.sale(0, self.cash, total=500, customer=self.customer)
        b = self.sale(0, self.cash, total=300, store=self.other, customer=self.customer)
        p = Payment.objects.create(customer=self.customer, amount=900, payment_method=self.cash)
        PaymentAllocation.objects.create(payment=p, sale=a, amount=500)
        PaymentAllocation.objects.create(payment=p, sale=b, amount=300)
        # The unallocated 100 goes with the store that got most of it
        self.assertEqual(self.entries('payment'), [('Alpha', 'Cash', 600), ('Beta', 'Cash', 300)])
        p.delete()
        lone = Payment.objects.create(customer=self.customer, amount=70, payment_method=self.cash)
        self.assertEqual(self.entries('payment'), [(None, 'Cash', 70)])
        lone.delete()
        self.assertEqual(self.entries('payment'), [])

    def test_sale_payment_is_not_counted_twice(self):
        from app.models.customers import Payment
        sale = self.sale(800, self.cash, customer=self.customer)
        Payment.objects.create(customer=self.customer, amount=800, payment_method=self.cash,
                               reference=sale.receipt_no)
        self.assertEqual(self.entries(), [('Alpha', 'Cash', 800)])

    def test_cancelled_sale_refunds_what_was_paid_and_deleting_removes_entries(self):
        sale = self.sale(300, self.cash, total=1000)
        sale.cancel_sale(self.admin, 'wrong item')
        self.assertEqual(self.entries(), [('Alpha', 'Cash', -300), ('Alpha', 'Cash', 300)])
        sale.delete()
        self.assertEqual(self.entries(), [])

    def test_purchase_order_counts_what_was_paid(self):
        from app.models.suppliers import Supplier
        from app.models.transactions import PurchaseOrder
        from app.services.daily_cash import compute_day
        supplier = Supplier.objects.create(name='Acme')
        po = PurchaseOrder.objects.create(supplier=supplier, store=self.store, status='PENDING',
                                          recorded_by='boss', total_cost=5000)
        self.assertEqual(self.entries('purchase'), [])                        # nothing paid yet
        po.amount_paid, po.payment_method = 2000, self.cash
        po.save()
        self.assertEqual(self.entries('purchase'), [('Alpha', 'Cash', -2000)])
        self.assertEqual(compute_day(self.store, self.today).purchases, 2000)
        po.delete()
        self.assertEqual(self.entries('purchase'), [])

    def test_purchase_order_form_needs_a_method_when_something_was_paid(self):
        from app.forms.transaction_forms import PurchaseOrderForm
        from app.models.suppliers import Supplier
        supplier = Supplier.objects.create(name='Acme')
        data = {'supplier': supplier.pk, 'store': self.store.pk, 'status': 'PENDING', 'total_cost': '0',
                'amount_paid': '1000'}
        form = PurchaseOrderForm(data)
        self.assertFalse(form.is_valid())
        self.assertIn('payment_method', form.errors)
        form = PurchaseOrderForm(dict(data, amount_paid=''))
        self.assertTrue(form.is_valid(), form.errors)
        self.assertEqual(form.cleaned_data['amount_paid'], 0)

    def test_bank_deposit_from_till_moves_cash_to_bank(self):
        from app.models.finance import BankAccount, BankTransaction, PaymentMethod
        from app.services.daily_cash import compute_day
        PaymentMethod.objects.create(name='Bank')
        account = BankAccount.objects.create(name='Main', account_number='1', bank_name='DFCU')
        BankTransaction.objects.create(bank_account=account, store=self.store, amount=3000,
                                       transaction_type='DEPOSIT', money_source='TILL', user='boss')
        self.assertEqual(self.entries('bank'), [('Alpha', 'Bank', 3000), ('Alpha', 'Cash', -3000)])
        self.assertEqual(compute_day(self.store, self.today).to_bank, 3000)
        BankTransaction.objects.create(bank_account=account, store=self.store, amount=500,
                                       transaction_type='DEPOSIT', money_source='EXTERNAL', user='boss')
        self.assertEqual(compute_day(self.store, self.today).expected, -3000)  # new money doesn't touch the till

    def test_bank_form_asks_where_deposit_money_came_from(self):
        from app.forms.finance_forms import BankTransactionForm
        from app.models.finance import BankAccount
        account = BankAccount.objects.create(name='Main', account_number='1', bank_name='DFCU')
        data = {'bank_account': account.pk, 'store': self.store.pk, 'amount': '100',
                'transaction_type': 'DEPOSIT', 'user': 'boss'}
        form = BankTransactionForm(data)
        self.assertFalse(form.is_valid())
        self.assertIn('money_source', form.errors)
        self.assertTrue(BankTransactionForm(dict(data, money_source='TILL')).is_valid())
        charge = BankTransactionForm(dict(data, transaction_type='CHARGE'))
        self.assertTrue(charge.is_valid(), charge.errors)
        self.assertEqual(charge.cleaned_data['money_source'], 'EXTERNAL')

    def test_expense_entry_follows_edits(self):
        from app.models.expense import Expense
        e = Expense.objects.create(store=self.store, amount=200, user='boss', payment_method=self.cash)
        e.refresh_from_db()
        self.assertIsNotNone(e.related_cashflow)
        e.amount = 250
        e.save()
        self.assertEqual(self.entries('expense'), [('Alpha', 'Cash', -250)])

    def test_cash_flow_page(self):
        self.sale(400, self.cash, total=1000)
        self.client.force_login(self.admin)
        r = self.client.get(reverse('cashflow_list'), {'payment_method': self.cash.pk})
        self.assertEqual(r.status_code, 200)
        self.assertEqual((r.context['money_in'], r.context['money_out']), (400, 0))


class PaymentStoreTests(DailyCashSummaryTests.__base__):
    """A customer payment is counted in the store that received it."""

    setUp = DailyCashSummaryTests.setUp
    sale = DailyCashSummaryTests.sale

    def post_payment(self, **data):
        self.client.force_login(self.admin)
        return self.client.post(reverse('customer_add_payment', args=[self.customer.pk]),
                                dict({'customer': self.customer.pk, 'payment_method': self.cash.pk}, **data))

    def test_payment_counts_in_receiving_store_even_when_paying_another_stores_sale(self):
        from app.services.daily_cash import compute_day
        self.sale(0, self.cash, total=500, store=self.other, customer=self.customer)
        self.post_payment(amount='500', store=self.store.pk)
        self.assertEqual(compute_day(self.store, self.today).customer_payments, 500)
        self.assertEqual(compute_day(self.other, self.today).customer_payments, 0)

    def test_advance_payment_with_store_is_not_unassigned(self):
        from app.services.daily_cash import compute_day
        self.post_payment(amount='65000', store=self.store.pk)
        figures = compute_day(self.store, self.today)
        self.assertEqual((figures.customer_payments, figures.unassigned_payments), (65000, []))

    def test_store_is_required_and_preselected(self):
        from app.models.customers import Payment
        self.post_payment(amount='100')
        self.assertFalse(Payment.objects.exists())
        self.sale(0, self.cash, total=500, store=self.other, customer=self.customer)
        r = self.client.get(reverse('customer_detail', args=[self.customer.pk]))
        self.assertEqual(r.context['payment_form'].initial['store'], self.other.pk)


class ExpensePageTests(DailyCashSummaryTests.__base__):
    """Expense list, add/edit and the category page."""

    setUp = DailyCashSummaryTests.setUp

    def login(self):
        self.client.force_login(self.admin)

    def test_list_filters_by_date_without_a_store(self):
        from datetime import timedelta
        from app.models.expense import Expense
        Expense.objects.create(store=self.store, amount=100, user='x', payment_method=self.cash,
                               date=self.today - timedelta(days=10))
        Expense.objects.create(store=self.other, amount=200, user='x', payment_method=self.cash)
        self.login()
        r = self.client.get(reverse('expense_list'), {'start_date': self.yesterday.isoformat()})
        self.assertEqual([int(e.amount) for e in r.context['expenses']], [200])
        self.assertEqual(r.context['total_expenses'], 200)

    def test_add_records_user_and_backdated_day_counts_in_that_days_cash(self):
        from app.models.expense import Expense
        from app.services.daily_cash import compute_day
        self.login()
        data = {'store': self.store.pk, 'amount': '500', 'payment_method': self.cash.pk,
                'date': self.yesterday.isoformat()}
        self.client.post(reverse('add_expense_page'), data)
        e = Expense.objects.get()
        self.assertEqual((e.user, e.date), ('boss', self.yesterday))
        self.assertEqual(compute_day(self.store, self.yesterday).expenses, 500)
        from datetime import timedelta
        r = self.client.post(reverse('add_expense_page'), dict(data, date=(self.today + timedelta(days=1)).isoformat()))
        self.assertIn('date', r.context['form'].errors)
        self.assertEqual(Expense.objects.count(), 1)

    def test_category_add_edit_delete(self):
        from app.models.expense import Expense, ExpenseCategory
        self.login()
        self.client.post(reverse('add_expense_category_page'), {'name': 'Rent'})
        cat = ExpenseCategory.objects.get(name='Rent')
        r = self.client.post(reverse('edit_expense_category_page', args=[cat.pk]), {'name': 'Shop rent'})
        self.assertRedirects(r, reverse('expensecategory_list'))
        e = Expense.objects.create(store=self.store, amount=1, user='x', category_id=cat.pk)
        self.assertEqual(self.client.get(reverse('delete_expensecategory_page', args=[cat.pk])).status_code, 405)
        self.client.post(reverse('delete_expensecategory_page', args=[cat.pk]))
        self.assertFalse(ExpenseCategory.objects.exists())
        e.refresh_from_db()
        self.assertIsNone(e.category)

    def test_category_page_buttons_are_inside_their_forms(self):
        import re
        self.login()
        html = self.client.get(reverse('expensecategory_list')).content.decode()
        for form_id in ('delete-category-form', 'category-form'):
            block = re.search(r'<form[^>]*id="%s".*?</form>' % form_id, html, re.S).group(0)
            self.assertIn('type="submit"', block)


class UnitPriceImportTests(TestCase):
    """Bulk upload of unit prices, with Retail / Wholesale levels."""

    def setUp(self):
        self.piece = UnitOfMeasure.objects.create(name='Piece', abbreviation='pc')
        self.carton = UnitOfMeasure.objects.create(name='Carton', abbreviation='ctn')
        self.p = Product.objects.create(name='Sugar', sku='SUG-1')
        ProductUnitPrice.objects.create(product=self.p, unit=self.piece, conversion_factor=1, price=100)

    def run_import(self, text, default_product=None):
        from app.services.unit_price_import import import_unit_prices
        return import_unit_prices(text.encode('utf-8'), default_product=default_product)

    def prices(self):
        return sorted((r.unit.name, r.price_level, int(r.conversion_factor), int(r.price))
                      for r in ProductUnitPrice.objects.filter(product=self.p))

    def test_excel_csv_with_bom_and_spaced_headers_keeps_levels_apart(self):
        r = self.run_import('﻿Product SKU,Unit,Conversion Factor,Price,Price Level\n'
                            'SUG-1,piece,1,90,Wholesale\n'
                            'sug-1,Carton,10,950,\n'
                            'Sugar,Carton,10,"900",WHOLESALE\n')
        self.assertTrue(r.ok, r.errors)
        self.assertEqual((r.created, r.updated), (3, 0))
        self.assertEqual(self.prices(), [('Carton', 'RETAIL', 10, 950), ('Carton', 'WHOLESALE', 10, 900),
                                         ('Piece', 'RETAIL', 1, 100), ('Piece', 'WHOLESALE', 1, 90)])

    def test_any_bad_row_imports_nothing_and_lines_are_reported(self):
        r = self.run_import('product_sku,unit,price,price_level\n'
                            'SUG-1,Piece,120,Retail\n'
                            'NOPE,Piece,1,Retail\n'
                            'SUG-1,Box,1,Retail\n'
                            'SUG-1,Piece,5,Special\n'
                            'SUG-1,Piece,2.5,Wholesale\n'
                            'SUG-1,Piece,130,retail\n')
        self.assertEqual([line for line, _ in r.errors], [3, 4, 5, 6, 7])
        self.assertIn('also on line 2', r.errors[-1][1])
        self.assertEqual(self.prices(), [('Piece', 'RETAIL', 1, 100)])   # unchanged

    def test_rules_shared_with_add_unit_form(self):
        r = self.run_import('product,unit,conversion_factor,price\nSugar,Carton,1,500\n')
        self.assertIn('already the base unit', r.errors[0][1])
        ProductUnitPrice.objects.create(product=self.p, unit=self.carton, conversion_factor=10, price=900)
        from app.forms.product_forms import ProductUnitPriceForm
        form = ProductUnitPriceForm({'product': self.p.pk, 'unit': self.carton.pk, 'conversion_factor': 12,
                                     'price': 850, 'price_level': 'WHOLESALE'})
        self.assertFalse(form.is_valid())
        self.assertIn('same conversion factor', str(form.errors))

    def test_changing_a_units_factor_moves_both_levels(self):
        ProductUnitPrice.objects.create(product=self.p, unit=self.carton, conversion_factor=10, price=900)
        ProductUnitPrice.objects.create(product=self.p, unit=self.carton, conversion_factor=10, price=850,
                                        price_level='WHOLESALE')
        r = self.run_import('product,unit,conversion_factor,price\nSugar,Carton,12,1100\n')
        self.assertTrue(r.ok, r.errors)
        self.assertIn(('Carton', 'WHOLESALE', 12, 850), self.prices())

    def test_upload_from_product_page_uses_that_product(self):
        user = User.objects.create_superuser('pp', 'pp@example.com', 'pw')
        self.client.force_login(user)
        from django.core.files.uploadedfile import SimpleUploadedFile
        f = SimpleUploadedFile('p.csv', b'unit,conversion_factor,price,price_level\nCarton,10,800,Wholesale\n')
        r = self.client.post(reverse('bulk_add_product_unit_prices'), {'product': self.p.pk, 'csv_file': f})
        self.assertRedirects(r, reverse('product_details_page', args=[self.p.pk]) + '#prices',
                             fetch_redirect_response=False)
        self.assertIn(('Carton', 'WHOLESALE', 10, 800), self.prices())
        self.assertEqual(self.client.get(reverse('bulk_add_product_unit_prices')).status_code, 405)

    def test_missing_columns(self):
        r = self.run_import('sku,unit\nSUG-1,Piece\n')
        self.assertEqual(r.errors[0][0], 1)
        self.assertIn('price', r.errors[0][1])


class CompatibilityTests(TestCase):
    """What products fit: types / values, product form, upload, search."""

    def setUp(self):
        from app.models.products import CompatibilityType, CompatibilityValue
        self.user = User.objects.create_superuser('cm', 'cm@example.com', 'pw')
        self.client.force_login(self.user)
        self.vehicle = CompatibilityType.objects.create(name='Vehicle')
        self.boxer = CompatibilityValue.objects.create(type=self.vehicle, name='Bajaj Boxer')
        self.star = CompatibilityValue.objects.create(type=self.vehicle, name='TVS Star')
        self.shoe = Product.objects.create(name='Brake Shoe', sku='BS-1')
        self.shoe.compatible_with.add(self.boxer)
        self.oil = Product.objects.create(name='Engine Oil', sku='OIL-1')

    def test_form_hidden_until_set_up_and_saving_without_it_keeps_values(self):
        from app.forms.product_forms import ProductForm
        from app.models.products import CompatibilityType
        self.assertIn('compatible_with', ProductForm().fields)
        CompatibilityType.objects.all().delete()          # no types: field gone
        form = ProductForm({'name': 'Plain', 'is_active': True})
        self.assertNotIn('compatible_with', form.fields)
        self.assertTrue(form.is_valid(), form.errors)

    def test_edit_product_sets_what_it_fits(self):
        r = self.client.post(reverse('edit_product_page', args=[self.oil.pk]),
                             {'name': 'Engine Oil', 'sku': 'OIL-1', 'is_active': 'on',
                              'compatible_with': [self.boxer.pk, self.star.pk]})
        self.assertEqual(r.status_code, 302)
        self.assertEqual(set(self.oil.compatible_with.all()), {self.boxer, self.star})

    def test_products_page_lists_fits_and_searches_them(self):
        import json
        r = self.client.get(reverse('products_page'))
        rows = {p['sku']: p for p in json.loads(r.context['products_json'])}
        self.assertEqual((rows['BS-1']['fits'], rows['BS-1']['fits_text']), ([self.boxer.pk], 'Bajaj Boxer'))
        r = self.client.get(reverse('products_page'), {'search': 'boxer'})
        self.assertEqual([p['sku'] for p in json.loads(r.context['products_json'])], ['BS-1'])

    def test_products_table_has_fits_column_only_once_set_up(self):
        import json
        from app.models.products import CompatibilityType
        r = self.client.get(reverse('products_page'))
        self.assertContains(r, '<th>Fits</th>')
        self.assertContains(r, '<th>Product / SKU</th>')
        self.assertNotContains(r, '<th>Brand</th>')
        rows = {p['sku']: p for p in json.loads(r.context['products_json'])}
        self.assertEqual(rows['BS-1']['fits_list'], [['Vehicle', 'Bajaj Boxer']])
        self.assertEqual(rows['OIL-1']['fits_list'], [])
        CompatibilityType.objects.all().delete()
        r = self.client.get(reverse('products_page'))
        self.assertNotContains(r, '<th>Fits</th>')
        self.assertNotContains(r, 'fits-cell">${')

    def test_record_sale_options_carry_fits(self):
        r = self.client.get(reverse('record_sale'))
        self.assertContains(r, 'data-fits="Bajaj Boxer"')

    def test_product_upload_creates_updates_and_adds_fits(self):
        from app.services.product_import import import_products
        csv_text = ('﻿Name,SKU,Category,Is Active,Compatible With\n'
                    'Chain Kit,,,yes,Vehicle: Bajaj Boxer; Vehicle: Honda CG125\n'
                    ',BS-1,,,Vehicle: tvs star\n'
                    'PVC Elbow,,,,Pipe size: 1/2 inch\n')
        result = import_products(csv_text.encode('utf-8'))
        self.assertTrue(result.ok, result.errors)
        self.assertEqual((result.created, result.updated), (2, 1))
        self.assertEqual(result.new_values, ['Vehicle: Honda CG125', 'Pipe size: 1/2 inch'])
        self.assertEqual(set(self.shoe.compatible_with.values_list('name', flat=True)), {'Bajaj Boxer', 'TVS Star'})
        kit = Product.objects.get(name='Chain Kit')
        self.assertTrue(kit.sku)                      # generated

    def test_product_upload_is_all_or_nothing(self):
        from app.services.product_import import import_products
        r = import_products(b'name,category,is_active\nNew One,,\nBad,No Such Category,\nWorse,,maybe\n')
        self.assertEqual([line for line, _ in r.errors], [3, 4])
        self.assertFalse(Product.objects.filter(name='New One').exists())

    def test_compatibility_page_add_values_rename_delete(self):
        from app.models.products import CompatibilityValue
        self.assertEqual(self.client.get(reverse('compatibility_list')).status_code, 200)
        self.client.post(reverse('compatibility_values_add', args=[self.vehicle.pk]),
                         {'names': 'Honda CG125\n\nbajaj boxer\nTVS Apache'})
        names = set(self.vehicle.values.values_list('name', flat=True))
        self.assertEqual(names, {'Bajaj Boxer', 'TVS Star', 'Honda CG125', 'TVS Apache'})
        self.client.post(reverse('compatibility_value_edit', args=[self.star.pk]), {'name': 'bajaj boxer'})
        self.star.refresh_from_db()
        self.assertEqual(self.star.name, 'TVS Star')    # duplicate refused
        self.client.post(reverse('compatibility_value_delete', args=[self.boxer.pk]))
        self.assertFalse(self.shoe.compatible_with.exists())
        self.client.post(reverse('compatibility_type_delete', args=[self.vehicle.pk]))
        self.assertFalse(CompatibilityValue.objects.exists())

    def test_added_sale_row_keeps_quotes_inside_the_fits_attribute(self):
        """The JS row template must not let a " in a value close data-fits."""
        from app.models.products import CompatibilityType, CompatibilityValue
        pipe = CompatibilityType.objects.create(name='Pipe size')
        half = CompatibilityValue.objects.create(type=pipe, name='1/2"')
        Product.objects.create(name='PVC Elbow 1/2"', sku='PVC-1').compatible_with.add(half)
        html = self.client.get(reverse('record_sale')).content.decode()
        template = html[html.index('const emptyRowTemplate'):]
        template = template[:template.index('</select>')]
        # In the JS source the quote is &quot; escaped for JS (&quot;),
        # which the template literal turns back into &quot; inside the attribute
        self.assertIn('data-fits="1/2\\u0026quot\\u003B"', template)
        self.assertNotIn('\\u0022', template)

    def test_product_upload_rejects_a_new_product_repeated_in_the_file(self):
        from app.services.product_import import import_products
        r = import_products(b'name,compatible_with\nOil Filter,Vehicle: Bajaj Boxer\n'
                            b'Engine Oil,\noil filter,Vehicle: TVS Star\n')
        self.assertEqual(r.errors, [(4, 'Oil filter is also on line 2')])
        self.assertFalse(Product.objects.filter(name='Oil Filter').exists())

    def test_product_upload_rejects_an_existing_product_repeated_by_sku_and_name(self):
        from app.services.product_import import import_products
        r = import_products(b'name,sku,brand\nBrake Shoe,,Bosch\n,bs-1,Denso\n')
        self.assertEqual([line for line, _ in r.errors], [3])
        self.shoe.refresh_from_db()
        self.assertFalse(self.shoe.brand)

    def test_product_upload_rejects_names_too_long_instead_of_cutting_them(self):
        from app.models.products import CompatibilityValue
        from app.services.product_import import import_products
        long_value = 'X' * 121
        r = import_products(f'name,fits\nChain,Vehicle: {long_value}\n'.encode())
        self.assertEqual(len(r.errors), 1)
        self.assertIn('too long', r.errors[0][1])
        r = import_products(f'name,fits\nChain,{"T" * 61}: Boxer\n'.encode())
        self.assertIn('too long', r.errors[0][1])
        # Exactly at the limit works, and a second upload reuses the value
        ok_value = 'Y' * 120
        for _ in range(2):
            r = import_products(f'name,fits\nChain,Vehicle: {ok_value}\n'.encode())
            self.assertTrue(r.ok, r.errors)
        self.assertEqual(CompatibilityValue.objects.filter(name=ok_value).count(), 1)

    def test_product_upload_unknown_sku_does_not_update_a_product_by_name(self):
        from app.services.product_import import import_products
        r = import_products(b'name,sku,brand\nBrake Shoe,BS-NEW,Denso\n')
        self.assertEqual(len(r.errors), 1)
        self.assertIn('already exists with SKU "BS-1"', r.errors[0][1])
        self.shoe.refresh_from_db()
        self.assertEqual((self.shoe.sku, self.shoe.brand or ''), ('BS-1', ''))
        # An unknown SKU with a new name adds the product with that SKU
        r = import_products(b'name,sku\nClutch Cable,CC-9\n')
        self.assertTrue(r.ok, r.errors)
        self.assertTrue(Product.objects.filter(name='Clutch Cable', sku='CC-9').exists())

    def test_details_page_shows_fits(self):
        r = self.client.get(reverse('product_details_page', args=[self.shoe.pk]))
        self.assertEqual(r.context['fits_groups'][0][0], 'Vehicle')
        self.assertContains(r, 'Bajaj Boxer')


class BlendTests(TestCase):
    """Blends: several products mixed into one bottle at the bottle's fixed price."""

    def setUp(self):
        from app.models.finance import PaymentMethod
        from app.models.organization import OrganizationSetting
        self.user = User.objects.create_superuser('blend', 'b@example.com', 'pw')
        self.client.force_login(self.user)
        org = OrganizationSetting.load()
        org.enable_blends = True
        org.save()
        self.ml = UnitOfMeasure.objects.create(name='ml', abbreviation='ml')
        self.piece = UnitOfMeasure.objects.create(name='Piece', abbreviation='pc')
        self.store = StoreLocation.objects.create(name='Shop')
        self.cash = PaymentMethod.objects.create(name='Cash')
        self.dior = self.make_product('Dior Sauvage', self.ml, 1000, stock=500, cost=800)
        self.ck = self.make_product('CK One', self.ml, 600, stock=500, cost=400)
        # Sold empty at 1,500; a full 6 ml blend in it sells at 25,000
        self.bottle = self.make_product('6 ml Blend Bottle', self.piece, 1500, stock=10, cost=500,
                                        capacity=6, blend_price=25000)
        Product.objects.filter(pk=self.bottle.pk).update(blend_wholesale_price=20000)
        self.bottle.refresh_from_db()

    def make_product(self, name, unit, price, stock, cost, capacity=None, blend_price=None):
        p = Product.objects.create(name=name, blend_capacity=capacity, blend_price=blend_price)
        ProductUnitPrice.objects.create(product=p, unit=unit, conversion_factor=1, price=price)
        Inventory.objects.create(product=p, store=self.store, quantity_in_stock=stock)
        InventoryBatch.objects.create(product=p, store=self.store, quantity=stock,
                                      remaining_quantity=stock, unit_cost=cost)
        return p

    def stock(self, product):
        return Inventory.objects.get(product=product, store=self.store).quantity_in_stock

    def blend(self, *mix, bottle=None, recipe=None):
        return {'recipe': recipe, 'bottle': (bottle or self.bottle).pk,
                'ingredients': [{'product': p.pk, 'quantity': q} for p, q in mix]}

    def post_data(self, blends, lines=(), total=0, existing=0):
        data = {
            'store': self.store.pk, 'amount_paid': total, 'balance': 0, 'amount_received': total,
            'change': 0, 'total_amount': total, 'payment_method': self.cash.pk,
            'items-TOTAL_FORMS': len(lines), 'items-INITIAL_FORMS': existing,
            'items-MIN_NUM_FORMS': 0, 'items-MAX_NUM_FORMS': 1000,
            'blends': json.dumps(blends),
        }
        for i, line in enumerate(lines):
            for k, v in line.items():
                data[f'items-{i}-{k}'] = v
        return data

    def record(self, blends, lines=(), total=25000):
        return self.client.post(reverse('record_sale'), self.post_data(blends, lines, total))

    def errors(self, response):
        return ' '.join(str(m) for m in response.context['messages']) if response.context else ''

    def test_blend_takes_each_amount_and_the_bottle_at_the_fixed_price(self):
        r = self.record([self.blend((self.dior, 4), (self.ck, 2))], total=1)  # browser total ignored
        self.assertEqual(r.status_code, 302, self.errors(r))
        sale = Sales.objects.get()
        self.assertEqual((sale.total_amount, sale.amount_paid, sale.balance), (25000, 1, 24999))
        self.assertEqual((self.stock(self.dior), self.stock(self.ck), self.stock(self.bottle)), (496, 498, 9))
        bottle_line = SalesItem.objects.get(is_blend=True)
        self.assertEqual((bottle_line.sale_price, bottle_line.blend_name), (25000, 'Custom blend'))
        parts = {i.product_id: (i.base_quantity, i.sale_price) for i in bottle_line.blend_ingredients.all()}
        self.assertEqual(parts, {self.dior.pk: (4, 0), self.ck.pk: (2, 0)})
        self.assertEqual(sale.number_of_items, 1)   # one blend, not three lines

    def test_blend_must_fill_the_bottle_exactly(self):
        for mix in (((self.dior, 4), (self.ck, 1)), ((self.dior, 4), (self.ck, 3))):
            r = self.record([self.blend(*mix)])
            self.assertEqual(r.status_code, 200)
            self.assertIn('must fill the bottle exactly', self.errors(r))
        self.assertFalse(Sales.objects.exists())
        self.assertEqual(self.stock(self.dior), 500)

    def test_blend_rejects_bad_rows(self):
        cases = [
            [self.blend((self.dior, 3), (self.dior, 3))],                       # same product twice
            [self.blend((self.dior, 6), bottle=self.dior)],                      # not a bottle
            [self.blend((self.bottle, 6))],                                      # bottle as ingredient
            [{'bottle': self.bottle.pk, 'ingredients': [{'product': self.dior.pk, 'quantity': '2.5'},
                                                        {'product': self.ck.pk, 'quantity': 3.5}]}],
            [self.blend()],                                                      # empty
        ]
        for blends in cases:
            r = self.record(blends)
            self.assertEqual(r.status_code, 200, blends)
        self.assertFalse(Sales.objects.exists())
        r = self.client.post(reverse('record_sale'), {**self.post_data([]), 'blends': '{not json'})
        self.assertFalse(Sales.objects.exists())

    def test_two_blends_with_the_same_product_in_one_sale(self):
        r = self.record([self.blend((self.dior, 4), (self.ck, 2)), self.blend((self.dior, 5), (self.ck, 1))])
        self.assertEqual(r.status_code, 302, self.errors(r))
        self.assertEqual(Sales.objects.get().total_amount, 50000)
        self.assertEqual((self.stock(self.dior), self.stock(self.ck), self.stock(self.bottle)), (491, 497, 8))

    def test_blend_and_normal_line_are_checked_against_stock_together(self):
        Inventory.objects.filter(product=self.dior).update(quantity_in_stock=5)
        line = {'product': self.dior.pk, 'unit': self.ml.pk, 'quantity': 2, 'sale_price': 1000}
        r = self.record([self.blend((self.dior, 4), (self.ck, 2))], lines=[line], total=27000)
        self.assertEqual(r.status_code, 200)
        self.assertIn('Insufficient stock for Dior Sauvage', self.errors(r))
        self.assertFalse(Sales.objects.exists())

    def test_blend_needs_a_bottle_in_stock(self):
        Inventory.objects.filter(product=self.bottle).update(quantity_in_stock=0)
        r = self.record([self.blend((self.dior, 4), (self.ck, 2))])
        self.assertEqual(r.status_code, 200)
        self.assertIn('Insufficient stock for 6 ml Blend Bottle', self.errors(r))

    def test_house_blend_name_is_kept_on_the_sale(self):
        from app.models.blends import BlendRecipe, BlendRecipeItem
        recipe = BlendRecipe.objects.create(name='Night Out', bottle=self.bottle)
        BlendRecipeItem.objects.create(recipe=recipe, product=self.dior, quantity=4)
        BlendRecipeItem.objects.create(recipe=recipe, product=self.ck, quantity=2)
        # Staff changed the mix for this customer
        r = self.record([self.blend((self.dior, 5), (self.ck, 1), recipe=recipe.pk)])
        self.assertEqual(r.status_code, 302, self.errors(r))
        self.assertEqual(SalesItem.objects.get(is_blend=True).blend_name, 'Night Out')
        self.assertEqual(self.stock(self.dior), 495)

    def test_cancel_and_delete_return_blend_stock(self):
        self.record([self.blend((self.dior, 4), (self.ck, 2))])
        sale = Sales.objects.get()
        ok, msg = sale.cancel_sale(self.user, 'test')
        self.assertTrue(ok, msg)
        self.assertEqual((self.stock(self.dior), self.stock(self.ck), self.stock(self.bottle)), (500, 500, 10))

        self.record([self.blend((self.dior, 4), (self.ck, 2))])
        sale = Sales.objects.get(is_cancelled=False)
        self.client.post(reverse('sales_delete_view', args=[sale.pk]))
        self.assertEqual((self.stock(self.dior), self.stock(self.ck), self.stock(self.bottle)), (500, 500, 10))

    def test_edit_sale_keeps_or_removes_whole_blends(self):
        self.record([self.blend((self.dior, 4), (self.ck, 2)), self.blend((self.dior, 6))], total=50000)
        sale = Sales.objects.get()
        first, second = SalesItem.objects.filter(is_blend=True).order_by('id')
        url = reverse('sales_update_view', args=[sale.pk])
        r = self.client.get(url)
        self.assertEqual(r.context['formset'].total_form_count(), 0)   # blends are not formset lines
        self.assertEqual(len(r.context['existing_blends']), 2)

        data = self.post_data([], total=25000)
        data['remove_blend'] = [second.pk]
        r = self.client.post(url, data)
        self.assertEqual(r.status_code, 302, self.errors(r))
        sale.refresh_from_db()
        self.assertEqual(sale.total_amount, 25000)
        self.assertEqual(list(SalesItem.objects.filter(is_blend=True)), [first])
        self.assertEqual((self.stock(self.dior), self.stock(self.ck), self.stock(self.bottle)), (496, 498, 9))

        # Add a new blend while keeping the first
        r = self.client.post(url, self.post_data([self.blend((self.ck, 6))], total=50000))
        self.assertEqual(r.status_code, 302, self.errors(r))
        sale.refresh_from_db()
        self.assertEqual(sale.total_amount, 50000)
        self.assertEqual((self.stock(self.ck), self.stock(self.bottle)), (492, 8))

    def test_edit_does_not_add_back_what_kept_blends_hold(self):
        Inventory.objects.filter(product=self.dior).update(quantity_in_stock=6)
        self.record([self.blend((self.dior, 4), (self.ck, 2))])
        sale = Sales.objects.get()
        self.assertEqual(self.stock(self.dior), 2)
        url = reverse('sales_update_view', args=[sale.pk])
        line = {'product': self.dior.pk, 'unit': self.ml.pk, 'quantity': 3, 'sale_price': 1000}
        r = self.client.post(url, self.post_data([], lines=[line], total=28000))
        self.assertEqual(r.status_code, 200)              # only 2 ml free; the blend keeps its 4
        line['quantity'] = 2
        r = self.client.post(url, self.post_data([], lines=[line], total=27000))
        self.assertEqual(r.status_code, 302, self.errors(r))
        self.assertEqual(self.stock(self.dior), 0)

    def test_normal_lines_still_one_per_product_and_unit(self):
        line = {'product': self.dior.pk, 'unit': self.ml.pk, 'quantity': 2, 'sale_price': 1000}
        r = self.record([], lines=[line, dict(line)], total=4000)
        self.assertEqual(r.status_code, 200)
        self.assertFalse(Sales.objects.exists())

    def test_blends_switched_off(self):
        from app.models.organization import OrganizationSetting
        from app.forms.product_forms import ProductForm
        org = OrganizationSetting.load()
        org.enable_blends = False
        org.save()
        r = self.record([self.blend((self.dior, 4), (self.ck, 2))])
        self.assertEqual(r.status_code, 200)
        self.assertIn('switched off', self.errors(r))
        self.assertFalse(Sales.objects.exists())
        self.assertNotIn('blend_capacity', ProductForm().fields)
        self.assertNotIn('blend_price', ProductForm().fields)
        page = self.client.get(reverse('record_sale'))
        self.assertNotContains(page, 'id="open-blend-modal"')
        self.assertNotContains(page, 'House Blends')
        self.assertEqual(self.client.get(reverse('blend_recipe_list')).status_code, 302)

    def test_record_sale_page_offers_blends(self):
        r = self.client.get(reverse('record_sale'))
        self.assertContains(r, 'id="open-blend-modal"')
        self.assertContains(r, 'House Blends')       # menu
        self.assertContains(r, 'Blend Usage')
        setup = r.context['blend_setup']
        self.assertEqual(setup['bottles'], [{'id': self.bottle.pk, 'name': '6 ml Blend Bottle', 'capacity': 6,
                                             'price': 25000, 'wholesale_price': 20000, 'problem': ''}])
        self.assertEqual({i['id'] for i in setup['ingredients']}, {self.dior.pk, self.ck.pk})

    def test_bottle_without_a_blend_price_is_listed_but_cannot_be_sold(self):
        bare = self.make_product('10 ml Bottle', self.piece, 2000, stock=5, cost=600, capacity=10)
        setup = self.client.get(reverse('record_sale')).context['blend_setup']
        self.assertIn({'id': bare.pk, 'name': '10 ml Bottle', 'capacity': 10, 'price': None,
                       'wholesale_price': None, 'problem': 'no blend price set'}, setup['bottles'])
        r = self.record([self.blend((self.dior, 6), (self.ck, 4), bottle=bare)])
        self.assertEqual(r.status_code, 200)
        self.assertIn('no blend price set', self.errors(r))
        self.assertFalse(Sales.objects.exists())

    def test_wholesale_blend_uses_the_wholesale_blend_price(self):
        wholesale = {**self.blend((self.dior, 4), (self.ck, 2)), 'level': 'WHOLESALE'}
        r = self.record([wholesale, self.blend((self.dior, 3), (self.ck, 3))], total=45000)
        self.assertEqual(r.status_code, 302, self.errors(r))
        self.assertEqual(Sales.objects.get().total_amount, 20000 + 25000)
        levels = sorted(SalesItem.objects.filter(is_blend=True).values_list('price_level', 'sale_price'))
        self.assertEqual(levels, [('RETAIL', 25000), ('WHOLESALE', 20000)])

    def test_wholesale_blend_needs_a_wholesale_blend_price(self):
        Product.objects.filter(pk=self.bottle.pk).update(blend_wholesale_price=None)
        r = self.record([{**self.blend((self.dior, 4), (self.ck, 2)), 'level': 'WHOLESALE'}])
        self.assertEqual(r.status_code, 200)
        self.assertIn('no wholesale blend price set', self.errors(r))
        r = self.record([{**self.blend((self.dior, 4), (self.ck, 2)), 'level': 'CHEAP'}])
        self.assertIn('choose Retail or Wholesale', self.errors(r))
        self.assertFalse(Sales.objects.exists())

    def test_empty_bottle_sells_at_its_unit_price_and_a_blend_at_the_blend_price(self):
        empty = {'product': self.bottle.pk, 'unit': self.piece.pk, 'quantity': 2, 'sale_price': 1500}
        r = self.record([self.blend((self.dior, 4), (self.ck, 2))], lines=[empty], total=28000)
        self.assertEqual(r.status_code, 302, self.errors(r))
        sale = Sales.objects.get()
        self.assertEqual(sale.total_amount, 25000 + 2 * 1500)
        self.assertEqual(self.stock(self.bottle), 7)         # 2 sold empty + 1 in the blend

    def test_product_form_needs_capacity_and_blend_price_together(self):
        from app.forms.product_forms import ProductForm
        base = {'name': 'Bottle', 'sku': 'B-1', 'is_active': 'on'}
        self.assertIn('blend_price', ProductForm({**base, 'blend_capacity': 6}).errors)
        self.assertIn('blend_capacity', ProductForm({**base, 'blend_price': 25000}).errors)
        self.assertTrue(ProductForm({**base, 'blend_capacity': 6, 'blend_price': 25000}).is_valid())
        self.assertIn('blend_price', ProductForm({**base, 'blend_capacity': 6, 'blend_wholesale_price': 20000}).errors)
        self.assertTrue(ProductForm({**base, 'blend_capacity': 6, 'blend_price': 25000,
                                     'blend_wholesale_price': 20000}).is_valid())

    def test_sale_detail_lists_the_mix(self):
        self.record([self.blend((self.dior, 4), (self.ck, 2))])
        r = self.client.get(reverse('sales_detail', args=[Sales.objects.get().pk]))
        self.assertContains(r, '4 ml Dior Sauvage')
        self.assertContains(r, '2 ml CK One')

    def test_house_blend_form_must_fill_the_bottle(self):
        def data(q1, q2):
            return {'name': 'Night Out', 'bottle': self.bottle.pk, 'is_active': 'on',
                    'items-TOTAL_FORMS': 2, 'items-INITIAL_FORMS': 0, 'items-MIN_NUM_FORMS': 0, 'items-MAX_NUM_FORMS': 1000,
                    'items-0-product': self.dior.pk, 'items-0-quantity': q1,
                    'items-1-product': self.ck.pk, 'items-1-quantity': q2}
        from app.models.blends import BlendRecipe
        r = self.client.post(reverse('blend_recipe_add'), data(4, 1))
        self.assertEqual(r.status_code, 200)
        self.assertFalse(BlendRecipe.objects.exists())
        r = self.client.post(reverse('blend_recipe_add'), data(4, 2))
        self.assertEqual(r.status_code, 302)
        self.assertEqual(BlendRecipe.objects.get().total_quantity, 6)
        self.assertContains(self.client.get(reverse('blend_recipe_list')), 'Night Out')

    def test_blend_usage_report(self):
        self.record([self.blend((self.dior, 4), (self.ck, 2)), self.blend((self.dior, 5), (self.ck, 1))], total=50000)
        r = self.client.get(reverse('blend_usage_report'))
        used = {row['product__name']: (row['used'], row['blends']) for row in r.context['ingredients']}
        self.assertEqual(used, {'Dior Sauvage': (9, 2), 'CK One': (3, 2)})
        self.assertEqual((r.context['total_blends'], r.context['total_revenue']), (2, 50000))
