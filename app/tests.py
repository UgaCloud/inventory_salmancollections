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


class ProfitAndLossTests(TestCase):
    """Financial report: real cost of goods only (no made-up 60%), expenses
    deducted for net profit, cancelled sales left out."""

    setUp = PurchaseCostUnitTests.setUp
    add = PurchaseCostUnitTests.add

    def sell(self, product, unit, qty, price):
        sale = Sales.objects.create(store=self.store, recorded_by=self.user, total_amount=0, balance=0)
        SalesItem.objects.create(order=sale, product=product, unit=unit, quantity=qty, sale_price=price)
        return sale

    def pnl(self):
        from datetime import timedelta
        from django.utils import timezone
        from app.services.profit import profit_and_loss
        today = timezone.localdate()
        return profit_and_loss(today - timedelta(days=1), today)

    def test_net_profit_is_gross_profit_minus_expenses(self):
        from app.models.expense import Expense
        self.add(self.carton, 5, 1000)                  # 50 pieces at 100 each
        self.sell(self.p, self.piece, 3, 150)           # revenue 450, cost 300
        Expense.objects.create(store=self.store, amount=50, user='p')
        r = self.pnl()
        self.assertEqual(r['total_revenue'], 450)
        self.assertEqual(r['total_cogs'], 300)
        self.assertEqual(r['gross_profit'], 150)
        self.assertEqual(r['total_expenses'], 50)
        self.assertEqual(r['net_profit'], 100)          # was 150: expenses ignored
        self.assertEqual(r['uncosted_revenue'], 0)

    def test_product_without_cost_is_flagged_not_estimated(self):
        q = Product.objects.create(name='Gift')
        ProductUnitPrice.objects.create(product=q, unit=self.piece, conversion_factor=1, price=100)
        PurchaseOrderItem.objects.create(order=self.order, product=q, unit=self.piece, quantity=10, unit_cost=0)
        self.sell(q, self.piece, 2, 100)
        r = self.pnl()
        self.assertEqual(r['total_cogs'], 0)            # was 120 (60% of 200)
        self.assertEqual(r['uncosted_revenue'], 200)
        self.assertEqual(r['uncosted_products'], 1)

    def test_cancelled_sale_is_left_out(self):
        self.add(self.carton, 5, 1000)
        sale = self.sell(self.p, self.piece, 3, 150)
        Sales.objects.filter(pk=sale.pk).update(is_cancelled=True)
        self.assertEqual(self.pnl()['total_revenue'], 0)

    def test_report_page_shows_expenses_and_uncosted_warning(self):
        q = Product.objects.create(name='Gift')
        ProductUnitPrice.objects.create(product=q, unit=self.piece, conversion_factor=1, price=100)
        PurchaseOrderItem.objects.create(order=self.order, product=q, unit=self.piece, quantity=10, unit_cost=0)
        self.sell(q, self.piece, 2, 100)
        r = self.client.get(reverse('financial_details'))
        self.assertEqual(r.status_code, 200)
        self.assertContains(r, 'Profit is overstated')
        self.assertContains(r, 'Net Profit (UGX)')


class BankAccountTests(TestCase):
    """Bank balances, backdated transactions, and add/edit errors that used
    to 500 (missing templates)."""

    def setUp(self):
        from app.models.finance import BankAccount
        self.user = User.objects.create_superuser('b', 'b@example.com', 'pw')
        self.client.force_login(self.user)
        self.store = StoreLocation.objects.create(name='Main')
        self.account = BankAccount.objects.create(name='Ops', account_number='001', bank_name='Stanbic',
                                                  opening_balance=1000)

    def post_tx(self, kind, amount, **extra):
        data = {'bank_account': self.account.pk, 'store': self.store.pk, 'transaction_type': kind,
                'money_source': 'EXTERNAL', 'amount': amount, 'user': 'b', 'date': '2026-01-15'}
        data.update(extra)
        return self.client.post(reverse('add_banktransaction_page'), data)

    def test_balance_subtracts_withdrawals(self):
        from app.selectors.finance_selectors import get_bank_balance
        self.post_tx('DEPOSIT', 500)
        self.post_tx('WITHDRAWAL', 200)
        self.post_tx('CHARGE', 30)
        self.assertEqual(get_bank_balance(self.account), 1270)    # was 1730: withdrawals added
        r = self.client.get(reverse('bankaccount_list'))
        self.assertContains(r, '1,270')

    def test_transaction_can_be_backdated(self):
        from app.models.finance import BankTransaction, CashFlow
        self.post_tx('DEPOSIT', 500)
        tx = BankTransaction.objects.get()
        self.assertEqual(str(tx.date), '2026-01-15')
        self.assertEqual(str(CashFlow.objects.get(source='bank', source_id=tx.pk).date), '2026-01-15')

    def test_invalid_add_and_edit_redirect_with_error(self):
        from app.models.finance import BankTransaction
        r = self.post_tx('DEPOSIT', -5)
        self.assertEqual(r.status_code, 302)
        self.assertEqual(BankTransaction.objects.count(), 0)
        self.post_tx('DEPOSIT', 500)
        tx = BankTransaction.objects.get()
        r = self.client.post(reverse('edit_banktransaction_page', args=[tx.pk]), {'amount': -1})
        self.assertEqual(r.status_code, 302)                      # was 500
        r = self.client.post(reverse('edit_bankaccount_page', args=[self.account.pk]), {})
        self.assertEqual(r.status_code, 302)                      # was 500

    def test_delete_needs_post(self):
        from app.models.finance import BankAccount
        self.assertEqual(self.client.get(reverse('delete_bankaccount_page', args=[self.account.pk])).status_code, 405)
        self.client.post(reverse('delete_bankaccount_page', args=[self.account.pk]))
        self.assertFalse(BankAccount.objects.exists())


class CustomerPaymentListTests(TestCase):
    """The sidebar Payments link pointed nowhere; it now opens a payments list."""

    def test_payments_page_lists_payments(self):
        from app.models.customers import Customer, Payment
        from app.models.finance import PaymentMethod
        user = User.objects.create_superuser('c', 'c@example.com', 'pw')
        self.client.force_login(user)
        store = StoreLocation.objects.create(name='Main')
        cust = Customer.objects.create(name='Jane')
        cash = PaymentMethod.objects.create(name='Cash')
        Payment.objects.create(customer=cust, amount=12500, payment_method=cash, store=store, reference='R-1')
        r = self.client.get(reverse('customer_payment_list'))
        self.assertEqual(r.status_code, 200)
        self.assertContains(r, 'Jane')
        self.assertContains(r, '12,500')
        self.assertContains(self.client.get(reverse('index_page')), reverse('customer_payment_list'))


class SupplierPayablesTests(TestCase):
    """Supplier payments, balances, statements and payables aging (app/services/payables.py)."""

    def setUp(self):
        from app.models.finance import PaymentMethod
        self.user = User.objects.create_superuser('s', 's@example.com', 'pw')
        self.client.force_login(self.user)
        self.store = StoreLocation.objects.create(name='Main')
        self.cash = PaymentMethod.objects.create(name='Cash', is_default=True)
        self.supplier = Supplier.objects.create(name='Acme', payment_terms='Net 30')
        self.po1 = self.order(60000, days_ago=40)
        self.po2 = self.order(50000, days_ago=10)

    def order(self, total, days_ago=0, status='RECEIVED', paid=0, supplier=None):
        from datetime import timedelta
        from django.utils import timezone
        po = PurchaseOrder.objects.create(supplier=supplier or self.supplier, store=self.store, status=status,
                                          recorded_by='s', total_cost=total, amount_paid=paid)
        PurchaseOrder.objects.filter(pk=po.pk).update(purchase_date=timezone.localdate() - timedelta(days=days_ago))
        po.refresh_from_db()
        return po

    def pay(self, amount, **kw):
        from app.services.payables import record_supplier_payment
        return record_supplier_payment(self.supplier, amount, self.cash, store=self.store, **kw)

    def due(self, po):
        from app.services.payables import orders_with_payments
        return orders_with_payments().get(pk=po.pk).balance_due

    def test_payment_goes_to_oldest_orders_first(self):
        from app.models.finance import CashFlow
        from app.services.payables import supplier_balance
        p = self.pay(80000)
        self.assertEqual([(a.purchase_order_id, a.amount) for a in p.allocations.order_by('id')],
                         [(self.po1.pk, 60000), (self.po2.pk, 20000)])
        self.assertEqual(self.due(self.po1), 0)
        self.assertEqual(self.due(self.po2), 30000)
        self.assertEqual(supplier_balance(self.supplier), 30000)
        cf = CashFlow.objects.get(source='supplier_payment', source_id=p.pk)
        self.assertEqual((cf.amount, cf.transaction_type, cf.payment_method), (-80000, 'SUPPLIER_PAYMENT', self.cash))

    def test_payment_to_a_chosen_order(self):
        p = self.pay(10000, purchase_order=self.po2)
        self.assertEqual(list(p.allocations.values_list('purchase_order_id', flat=True)), [self.po2.pk])
        self.assertEqual(self.due(self.po1), 60000)

    def test_overpayment_is_kept_as_advance(self):
        from app.services.payables import supplier_balance
        p = self.pay(150000)
        self.assertEqual(p.unallocated, 40000)
        self.assertEqual(supplier_balance(self.supplier), -40000)

    def test_paid_when_ordering_and_pending_orders(self):
        from app.services.payables import supplier_balance
        po3 = self.order(30000, paid=20000)                       # paid 20k of 30k when ordering
        self.assertEqual(self.due(po3), 10000)
        self.order(90000, status='PENDING', paid=5000)            # deposit on an order not yet received
        self.assertEqual(supplier_balance(self.supplier), 60000 + 50000 + 30000 - 20000 - 5000)

    def test_order_of_another_supplier_is_refused(self):
        from django.core.exceptions import ValidationError
        other = Supplier.objects.create(name='Other')
        with self.assertRaises(ValidationError):
            self.pay(1000, purchase_order=self.order(5000, supplier=other))

    def test_deleting_payment_restores_what_is_owed(self):
        from app.models.finance import CashFlow
        p = self.pay(60000)
        self.client.post(reverse('delete_supplier_payment', args=[p.pk]))
        self.assertEqual(self.due(self.po1), 60000)
        self.assertFalse(CashFlow.objects.filter(source='supplier_payment').exists())

    def test_aging_uses_payment_terms(self):
        from app.services.payables import payables_aging
        self.order(20000, days_ago=75)                            # due 45 days ago
        row = payables_aging()['rows'][0]
        self.assertEqual(row['buckets']['not_due'], 50000)       # po2: due in 20 days
        self.assertEqual(row['buckets']['1_30'], 60000)          # po1: 10 days overdue
        self.assertEqual(row['buckets']['31_60'], 20000)
        self.assertEqual(row['balance'], 130000)

    def test_statement_running_balance(self):
        from app.services.payables import supplier_statement
        self.pay(70000)
        st = supplier_statement(self.supplier)
        self.assertEqual([l['balance'] for l in st['lines']], [60000, 110000, 40000])
        self.assertEqual(st['closing'], 40000)

    def test_pages(self):
        r = self.client.post(reverse('supplier_payment_list'), {
            'supplier': self.supplier.pk, 'purchase_order': self.po2.pk, 'date': '2026-11-01',
            'amount': '50000', 'payment_method': self.cash.pk, 'store': self.store.pk, 'reference': 'TT-9'})
        self.assertEqual(r.status_code, 302)
        self.assertEqual(self.due(self.po2), 0)
        for name, args in (('supplier_payment_list', []), ('payables', []), ('supplier_page', []),
                           ('supplier_statement', [self.supplier.pk]), ('purchase_order_list', [])):
            with self.subTest(name=name):
                r = self.client.get(reverse(name, args=args))
                self.assertEqual(r.status_code, 200)
        self.assertContains(self.client.get(reverse('payables')), '60,000')
        self.assertContains(self.client.get(reverse('supplier_statement', args=[self.supplier.pk])), 'TT-9')
        self.assertContains(self.client.get(reverse('purchase_order_list')), f'po={self.po1.pk}')

    def test_rebuild_keeps_supplier_payments(self):
        from app.models.finance import CashFlow
        from app.services.cash_flows import rebuild_all
        self.pay(10000)
        rebuild_all()
        self.assertEqual(CashFlow.objects.filter(source='supplier_payment').count(), 1)


class ReceivablesTests(TestCase):
    """Debtor aging and customer statements (app/services/receivables.py)."""

    def setUp(self):
        from app.models.customers import Customer
        from app.models.finance import PaymentMethod
        self.user = User.objects.create_superuser('r', 'r@example.com', 'pw')
        self.client.force_login(self.user)
        self.store = StoreLocation.objects.create(name='Main')
        self.other_store = StoreLocation.objects.create(name='Branch')
        self.cash = PaymentMethod.objects.create(name='Cash', is_default=True)
        self.jane = Customer.objects.create(name='Jane', phone='0700')
        self.s1 = self.sale(40000, days_ago=100)
        self.s2 = self.sale(25000, days_ago=45)
        self.s3 = self.sale(10000, days_ago=5, store=self.other_store)

    def sale(self, total, days_ago=0, store=None, customer='jane', paid=0):
        from datetime import timedelta
        from django.utils import timezone
        from app.models.customers import CustomerLedger
        s = Sales.objects.create(store=store or self.store, recorded_by=self.user, total_amount=total,
                                 amount_paid=paid, balance=total - paid,
                                 customer=self.jane if customer == 'jane' else customer)
        day = timezone.localdate() - timedelta(days=days_ago)
        Sales.objects.filter(pk=s.pk).update(sale_date=day)
        CustomerLedger.objects.filter(description=f'Sale (Receipt: {s.receipt_no})').update(
            date=timezone.make_aware(timezone.datetime.combine(day, timezone.datetime.min.time())))
        s.refresh_from_db()
        return s

    def pay(self, amount):
        from app.services.customer_transactions import allocate_bulk_payment_to_sales
        return allocate_bulk_payment_to_sales(self.jane, amount, self.cash, store=self.store)

    def test_aging_buckets_by_sale_age(self):
        from app.services.receivables import receivables_aging
        row = receivables_aging()['rows'][0]
        self.assertEqual(row['buckets'], {'0_30': 10000, '31_60': 25000, '61_90': 0, '90_plus': 40000})
        self.assertEqual((row['owed_on_sales'], row['balance'], row['credit'], row['oldest']), (75000, 75000, 0, 100))

    def test_payment_reduces_oldest_and_cancelled_sales_are_left_out(self):
        from app.services.receivables import receivables_aging
        self.pay(50000)                                # clears s1 (40k), 10k off s2
        Sales.objects.filter(pk=self.s3.pk).update(is_cancelled=True)
        row = receivables_aging()['rows'][0]
        self.assertEqual(row['buckets']['90_plus'], 0)
        self.assertEqual(row['buckets']['31_60'], 15000)
        self.assertEqual(row['owed_on_sales'], 15000)

    def test_unallocated_payment_shows_as_credit(self):
        from app.models.customers import Payment
        from app.services.receivables import receivables_aging
        Payment.objects.create(customer=self.jane, amount=5000, payment_method=self.cash, store=self.store)
        row = receivables_aging()['rows'][0]
        self.assertEqual((row['owed_on_sales'], row['credit'], row['balance']), (75000, 5000, 70000))

    def test_store_filter_and_walk_in_row(self):
        from app.services.receivables import receivables_aging
        self.sale(3000, customer=None)
        rows = receivables_aging(store=self.other_store)['rows']
        self.assertEqual([(r['customer'], r['owed_on_sales']) for r in rows], [(self.jane, 10000)])
        names = {(r['customer'].name if r['customer'] else None): r['owed_on_sales'] for r in receivables_aging()['rows']}
        self.assertEqual(names, {'Jane': 75000, None: 3000})

    def test_statement_running_and_opening_balance(self):
        from datetime import timedelta
        from django.utils import timezone
        from app.services.receivables import customer_statement
        self.pay(30000)
        st = customer_statement(self.jane)
        self.assertEqual([l['balance'] for l in st['lines']], [40000, 65000, 75000, 45000])
        self.assertEqual(st['closing'], self.jane.__class__.objects.get(pk=self.jane.pk).balance)
        st = customer_statement(self.jane, start=timezone.localdate() - timedelta(days=50),
                                end=timezone.localdate() - timedelta(days=1))
        self.assertEqual(st['opening'], 40000)
        self.assertEqual([l['debit'] for l in st['lines']], [25000, 10000])
        self.assertEqual(st['closing'], 75000)

    def test_pages(self):
        self.pay(1000)
        r = self.client.get(reverse('receivables'))
        self.assertContains(r, 'Jane')
        self.assertContains(r, '39,000')
        self.assertEqual(self.client.get(reverse('receivables'), {'store': self.other_store.pk}).status_code, 200)
        r = self.client.get(reverse('customer_statement', args=[self.jane.pk]), {'start': '2020-01-01'})
        self.assertContains(r, 'Opening balance')
        self.assertContains(r, self.s1.receipt_no)
        self.assertContains(self.client.get(reverse('customer_detail', args=[self.jane.pk])),
                            reverse('customer_statement', args=[self.jane.pk]))
        self.assertContains(self.client.get(reverse('index_page')), reverse('receivables'))


class ProfitExportTests(TestCase):
    """The Financial Report's Export CSV / Excel / PDF buttons (app/views/reports/profit_export.py)."""

    def setUp(self):
        from app.models.expense import Expense, ExpenseCategory
        self.user = User.objects.create_superuser('p', 'p@example.com', 'pw')
        self.client.force_login(self.user)
        store = StoreLocation.objects.create(name='Main')
        Expense.objects.create(store=store, category=ExpenseCategory.objects.create(name='Rent'),
                               amount=30000, user='p')
        from django.utils import timezone
        today = timezone.localdate()
        self.q = {'date_range': f'{today:%Y}-01-01 - {today:%Y}-12-31'}
        self.year = f'{today:%Y}'

    def test_csv_has_statement_lines(self):
        r = self.client.get(reverse('export_profit_report', args=['csv']), self.q)
        self.assertEqual(r.status_code, 200)
        text = r.content.decode('utf-8-sig')
        self.assertIn('Expense: Rent,-30000', text)
        self.assertIn('Net profit,-30000', text)
        self.assertIn(f'filename="profit_and_loss_{self.year}0101_{self.year}1231.csv"', r['Content-Disposition'])

    def test_excel_and_pdf(self):
        import io
        import openpyxl
        r = self.client.get(reverse('export_profit_report', args=['excel']), self.q)
        ws = openpyxl.load_workbook(io.BytesIO(r.content)).active
        self.assertIn(('Net profit', -30000, '0.0%'), [row[:3] for row in ws.iter_rows(values_only=True)])
        r = self.client.get(reverse('export_profit_report', args=['pdf']), self.q)
        self.assertEqual(r['Content-Type'], 'application/pdf')
        self.assertTrue(r.content.startswith(b'%PDF'))
        self.assertEqual(self.client.get('/finance/reports/export/docx/').status_code, 404)


class SalesReturnTests(TestCase):
    """Sales returns (app/services/sales_returns.py)."""

    def setUp(self):
        from app.models.customers import Customer
        from app.models.finance import PaymentMethod
        self.user = User.objects.create_superuser('rt', 'rt@example.com', 'pw')
        self.client.force_login(self.user)
        self.piece = UnitOfMeasure.objects.create(name='Piece', abbreviation='pc')
        self.carton = UnitOfMeasure.objects.create(name='Carton', abbreviation='ctn')
        self.p = Product.objects.create(name='Sugar')
        ProductUnitPrice.objects.create(product=self.p, unit=self.piece, conversion_factor=1, price=100)
        ProductUnitPrice.objects.create(product=self.p, unit=self.carton, conversion_factor=10, price=1000)
        self.store = StoreLocation.objects.create(name='Alpha')
        Inventory.objects.create(product=self.p, store=self.store, quantity_in_stock=100)
        InventoryBatch.objects.create(product=self.p, store=self.store, quantity=100, remaining_quantity=100,
                                      unit_cost=50)
        self.cash = PaymentMethod.objects.create(name='Cash', is_default=True)
        self.jane = Customer.objects.create(name='Jane')

    def sale(self, paid, customer=True, cartons=3):
        total = cartons * 1000
        s = Sales.objects.create(store=self.store, recorded_by=self.user, total_amount=total, amount_paid=paid,
                                 balance=total - paid, payment_method=self.cash,
                                 customer=self.jane if customer else None)
        self.item = SalesItem.objects.create(order=s, product=self.p, unit=self.carton, quantity=cartons,
                                             sale_price=1000)
        if customer and paid:                            # what recording a sale writes for the payment
            from app.models.customers import Payment
            Payment.objects.create(customer=self.jane, amount=paid, payment_method=self.cash,
                                   reference=s.receipt_no)
        return s

    def stock(self):
        return Inventory.objects.get(product=self.p, store=self.store).quantity_in_stock

    def ret(self, sale, qty, restock=True, **kw):
        from app.services.sales_returns import create_return
        kw.setdefault('refund_method', self.cash)
        return create_return(sale, [(self.item, qty, restock)], user='rt', **kw)

    def test_paid_sale_refund_puts_stock_back(self):
        from app.models.finance import CashFlow
        sale = self.sale(paid=3000)
        self.assertEqual(self.stock(), 70)
        r = self.ret(sale, 1)
        self.assertEqual((r.total, r.applied_to_sale, r.refund_amount, r.credit_amount), (1000, 0, 1000, 0))
        self.assertEqual(self.stock(), 80)
        self.assertTrue(StockMovement.objects.filter(transaction_type='Returned', quantity=10).exists())
        cf = CashFlow.objects.get(source='sales_return')
        self.assertEqual((cf.amount, cf.transaction_type), (-1000, 'REFUND'))
        self.jane.refresh_from_db()
        self.assertEqual(self.jane.balance, 0)          # ledger: -1000 return, +1000 refund

    def test_unpaid_sale_return_reduces_what_is_owed(self):
        from app.models.finance import CashFlow
        sale = self.sale(paid=1000)                      # owes 2000
        r = self.ret(sale, 1)
        sale.refresh_from_db()
        self.assertEqual((r.applied_to_sale, r.refund_amount, sale.balance), (1000, 0, 1000))
        self.assertFalse(CashFlow.objects.filter(source='sales_return').exists())
        self.jane.refresh_from_db()
        self.assertEqual(self.jane.balance, 1000)

    def test_rest_kept_as_credit_and_damaged_not_restocked(self):
        sale = self.sale(paid=2500)                      # owes 500
        r = self.ret(sale, 2, restock=False, settle='credit')
        self.assertEqual((r.applied_to_sale, r.refund_amount, r.credit_amount), (500, 0, 1500))
        self.assertEqual(self.stock(), 70)
        self.jane.refresh_from_db()
        self.assertEqual(self.jane.balance, -1500)

    def test_limits(self):
        from django.core.exceptions import ValidationError
        sale = self.sale(paid=3000)
        self.ret(sale, 2)
        with self.assertRaises(ValidationError):
            self.ret(sale, 2)                            # only 1 left
        walk_in = self.sale(paid=3000, customer=False)
        with self.assertRaises(ValidationError):
            self.ret(walk_in, 1, settle='credit')        # no customer to hold credit
        with self.assertRaises(ValidationError):
            self.ret(walk_in, 1, refund_method=None)

    def test_delete_undoes_everything(self):
        from app.models.customers import CustomerLedger
        from app.models.finance import CashFlow
        from app.services.sales_returns import delete_return
        sale = self.sale(paid=1500)
        r = self.ret(sale, 2)                            # 1500 off the sale, 500 refunded
        delete_return(r)
        sale.refresh_from_db()
        self.jane.refresh_from_db()
        self.assertEqual((self.stock(), sale.balance, self.jane.balance), (70, 1500, 1500))
        self.assertFalse(CashFlow.objects.filter(source='sales_return').exists())
        self.assertFalse(CustomerLedger.objects.filter(description__contains='return').exists())

    def test_profit_nets_out_returns(self):
        from django.utils import timezone
        from app.services.profit import profit_and_loss
        sale = self.sale(paid=3000)
        self.ret(sale, 1)                                # restocked: revenue -1000, cost -500
        self.ret(sale, 1, restock=False)                 # damaged: revenue -1000, cost stays
        po = PurchaseOrder.objects.create(supplier=Supplier.objects.create(name='S'), store=self.store,
                                          status='PENDING', recorded_by='rt')
        PurchaseOrderItem.objects.create(order=po, product=self.p, unit=self.carton, quantity=1, unit_cost=500)
        today = timezone.localdate()
        pnl = profit_and_loss(today, today)
        self.assertEqual((pnl['total_revenue'], pnl['total_returns'], pnl['total_cogs']), (1000, 2000, 1000))

    def test_ledger_rebuild_keeps_returns(self):
        from django.core.management import call_command
        sale = self.sale(paid=3000)
        self.ret(sale, 1, settle='credit')               # nothing owed: 1000 credit
        call_command('rebuild_customer_ledgers', stdout=__import__('io').StringIO())
        self.jane.refresh_from_db()
        self.assertEqual(self.jane.balance, -1000)

    def test_pages_and_guards(self):
        sale = self.sale(paid=3000)
        self.assertEqual(self.client.get(reverse('sales_return_create', args=[sale.pk])).status_code, 200)
        r = self.client.post(reverse('sales_return_create', args=[sale.pk]), {
            f'qty_{self.item.pk}': '1', f'restock_{self.item.pk}': 'on', 'settle': 'refund',
            'refund_method': self.cash.pk, 'date': '', 'reason': 'Torn bag'})
        self.assertRedirects(r, reverse('sales_detail', args=[sale.pk]), fetch_redirect_response=False)
        self.assertEqual(self.stock(), 80)
        self.assertContains(self.client.get(reverse('sales_return_list')), 'Torn bag')
        self.assertContains(self.client.get(reverse('sales_detail', args=[sale.pk])), 'RET')
        self.assertRedirects(self.client.get(reverse('sales_return_list'), {'receipt': sale.receipt_no}),
                             reverse('sales_return_create', args=[sale.pk]), fetch_redirect_response=False)
        # a sale with returns can't be cancelled or deleted
        self.client.post(reverse('cancel_sale', args=[sale.pk]), {'reason': 'x'})
        self.client.post(reverse('sales_delete_view', args=[sale.pk]))
        sale.refresh_from_db()
        self.assertFalse(sale.is_cancelled)
        self.assertEqual(self.stock(), 80)


class ProfitAndLossMenuTests(TestCase):
    def test_finance_menu_links_profit_and_loss(self):
        self.client.force_login(User.objects.create_superuser('m', 'm@example.com', 'pw'))
        r = self.client.get(reverse('index_page'))
        self.assertContains(r, 'Profit &amp; Loss')
        self.assertContains(r, reverse('financial_details'))
        self.assertEqual(self.client.get(reverse('financial_details')).status_code, 200)


class AccountingFixture(TestCase):
    """A store, Sugar costing 60 a piece, cash and mobile money, a customer and a received purchase order."""

    def setUp(self):
        from app.models.customers import Customer
        from app.models.finance import PaymentMethod
        self.user = User.objects.create_superuser('ac', 'ac@example.com', 'pw')
        self.client.force_login(self.user)
        self.piece = UnitOfMeasure.objects.create(name='Piece', abbreviation='pc')
        self.p = Product.objects.create(name='Sugar')
        ProductUnitPrice.objects.create(product=self.p, unit=self.piece, conversion_factor=1, price=100)
        self.store = StoreLocation.objects.create(name='Main')
        self.cash = PaymentMethod.objects.create(name='Cash', is_default=True)
        self.momo = PaymentMethod.objects.create(name='Mobile Money')
        self.jane = Customer.objects.create(name='Jane')
        self.supplier = Supplier.objects.create(name='Acme')
        # 10 received at 60 each: cost 60 per piece
        self.po = PurchaseOrder.objects.create(supplier=self.supplier, store=self.store, status='RECEIVED',
                                               recorded_by='ac', total_cost=600, amount_paid=200,
                                               payment_method=self.cash)
        PurchaseOrderItem.objects.create(order=self.po, product=self.p, unit=self.piece, quantity=10, unit_cost=60)
        # Stock on hand without an opening-stock posting, so inventory starts at the 600 received
        inv = Inventory.objects.create(product=self.p, store=self.store, quantity_in_stock=0)
        Inventory.objects.filter(pk=inv.pk).update(quantity_in_stock=10)

    def bal(self, key_or_account):
        from app.services import accounting as A
        acc = A.account(key_or_account) if isinstance(key_or_account, str) else key_or_account
        d, c = A.account_balances().get(acc.pk, (0, 0))
        return A.signed_balance(acc, d, c)

    def balanced(self):
        from app.services.accounting import trial_balance
        tb = trial_balance()
        self.assertTrue(tb['balanced'], tb)
        return tb

    def sale(self, qty, price, paid, customer=None, method=None):
        s = Sales.objects.create(store=self.store, recorded_by=self.user, total_amount=qty * price, amount_paid=paid,
                                 balance=qty * price - paid, payment_method=method or self.cash, customer=customer)
        SalesItem.objects.create(order=s, product=self.p, unit=self.piece, quantity=qty, sale_price=price)
        return s



class AccountingTests(AccountingFixture):
    """Double-entry postings (app/services/accounting.py)."""

    def test_purchase_and_supplier_payment(self):
        from app.services import accounting as A
        from app.services.payables import record_supplier_payment
        self.assertEqual(self.bal('inventory'), 600)
        self.assertEqual(self.bal('payables'), 400)
        self.assertEqual(self.bal(A.method_account(self.cash)), -200)
        record_supplier_payment(self.supplier, 400, self.momo, store=self.store)
        self.assertEqual(self.bal('payables'), 0)
        self.assertEqual(self.bal(A.method_account(self.momo)), -400)
        self.balanced()

    def test_credit_sale_cost_and_later_payment(self):
        from app.services import accounting as A
        from app.services.customer_transactions import allocate_bulk_payment_to_sales
        self.sale(4, 100, paid=100, customer=self.jane)
        self.assertEqual(self.bal('sales'), 400)
        self.assertEqual(self.bal('cogs'), 240)                  # 4 x 60
        self.assertEqual(self.bal('inventory'), 360)
        self.assertEqual(self.bal('receivables'), 300)
        allocate_bulk_payment_to_sales(self.jane, 300, self.momo, store=self.store)
        self.assertEqual(self.bal('receivables'), 0)
        self.assertEqual(self.bal(A.method_account(self.momo)), 300)
        self.assertEqual(self.bal(A.method_account(self.cash)), -100)   # -200 PO + 100 at sale
        ar_lines = A.account('receivables').lines.exclude(customer=self.jane)
        self.assertFalse(ar_lines.exists())                     # every receivable line names Jane
        self.balanced()

    def test_cancelled_sale_reverses(self):
        s = self.sale(2, 100, paid=200)
        s.cancel_sale(self.user, 'mistake')
        for key, expected in (('sales', 0), ('receivables', 0), ('cogs', 0), ('inventory', 600)):
            self.assertEqual(self.bal(key), expected, key)
        self.balanced()

    def test_return_expense_bank_adjustment_opening(self):
        from app.models.expense import Expense, ExpenseCategory
        from app.models.finance import BankAccount, BankTransaction
        from app.services import accounting as A
        from app.services.sales_returns import create_return
        s = self.sale(3, 100, paid=300)
        create_return(s, [(s.items.first(), 1, True)], refund_method=self.cash)
        self.assertEqual(self.bal('sales_returns'), -100)       # contra income: a debit balance
        self.assertEqual(self.bal('cogs'), 120)                 # 180 - 60 put back
        rent = ExpenseCategory.objects.create(name='Rent')
        Expense.objects.create(store=self.store, category=rent, amount=50, user='ac', payment_method=None)
        self.assertEqual(self.bal(A.expense_account(rent)), 50)
        self.assertEqual(self.bal('cash_unrecorded'), -50)
        bank = BankAccount.objects.create(name='Main', account_number='1', bank_name='X', opening_balance=1000)
        BankTransaction.objects.create(bank_account=bank, store=self.store, amount=150, transaction_type='DEPOSIT',
                                       money_source='TILL', user='ac')
        BankTransaction.objects.create(bank_account=bank, store=self.store, amount=500, transaction_type='DEPOSIT',
                                       money_source='EXTERNAL', user='ac')
        BankTransaction.objects.create(bank_account=bank, store=self.store, amount=5, transaction_type='CHARGE',
                                       user='ac')
        self.assertEqual(self.bal(A.bank_account_ledger(bank)), 1645)
        self.assertEqual(self.bal('opening_equity'), 1000)
        self.assertEqual(self.bal('capital'), 500)
        self.assertEqual(self.bal('bank_charges'), 5)
        self.assertEqual(self.bal(A.method_account(self.cash)), -200 + 300 - 100 - 150)
        StockAdjustment.objects.create(store=self.store, product=self.p, quantity_change=-2, unit_cost=60,
                                       created_by=self.user, status='applied', reason='Broken')
        self.assertEqual(self.bal('stock_adjustments'), 120)
        self.balanced()

    def test_rebuild_matches_live_postings(self):
        from app.services import accounting as A
        self.sale(2, 100, paid=50, customer=self.jane)
        self.sale(1, 100, paid=100, method=self.momo)
        before = {r['account'].code: (r['debit'], r['credit']) for r in self.balanced()['rows']}
        A.rebuild_all()
        after = {r['account'].code: (r['debit'], r['credit']) for r in self.balanced()['rows']}
        self.assertEqual(before, after)

    def test_manual_entry_rules(self):
        from datetime import date
        from django.core.exceptions import ValidationError
        from app.services import accounting as A
        cash, capital = A.method_account(self.cash), A.account('capital')
        with self.assertRaises(ValidationError):
            A.save_manual_entry([(cash, 100, 0, ''), (capital, 0, 90, '')], date(2026, 1, 1))
        with self.assertRaises(ValidationError):
            A.save_manual_entry([(cash, 100, 0, '')], date(2026, 1, 1))
        entry = A.save_manual_entry([(cash, 100, 0, ''), (capital, 0, 100, '')], date(2026, 1, 1), reference='CAP')
        self.assertEqual(self.bal('capital'), 100)
        A.rebuild_all()                                          # manual entries survive a rebuild
        self.assertEqual(self.bal('capital'), 100)
        auto = A.account('payables').lines.first().entry
        self.client.post(reverse('journal_entry_delete', args=[auto.pk]))
        self.assertTrue(auto.__class__.objects.filter(pk=auto.pk).exists())
        self.client.post(reverse('journal_entry_delete', args=[entry.pk]))
        self.assertEqual(self.bal('capital'), 0)

    def test_pages(self):
        from app.services import accounting as A
        cash, capital = A.method_account(self.cash), A.account('capital')
        r = self.client.post(reverse('journal_entry_new'), {
            'date': '2026-01-02', 'reference': 'OPEN', 'description': 'Opening float', 'line_count': '3',
            'account_0': cash.pk, 'debit_0': '5000', 'credit_0': '', 'memo_0': '',
            'account_1': capital.pk, 'debit_1': '', 'credit_1': '5000', 'memo_1': '',
            'account_2': '', 'debit_2': '', 'credit_2': '', 'memo_2': ''})
        self.assertEqual(r.status_code, 302)
        self.assertEqual(self.bal('capital'), 5000)
        for name, args in (('chart_of_accounts', []), ('journal', []), ('trial_balance', []),
                           ('journal_entry_new', []), ('account_ledger', [cash.pk])):
            with self.subTest(name=name):
                self.assertEqual(self.client.get(reverse(name, args=args)).status_code, 200)
        self.assertContains(self.client.get(reverse('trial_balance')), 'Debits and credits agree')
        self.assertContains(self.client.get(reverse('journal'), {'source': 'manual'}), 'Opening float')
        self.client.post(reverse('chart_of_accounts'), {'code': '1500', 'name': 'Equipment', 'type': 'ASSET'})
        self.assertContains(self.client.get(reverse('chart_of_accounts')), 'Equipment')
        self.assertContains(self.client.get(reverse('index_page')), reverse('trial_balance'))


class FinancialStatementTests(AccountingFixture):
    """Balance sheet and profit and loss from the journal."""

    def test_profit_and_loss_and_balance_sheet_agree(self):
        from datetime import date
        from app.models.expense import Expense, ExpenseCategory
        from app.services import accounting as A
        self.sale(4, 100, paid=100, customer=self.jane)                      # Jane owes 300
        bob = self.jane.__class__.objects.create(name='Bob')
        self.sale(1, 100, paid=250, customer=bob)                            # Bob paid 150 ahead
        Expense.objects.create(store=self.store, category=ExpenseCategory.objects.create(name='Rent'),
                               amount=30, user='ac', payment_method=self.cash)
        pl = A.income_statement(date(2000, 1, 1), date(2100, 1, 1))
        self.assertEqual(pl['revenue'], 500)
        self.assertEqual(pl['cost'], 300)                                   # 5 x 60
        self.assertEqual(pl['gross_profit'], 200)
        self.assertEqual(pl['net_profit'], 170)
        bs = A.balance_sheet()
        self.assertTrue(bs['balanced'])
        labels = {r['label']: r['amount'] for r in bs['assets'] + bs['liabilities'] + bs['equity']}
        self.assertEqual(labels['Accounts receivable'], 300)
        self.assertEqual(labels['Customer credit (paid in advance)'], 150)
        self.assertEqual(labels['Accounts payable'], 400)                   # PO 600 less 200 paid
        self.assertEqual(labels['Profit to date (not yet closed)'], 170)
        self.assertEqual(labels['Inventory'], 300)

    def test_pages_and_exports(self):
        self.sale(2, 100, paid=200)
        r = self.client.get(reverse('balance_sheet'))
        self.assertContains(r, 'Assets equal liabilities plus equity')
        r = self.client.get(reverse('income_statement'), {'start': '2000-01-01', 'end': '2100-01-01'})
        self.assertContains(r, 'Gross profit')
        self.assertContains(r, '>80<')                                       # 200 - 120
        for view in ('balance_sheet', 'income_statement'):
            for fmt, ctype in (('csv', 'text/csv'), ('excel', 'spreadsheetml'), ('pdf', 'application/pdf')):
                with self.subTest(view=view, fmt=fmt):
                    r = self.client.get(reverse(view), {'export': fmt})
                    self.assertEqual(r.status_code, 200)
                    self.assertIn(ctype, r['Content-Type'])
        menu = self.client.get(reverse('index_page'))
        self.assertContains(menu, reverse('income_statement'))
        self.assertContains(menu, reverse('balance_sheet'))


class FinanceControlsTests(AccountingFixture):
    """Closing date and audit trail (app/services/controls.py)."""

    def setUp(self):
        super().setUp()
        from datetime import date, timedelta
        from app.services import controls
        self.today = date.today()
        self.old = self.today - timedelta(days=40)
        self.closed = self.today - timedelta(days=30)
        self.controls = controls

    def lock(self):
        self.controls.set_lock_date(self.closed, 'ac')

    def test_closed_period_refuses_changes(self):
        from app.models.expense import Expense
        from app.services.controls import PeriodLocked
        from django.db import transaction
        exp = Expense.objects.create(store=self.store, amount=50, user='ac', date=self.old)
        self.lock()
        with self.assertRaises(PeriodLocked), transaction.atomic():
            Expense.objects.create(store=self.store, amount=10, user='ac', date=self.old)
        exp.amount = 60
        with self.assertRaises(PeriodLocked), transaction.atomic():
            exp.save()
        exp.refresh_from_db()
        exp.description = 'just a note'                      # not an accounting change
        exp.save()
        exp.date = self.today                                # moving it out of the closed period
        with self.assertRaises(PeriodLocked), transaction.atomic():
            exp.save()
        with self.assertRaises(PeriodLocked), transaction.atomic():
            Expense.objects.get(pk=exp.pk).delete()
        Expense.objects.create(store=self.store, amount=10, user='ac', date=self.today)   # open period: fine

    def test_refused_change_becomes_a_message(self):
        """A view hitting the closing date redirects back with the reason (JSON for AJAX calls)."""
        from django.contrib.messages import get_messages
        from django.contrib.messages.storage.fallback import FallbackStorage
        from django.contrib.sessions.backends.db import SessionStore
        from django.test import RequestFactory
        from app.middleware import FinanceControlsMiddleware
        from app.services.controls import PeriodLocked
        mw = FinanceControlsMiddleware(lambda r: None)
        request = RequestFactory().post('/expenses/1/delete/', HTTP_REFERER='/expenses/')
        request.session = SessionStore()
        request._messages = FallbackStorage(request)
        r = mw.process_exception(request, PeriodLocked('The books are closed up to 01 Nov 2026.'))
        self.assertEqual((r.status_code, r.url), (302, '/expenses/'))
        self.assertIn('books are closed', ' '.join(str(m) for m in get_messages(request)))
        ajax = RequestFactory().post('/x/', HTTP_X_REQUESTED_WITH='XMLHttpRequest')
        r = mw.process_exception(ajax, PeriodLocked('closed'))
        self.assertEqual(r.status_code, 400)
        self.assertIsNone(mw.process_exception(request, ValueError('other errors are left alone')))

    def test_day_to_day_work_on_old_records_still_works(self):
        from app.services.customer_transactions import allocate_bulk_payment_to_sales
        s = self.sale(4, 100, paid=100, customer=self.jane)
        Sales.objects.filter(pk=s.pk).update(sale_date=self.old)
        self.lock()
        allocate_bulk_payment_to_sales(self.jane, 300, self.momo, store=self.store)   # paying an old invoice
        s.refresh_from_db()
        self.assertEqual(s.balance, 0)
        s.cancel_sale(self.user, 'customer returned everything')                     # reversal posts today
        s.refresh_from_db()
        self.assertTrue(s.is_cancelled)
        self.assertTrue(self.balanced())

    def test_old_order_received_today_posts_today(self):
        from app.models.accounting import JournalEntry
        po = PurchaseOrder.objects.create(supplier=self.supplier, store=self.store, status='PENDING',
                                          recorded_by='ac', total_cost=120, amount_paid=0)
        PurchaseOrderItem.objects.create(order=po, product=self.p, unit=self.piece, quantity=2, unit_cost=60)
        PurchaseOrder.objects.filter(pk=po.pk).update(purchase_date=self.old)
        self.lock()
        po.refresh_from_db()
        po.status = 'RECEIVED'
        po.save()
        po.apply_stock_status()
        entries = {e.date: e for e in JournalEntry.objects.filter(source='purchase', source_id=po.pk)}
        self.assertIn(self.today, entries)
        self.assertNotIn(self.old, entries)
        self.assertTrue(self.balanced())

    def test_manual_entry_in_closed_period(self):
        from app.services import accounting as A
        from app.services.controls import PeriodLocked
        from django.db import transaction
        self.lock()
        with self.assertRaises(PeriodLocked), transaction.atomic():
            A.save_manual_entry([(A.account('suspense'), 5, 0, ''), (A.account('capital'), 0, 5, '')], self.old)
        A.save_manual_entry([(A.account('suspense'), 5, 0, ''), (A.account('capital'), 0, 5, '')], self.today)

    def test_closing_date_page(self):
        from app.models.accounting import BooksLock
        clerk = User.objects.create_user('clerk', 'c@example.com', 'pw')
        self.client.force_login(clerk)
        self.assertEqual(self.client.get(reverse('books_lock')).status_code, 403)
        self.assertEqual(self.client.get(reverse('audit_log')).status_code, 403)
        self.client.force_login(self.user)
        self.client.post(reverse('books_lock'), {'lock_date': str(self.today)})       # today is still open
        self.assertIsNone(BooksLock.objects.filter(pk=1).values_list('lock_date', flat=True).first())
        self.client.post(reverse('books_lock'), {'lock_date': str(self.closed), 'note': 'Sent to accountant'})
        self.assertEqual(BooksLock.objects.get(pk=1).lock_date, self.closed)
        r = self.client.get(reverse('books_lock'))
        self.assertContains(r, 'Books are closed up to')
        self.assertContains(r, 'Changes to the closing date')
        self.client.post(reverse('books_lock'), {'lock_date': ''})
        self.assertIsNone(BooksLock.objects.get(pk=1).lock_date)

    def test_audit_trail(self):
        from app.models.accounting import AuditLog
        from app.models.expense import Expense, ExpenseCategory
        self.controls.set_current_user(self.user)
        try:
            exp = Expense.objects.create(store=self.store, amount=50, user='ac', payment_method=self.cash,
                                         category=ExpenseCategory.objects.create(name='Fuel'))
            exp.amount = 75
            exp.save()
            exp.save()                                       # nothing changed: no entry
            exp.delete()
        finally:
            self.controls.set_current_user(None)
        logs = list(AuditLog.objects.filter(model='Expense').order_by('id'))
        self.assertEqual([l.action for l in logs], ['create', 'update', 'delete'])
        self.assertEqual({l.username for l in logs}, {'ac'})
        self.assertEqual(logs[1].changes, {'Amount': ['50', '75']})
        self.assertEqual(logs[0].changes['Category'][1], 'Fuel')
        r = self.client.get(reverse('audit_log'), {'model': 'Expense'})
        self.assertContains(r, '50 &rarr; 75')


from django.test import TransactionTestCase  # noqa: E402


class ClosingDateRequestTests(TransactionTestCase):
    """A real request refused by the closing date, in autocommit mode as in production."""

    def test_delete_in_closed_period_is_refused_with_a_message(self):
        from datetime import date, timedelta
        from app.models.expense import Expense
        from app.services import controls
        user = User.objects.create_superuser('tx', 'tx@example.com', 'pw')
        self.client.force_login(user)
        store = StoreLocation.objects.create(name='Main')
        exp = Expense.objects.create(store=store, amount=50, user='tx', date=date.today() - timedelta(days=40))
        controls.set_lock_date(date.today() - timedelta(days=30), 'tx')
        r = self.client.post(reverse('delete_expense_page', args=[exp.pk]), HTTP_REFERER='/expenses/')
        self.assertEqual((r.status_code, r['Location']), (302, '/expenses/'))
        self.assertTrue(Expense.objects.filter(pk=exp.pk).exists())
        self.assertContains(self.client.get(reverse('expense_list')), 'books are closed up to')
        r = self.client.post(reverse('delete_expense_page', args=[exp.pk]), HTTP_X_REQUESTED_WITH='XMLHttpRequest')
        self.assertEqual(r.status_code, 400)
        self.assertTrue(Expense.objects.filter(pk=exp.pk).exists())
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

    def test_blend_is_returned_whole_and_not_restocked(self):
        from app.services.sales_returns import create_return, returnable_lines
        from app.services import accounting
        self.record([self.blend((self.dior, 4), (self.ck, 2))], total=25000)
        sale = Sales.objects.get()
        lines = returnable_lines(sale)
        self.assertEqual([l['item'].is_blend for l in lines], [True])     # ingredients not listed
        create_return(sale, [(lines[0]['item'], 1, True)], refund_method=self.cash)
        self.assertEqual((self.stock(self.dior), self.stock(self.ck), self.stock(self.bottle)), (496, 498, 9))
        self.assertFalse(sale.returns.get().items.get().restock)
        tb = accounting.trial_balance()
        self.assertEqual(tb['total_debit'], tb['total_credit'])

    def test_blend_sale_posts_its_price_as_revenue(self):
        from django.db.models import Sum
        from app.models.accounting import JournalLine
        from app.services.accounting import account
        self.record([self.blend((self.dior, 4), (self.ck, 2))], total=25000)
        sales = JournalLine.objects.filter(account=account('sales')).aggregate(s=Sum('credit'))['s']
        self.assertEqual(sales, 25000)


class VatTests(AccountingFixture):
    """VAT: prices include VAT; output VAT on sales, input VAT on purchases (app/services/vat.py)."""

    def register(self, rate=18):
        from app.models.organization import OrganizationSetting
        org = OrganizationSetting.load()
        org.vat_registered, org.vat_rate = True, rate
        org.save()

    def test_no_vat_when_not_registered(self):
        s = self.sale(2, 118, 236)
        self.assertIsNone(s.vat_rate)
        self.assertEqual(s.vat_total, 0)
        self.assertEqual(self.bal('vat'), 0)
        self.assertEqual(self.bal('sales'), 236)

    def test_sale_splits_out_its_vat(self):
        self.register()
        s = self.sale(2, 118, 236)
        s.refresh_from_db()
        self.assertEqual((s.vat_rate, s.vat_total), (18, 36))
        self.assertEqual((self.bal('sales'), self.bal('vat')), (200, 36))
        self.balanced()
        from datetime import timedelta
        from django.utils import timezone
        from app.services.profit import profit_and_loss
        today = timezone.localdate()
        self.assertEqual(profit_and_loss(today - timedelta(days=1), today)['total_revenue'], 200)

    def test_exempt_product_and_rate_kept_per_sale(self):
        self.register()
        Product.objects.filter(pk=self.p.pk).update(vat_exempt=True)
        self.p.refresh_from_db()
        self.assertEqual(self.sale(1, 100, 100).vat_total, 0)
        Product.objects.filter(pk=self.p.pk).update(vat_exempt=False)
        self.p.refresh_from_db()
        first = self.sale(1, 118, 118)
        self.register(rate=10)
        first.refresh_from_db()
        self.assertEqual((first.vat_rate, first.vat_total), (18, 18))   # the rate of its day
        self.assertEqual(self.sale(1, 110, 110).vat_total, 10)

    def test_cancel_and_return_take_the_vat_back(self):
        from app.services.sales_returns import create_return
        self.register()
        s = self.sale(2, 118, 236)
        create_return(s, [(s.items.get(), 1, True)], refund_method=self.cash)
        self.assertEqual(self.bal('vat'), 18)
        s2 = self.sale(1, 118, 118)
        s2.cancel_sale(self.user, 'test')
        self.assertEqual(self.bal('vat'), 18)
        self.balanced()

    def test_purchase_input_vat(self):
        from app.services import accounting as A
        self.register()
        PurchaseOrder.objects.filter(pk=self.po.pk).update(vat_amount=108)
        self.po.refresh_from_db()
        self.po.update_total_cost()
        self.assertEqual(self.po.total_cost, 708)
        A.sync_purchase(self.po)
        self.assertEqual((self.bal('inventory'), self.bal('vat'), self.bal('payables')), (600, -108, 508))
        self.balanced()

    def test_vat_return_page(self):
        from datetime import timedelta
        from django.utils import timezone
        from app.services import accounting as A
        from app.services.vat import vat_return
        self.register()
        PurchaseOrder.objects.filter(pk=self.po.pk).update(vat_amount=10)
        self.po.refresh_from_db()
        self.po.update_total_cost()
        A.sync_purchase(self.po)
        self.sale(2, 118, 236)
        today = timezone.localdate()
        r = vat_return(today - timedelta(days=30), today)
        self.assertEqual((r['output_vat'], r['input_vat'], r['net_vat'], r['owed_after']), (36, 10, 26, 26))
        page = self.client.get(reverse('vat_return'))
        self.assertEqual(page.status_code, 200)
        self.assertContains(page, 'VAT payable for the period')
        self.assertEqual(self.client.get(reverse('vat_return') + '?export=csv').status_code, 200)

    def test_settings_form_checks_the_rate(self):
        from app.forms.organization_form import OrganizationSettingForm
        from app.models.organization import OrganizationSetting
        form = OrganizationSettingForm(instance=OrganizationSetting.load())
        data = {k: v for k, v in form.initial.items() if k != 'organization_logo' and v is not None}
        data.update(vat_registered='on', vat_rate='150')
        form = OrganizationSettingForm(data, instance=OrganizationSetting.load())
        self.assertFalse(form.is_valid())
        self.assertIn('vat_rate', form.errors)


class CashFlowStatementTests(AccountingFixture):
    """Cash flow statement from the journal (app/services/cash_flow_statement.py)."""

    def test_flows_explain_the_change_in_cash(self):
        from datetime import timedelta
        from app.models.expense import ExpenseCategory
        from app.models.finance import BankAccount, BankTransaction
        from django.utils import timezone
        from app.models.expense import Expense
        from app.services.cash_flow_statement import cash_flow_statement  # noqa
        PaymentMethod = type(self.cash)
        PaymentMethod.objects.create(name='Bank')
        fuel = ExpenseCategory.objects.create(name='Fuel')
        self.sale(3, 100, 300)                                        # +300 customers
        Expense.objects.create(store=self.store, amount=50, user='b', payment_method=self.cash, category=fuel)
        bank = BankAccount.objects.create(name='Main', account_number='1', bank_name='DFCU')
        BankTransaction.objects.create(bank_account=bank, store=self.store, amount=1000,
                                       transaction_type='DEPOSIT', money_source='EXTERNAL', user='b')   # capital
        BankTransaction.objects.create(bank_account=bank, store=self.store, amount=100,
                                       transaction_type='DEPOSIT', money_source='TILL', user='b')       # internal
        today = timezone.localdate()
        r = cash_flow_statement(today - timedelta(days=30), today)
        flows = {row['label']: row['amount'] for s in r['sections'] for row in s['rows']}
        self.maxDiff = None
        self.assertEqual(flows, {'Received from customers': 300, 'Paid to suppliers': -200,
                                 'Fuel': -50, "Owner's capital brought in": 1000})
        self.assertEqual((r['opening_cash'], r['net_change'], r['closing_cash']), (0, 1050, 1050))
        self.assertTrue(r['balanced'])
        page = self.client.get(reverse('cash_flow_statement'))
        self.assertContains(page, 'Cash at the end')
        self.assertEqual(self.client.get(reverse('cash_flow_statement') + '?export=pdf').status_code, 200)


class BankToolsTests(AccountingFixture):
    """Bank statements, linked transfers, payment purposes and reconciliation (app/services/bank.py)."""

    def setUp(self):
        super().setUp()
        from app.models.finance import BankAccount, PaymentMethod
        PaymentMethod.objects.create(name='Bank')
        self.dfcu = BankAccount.objects.create(name='DFCU', account_number='1', bank_name='DFCU', opening_balance=1000)
        self.stanbic = BankAccount.objects.create(name='Stanbic', account_number='2', bank_name='Stanbic')

    def tx(self, bank_account, kind, amount, days_ago=0, **kw):
        from datetime import timedelta
        from django.utils import timezone
        from app.models.finance import BankTransaction
        return BankTransaction.objects.create(bank_account=bank_account, store=self.store, amount=amount, user='b',
                                              transaction_type=kind, date=timezone.localdate() - timedelta(days=days_ago),
                                              **kw)

    def test_statement_running_balance(self):
        from datetime import timedelta
        from django.utils import timezone
        from app.services import bank
        self.tx(self.dfcu, 'DEPOSIT', 500, days_ago=40)
        self.tx(self.dfcu, 'CHARGE', 20, days_ago=5)
        self.tx(self.dfcu, 'RECEIPT', 300, days_ago=2)
        today = timezone.localdate()
        s = bank.statement(self.dfcu, today - timedelta(days=10), today)
        self.assertEqual(s['opening'], 1500)
        self.assertEqual([r['balance'] for r in s['rows']], [1480, 1780])
        self.assertEqual((s['money_in'], s['money_out'], s['closing']), (300, 20, 1780))
        r = self.client.get(reverse('bank_statement', args=[self.dfcu.pk]))
        self.assertContains(r, 'Closing balance')
        self.assertEqual(self.client.get(reverse('bank_statement', args=[self.dfcu.pk]) + '?export=pdf').status_code, 200)

    def test_transfer_is_one_linked_pair(self):
        from app.models.finance import BankTransaction
        from app.services import bank
        r = self.client.post(reverse('bank_transfer'), {
            'from_account': self.dfcu.pk, 'to_account': self.stanbic.pk, 'amount': 400,
            'store': self.store.pk, 'reference': 'TT1'})
        self.assertEqual(r.status_code, 302)
        out = BankTransaction.objects.get(transaction_type='TRANSFER_OUT')
        into = BankTransaction.objects.get(transaction_type='TRANSFER_IN')
        self.assertEqual((out.transfer_peer, into.transfer_peer), (into, out))
        self.assertEqual((bank.balance(self.dfcu), bank.balance(self.stanbic)), (600, 400))
        self.assertEqual(self.bal('transfers_clearing'), 0)
        self.balanced()
        # Editing one side moves the other
        self.client.post(reverse('edit_banktransaction_page', args=[into.pk]), {
            'bank_account': self.stanbic.pk, 'store': self.store.pk, 'transaction_type': 'TRANSFER_IN',
            'amount': 450, 'user': 'b', 'reference': 'TT1'})
        out.refresh_from_db()
        self.assertEqual(out.amount, 450)
        # Deleting one deletes both
        self.client.post(reverse('delete_banktransaction_page', args=[out.pk]))
        self.assertFalse(BankTransaction.objects.exists())

    def test_payment_posts_to_its_account(self):
        from app.services import accounting as A
        self.tx(self.dfcu, 'PAYMENT', 180, account=A.account('vat'))
        self.tx(self.dfcu, 'PAYMENT', 70)
        self.assertEqual(self.bal('vat'), -180)          # VAT paid
        self.assertEqual(self.bal('suspense'), 70)       # purpose not recorded
        self.balanced()

    def test_reconciliation_needs_zero_difference_and_locks(self):
        from datetime import timedelta
        from django.core.exceptions import ValidationError
        from django.utils import timezone
        from app.services import bank
        a = self.tx(self.dfcu, 'DEPOSIT', 500, days_ago=6)
        b = self.tx(self.dfcu, 'CHARGE', 20, days_ago=4)
        late = self.tx(self.dfcu, 'RECEIPT', 300, days_ago=0)
        day = timezone.localdate() - timedelta(days=3)
        with self.assertRaises(ValidationError):
            bank.reconcile(self.dfcu, day, 1480, [a.pk])           # difference -20
        with self.assertRaises(ValidationError):
            bank.reconcile(self.dfcu, day, 1780, [a.pk, b.pk, late.pk])   # after the statement date
        rec = bank.reconcile(self.dfcu, day, 1480, [a.pk, b.pk], user='b')
        self.assertEqual(rec.transactions.count(), 2)
        r = self.client.post(reverse('delete_banktransaction_page', args=[a.pk]))
        a.refresh_from_db()                                       # still there: locked
        self.assertEqual(bank.reconciled_balance(self.dfcu), 1480)
        with self.assertRaises(ValidationError):
            bank.reconcile(self.dfcu, day, 1480, [])               # not after the last one
        page = self.client.get(reverse('bank_reconcile', args=[self.dfcu.pk]),
                               {'statement_date': timezone.localdate().isoformat(), 'statement_balance': 1780})
        self.assertContains(page, 'Save reconciliation')
        self.assertEqual([t.pk for t in page.context['open']], [late.pk])
        self.client.post(reverse('bank_reconcile_undo', args=[rec.pk]))
        a.refresh_from_db()
        self.assertIsNone(a.reconciliation_id)

    def test_reconcile_page_saves(self):
        from django.utils import timezone
        a = self.tx(self.dfcu, 'DEPOSIT', 500)
        r = self.client.post(reverse('bank_reconcile', args=[self.dfcu.pk]), {
            'statement_date': timezone.localdate().isoformat(), 'statement_balance': '1500', 'tx': [a.pk]})
        self.assertEqual(r.status_code, 302)
        a.refresh_from_db()
        self.assertIsNotNone(a.reconciliation_id)


class CreditLimitTests(TestCase):
    """Customer credit limits on Record / Edit Sale (app/services/receivables.check_credit)."""

    setUp_base = SaleStockUnitConversionTests.setUp
    sale_post = SaleStockUnitConversionTests.sale_post
    line = SaleStockUnitConversionTests.line
    stock = SaleStockUnitConversionTests.stock

    def setUp(self):
        from app.models.customers import Customer
        self.setUp_base()
        self.jane = Customer.objects.create(name='Jane', credit_limit=3000)

    def credit_sale(self, cartons, paid, customer=None, **extra):
        total = cartons * 1000
        data = self.sale_post([self.line(self.carton, cartons)], total)
        data.update(customer=(customer or self.jane).pk, amount_paid=paid, amount_received=paid,
                    balance=total - paid, **extra)
        return self.client.post(reverse('record_sale'), data)

    def messages(self, r):
        return ' '.join(str(m) for m in r.context['messages']) if r.context else ''

    def test_within_limit_is_saved(self):
        r = self.credit_sale(3, 0)                        # owes 3,000 = the limit
        self.assertEqual(r.status_code, 302, self.messages(r))
        self.jane.refresh_from_db()
        self.assertEqual(self.jane.balance, 3000)

    def test_over_limit_is_refused_until_paid_enough(self):
        self.credit_sale(2, 0)                            # owes 2,000
        r = self.credit_sale(2, 0)                        # would owe 4,000
        self.assertEqual(r.status_code, 200)
        self.assertIn('over their credit limit of 3,000 by 1,000', self.messages(r))
        self.assertEqual(Sales.objects.count(), 1)
        r = self.credit_sale(2, 1000)                     # pays the 1,000 over
        self.assertEqual(r.status_code, 302, self.messages(r))

    def test_no_credit_customer_must_pay_in_full_and_no_limit_is_free(self):
        from app.models.customers import Customer
        cash_only = Customer.objects.create(name='Cash Only', credit_limit=0)
        open_tab = Customer.objects.create(name='Open Tab')
        self.assertIn('must be paid in full', self.messages(self.credit_sale(1, 500, customer=cash_only)))
        self.assertEqual(self.credit_sale(1, 1000, customer=cash_only).status_code, 302)
        self.assertEqual(self.credit_sale(9, 0, customer=open_tab).status_code, 302)

    def test_admin_can_override(self):
        r = self.credit_sale(4, 0)
        self.assertContains(r, 'Allow over the credit limit')   # superuser = admin
        r = self.credit_sale(4, 0, override_credit_limit='1')
        self.assertEqual(r.status_code, 302, self.messages(r))

    def test_edit_counts_only_the_change(self):
        self.credit_sale(3, 0)                            # owes 3,000, at the limit
        sale = Sales.objects.get()
        item = sale.items.get()
        data = self.sale_post([self.line(self.carton, 3, id=item.pk)], 3000, existing=1)
        data.update(customer=self.jane.pk, amount_paid=0, amount_received=0, balance=3000, note='same')
        r = self.client.post(reverse('sales_update_view', args=[sale.pk]), data)
        self.assertEqual(r.status_code, 302, self.messages(r))   # unchanged sale stays allowed
        data = self.sale_post([self.line(self.carton, 4, id=item.pk)], 4000, existing=1)
        data.update(customer=self.jane.pk, amount_paid=0, amount_received=0, balance=4000)
        r = self.client.post(reverse('sales_update_view', args=[sale.pk]), data)
        self.assertEqual(r.status_code, 200)
        self.assertIn('credit limit', self.messages(r))
        item.refresh_from_db()
        self.assertEqual(item.quantity, 3)                # rolled back
        self.assertEqual(self.stock(), 70)

    def test_customer_list_edit_keeps_balance_and_active(self):
        self.credit_sale(2, 0)
        r = self.client.post(reverse('customer_update', args=[self.jane.pk]),
                             {'name': 'Jane', 'credit_limit': '5000', 'is_active': 'on'})
        self.assertEqual(r.status_code, 302)
        self.jane.refresh_from_db()
        self.assertEqual((self.jane.balance, self.jane.credit_limit, self.jane.is_active), (2000, 5000, True))


class TillFloatTests(TestCase):
    """A store's till opening float (StoreLocation.opening_float)."""

    setUp = DailyCashSummaryTests.setUp
    sale = DailyCashSummaryTests.sale

    def test_first_day_opens_with_the_float_and_books_it(self):
        from app.services import accounting as A
        from app.services.daily_cash import close_day, compute_day
        self.sale(500, self.cash)
        self.store.opening_float = 20000
        self.store.save()
        self.assertEqual(compute_day(self.store, self.yesterday).opening, 20000)
        close_day(self.store, self.yesterday, user=self.admin, counted=20000)
        self.assertEqual(compute_day(self.store, self.today).expected, 20500)   # opening = yesterday's count
        cash = A.method_account(self.cash)
        d, c = A.account_balances().get(cash.pk, (0, 0))
        self.assertEqual(d - c, 20500)                                        # float + the cash sale
        self.assertTrue(A.trial_balance()['balanced'])

    def test_changing_the_float_carries_into_saved_days(self):
        from app.models.finance import DailyCashSummary
        from app.services.daily_cash import close_day
        close_day(self.store, self.yesterday)                                # automatic, not counted
        self.client.force_login(self.admin)
        self.client.post(reverse('edit_store_page', args=[self.store.pk]),
                         {'name': 'Alpha', 'is_active': 'on', 'opening_float': '5000'})
        s = DailyCashSummary.objects.get(store=self.store, date=self.yesterday)
        self.assertEqual((s.opening_balance, s.closing_balance), (5000, 5000))

    def test_close_day_suggests_what_to_bank(self):
        self.store.opening_float = 10000
        self.store.save()
        self.client.force_login(self.admin)
        r = self.client.post(reverse('close_day'), {'store_id': self.store.pk, 'date': self.today.isoformat(),
                                                    'counted_cash': '25000'})
        self.assertEqual(r.json()['summary']['float'], 10000)


class ExpenseReportTests(TestCase):
    """Expense report (app/services/expense_report.py)."""

    def setUp(self):
        from datetime import date
        from app.models.expense import Expense, ExpenseCategory
        from app.models.finance import PaymentMethod
        self.user = User.objects.create_superuser('ex', 'e@example.com', 'pw')
        self.client.force_login(self.user)
        self.store = StoreLocation.objects.create(name='Main')
        cash = PaymentMethod.objects.create(name='Cash')
        fuel = ExpenseCategory.objects.create(name='Fuel')
        rent = ExpenseCategory.objects.create(name='Rent')
        for d, cat, amount in [(date(2026, 1, 10), fuel, 100), (date(2026, 2, 5), fuel, 300),
                               (date(2026, 2, 20), rent, 600), (date(2025, 12, 15), rent, 500)]:
            Expense.objects.create(store=self.store, category=cat, amount=amount, date=d, user='ex',
                                   payment_method=cash, description=f'{cat} {d}')

    def test_totals_months_and_previous_period(self):
        from datetime import date
        from app.services.expense_report import expense_report
        r = expense_report(date(2026, 1, 1), date(2026, 2, 28))
        self.assertEqual((r['total'], r['count']), (1000, 3))
        cats = {c['name']: (c['total'], c['months'], c['previous']) for c in r['categories']}
        self.assertEqual(cats['Fuel'], (400, [100, 300], 0))
        self.assertEqual(cats['Rent'], (600, [0, 600], 500))      # Dec 2025 is in the previous 59 days
        self.assertEqual(r['month_totals'], [100, 900])
        self.assertEqual(r['previous_total'], 500)
        self.assertEqual(r['largest'][0].amount, 600)

    def test_page_and_exports(self):
        url = reverse('expense_report') + '?start=2026-01-01&end=2026-02-28'
        page = self.client.get(url)
        self.assertContains(page, 'By category')
        self.assertContains(page, 'Fuel')
        for fmt in ('csv', 'excel', 'pdf'):
            self.assertEqual(self.client.get(url + f'&export={fmt}').status_code, 200, fmt)


class DefaultDataTests(TestCase):
    """app/fixtures/defaults.json and `manage.py load_defaults`."""

    def counts(self):
        from django.contrib.auth.models import Group
        from app.models.expense import ExpenseCategory
        from app.models.finance import PaymentMethod
        from app.models.human_resource import Role, RoleModule
        return [m.objects.count() for m in (PaymentMethod, UnitOfMeasure, ExpenseCategory, StoreLocation,
                                             Group, Role, RoleModule)]

    def test_fixture_loads_on_an_empty_database(self):
        from django.core.management import call_command
        from app.models.finance import PaymentMethod
        from app.models.human_resource import Role
        call_command('loaddata', 'defaults', verbosity=0)
        self.assertTrue(PaymentMethod.objects.filter(name='Cash', is_default=True).exists())
        self.assertTrue(PaymentMethod.objects.filter(name='Bank').exists())
        self.assertEqual(set(Role.objects.values_list('name', flat=True)),
                         {'Admin', 'Manager', 'Accountant', 'Sales', 'Stores', 'Cashier'})
        self.assertEqual(Role.objects.get(name='Admin').group.name, 'Admin')
        self.assertEqual(len(Role.objects.get(name='Admin').get_module_ids()), 18)
        self.assertIn(18, Role.objects.get(name='Stores').get_module_ids())
        self.assertEqual(Role.objects.get(name='Cashier').get_module_ids(), [4, 13, 17])
        self.assertEqual(StoreLocation.objects.get(is_default=True).branch.name, 'Main Branch')

    def test_load_defaults_adds_only_what_is_missing(self):
        from io import StringIO
        from django.core.management import call_command
        from app.models.finance import PaymentMethod
        own = PaymentMethod.objects.create(name='Cash', description='ours', is_default=False)
        PaymentMethod.objects.create(name='Petty cash', is_default=True)
        call_command('load_defaults', stdout=StringIO())
        first = self.counts()
        own.refresh_from_db()
        self.assertEqual((own.description, own.is_default), ('ours', False))      # left as it was
        self.assertEqual(PaymentMethod.objects.filter(is_default=True).count(), 1)  # still one default
        call_command('load_defaults', stdout=StringIO())
        self.assertEqual(self.counts(), first)                                      # nothing added twice
        out = StringIO()
        call_command('load_defaults', '--dry-run', stdout=out)
        self.assertIn('Would add 0', out.getvalue())


from django.utils import timezone  # noqa: E402


class QuickBlendTests(TestCase):
    """Quick blends sold from the shop's display, and pouring bottles into it (app/services/display.py)."""

    setUp_blends = BlendTests.setUp
    make_product = BlendTests.make_product
    stock = BlendTests.stock
    post_data = BlendTests.post_data
    errors = BlendTests.errors

    def setUp(self):
        self.setUp_blends()
        # Oud: kept in ml, bought in 500 ml bottles at 300 per ml
        self.bottle500 = UnitOfMeasure.objects.create(name='Bottle 500 ml', abbreviation='btl')
        self.oud = self.make_product('Oud', self.ml, 500, stock=2000, cost=300)
        ProductUnitPrice.objects.create(product=self.oud, unit=self.bottle500, conversion_factor=500, price=200000)

    def quick(self, quantity, level='RETAIL', bottle=None):
        return {'quick': True, 'bottle': (bottle or self.bottle).pk, 'level': level, 'quantity': quantity}

    def sell(self, *blends, total=0):
        r = self.client.post(reverse('record_sale'), self.post_data(list(blends), total=total))
        self.assertEqual(r.status_code, 302, self.errors(r))
        return Sales.objects.order_by('-id').first()

    def pour(self, bottles=1, product=None, unit=None):
        from app.services import display
        return display.record_pour(
            self.store, product or self.oud, unit or self.bottle500, bottles, user=self.user)

    def balance(self, key):
        from django.db.models import Sum
        from app.models.accounting import JournalLine
        from app.services.accounting import account
        t = JournalLine.objects.filter(account=account(key)).aggregate(d=Sum('debit'), c=Sum('credit'))
        return (t['d'] or 0) - (t['c'] or 0)

    def test_pour_takes_whole_bottles_out_of_stock_into_the_display(self):
        from app.services import display
        pour = self.pour(2)
        self.assertEqual((pour.quantity, pour.cost), (1000, 300000))
        self.assertEqual(self.stock(self.oud), 1000)
        self.assertEqual(display.level(self.store), (1000, Decimal(300000)))
        self.assertEqual(self.balance('display_stock'), 300000)            # moved, not spent:
        self.assertEqual(self.balance('cogs'), 0)                          # no cost of goods yet

    def test_pour_refuses_part_bottles_too_many_and_mixed_units(self):
        from django.core.exceptions import ValidationError
        for kwargs in ({'unit': self.ml},                                  # ml is not a bottle size
                       {'bottles': 5},                                     # only 4 bottles in stock
                       {'bottles': 0}):
            with self.assertRaises(ValidationError):
                self.pour(**kwargs)
        self.pour(1)
        grams = UnitOfMeasure.objects.create(name='Gram', abbreviation='g')
        tub = UnitOfMeasure.objects.create(name='Tub 100 g', abbreviation='tub')
        musk = self.make_product('Musk paste', grams, 100, stock=500, cost=50)
        ProductUnitPrice.objects.create(product=musk, unit=tub, conversion_factor=100, price=5000)
        with self.assertRaises(ValidationError) as e:                       # the display is in ml
            self.pour(1, product=musk, unit=tub)
        self.assertIn('measured in ml', str(e.exception))
        self.assertEqual(self.stock(self.oud), 1500)

    def test_quick_blend_takes_bottles_and_display_at_the_average_cost(self):
        from app.services import display
        from app.services.profit import profit_and_loss
        # The empty bottles' purchase cost (500 each), as the profit report reads it
        supplier = Supplier.objects.create(name='Bottle Co')
        order = PurchaseOrder.objects.create(supplier=supplier, store=self.store, status='PENDING', recorded_by='x')
        PurchaseOrderItem.objects.create(order=order, product=self.bottle, unit=self.piece, quantity=10, unit_cost=500)
        self.pour(1)                                                        # 500 ml at 300 = 150,000
        sale = self.sell(self.quick(3), total=75000)
        self.assertEqual((sale.total_amount, sale.balance), (75000, 0))    # 3 x 25,000
        line = sale.items.get()
        self.assertEqual((line.quantity, line.display_quantity, line.display_cost), (3, 18, 5400))
        self.assertEqual(self.stock(self.bottle), 7)                       # 3 empty bottles out
        self.assertEqual(self.stock(self.oud), 1500)                       # stock bottles untouched
        self.assertEqual(display.level(self.store), (482, Decimal(144600)))
        self.assertEqual(self.balance('display_stock'), 144600)
        self.assertEqual(self.balance('cogs'), 5400 + 3 * 500)             # perfume + empty bottles
        today = timezone.localdate()
        pl = profit_and_loss(today, today)
        self.assertEqual(pl['total_revenue'], 75000)
        self.assertEqual(pl['total_cogs'], 5400 + 3 * 500)
        self.assertEqual(pl['uncosted_revenue'], 0)

    def test_two_quick_blends_and_a_mixed_blend_in_one_sale(self):
        self.pour(1)
        blend = {'recipe': None, 'bottle': self.bottle.pk,
                 'ingredients': [{'product': self.dior.pk, 'quantity': 4}, {'product': self.ck.pk, 'quantity': 2}]}
        sale = self.sell(self.quick(2), self.quick(1, level='WHOLESALE'), blend, total=0)
        self.assertEqual(sale.total_amount, 2 * 25000 + 20000 + 25000)
        self.assertEqual(self.stock(self.bottle), 6)                       # 2 + 1 + 1 bottles
        self.assertEqual(sum(i.display_quantity for i in sale.items.all()), 18)
        self.assertEqual(sale.number_of_items, 3)

    def test_cancelling_puts_the_blend_back_in_the_display(self):
        from app.services import display
        self.pour(1)
        sale = self.sell(self.quick(2), total=50000)
        r = self.client.post(reverse('cancel_sale', args=[sale.pk]), {'reason': 'Wrong size'})
        self.assertEqual(r.status_code, 302)
        sale.refresh_from_db()
        self.assertTrue(sale.is_cancelled)
        self.assertEqual(display.level(self.store), (500, Decimal(150000)))
        self.assertEqual(self.balance('display_stock'), 150000)
        self.assertEqual(self.stock(self.bottle), 10)

    def test_sold_before_any_pour_is_uncosted_then_overdrawn_uses_the_average(self):
        from app.services import display
        from app.services.profit import profit_and_loss
        first = self.sell(self.quick(1), total=25000).items.get()
        self.assertIsNone(first.display_cost)                              # nothing ever poured
        today = timezone.localdate()
        self.assertEqual(profit_and_loss(today, today)['uncosted_revenue'], 25000)
        self.pour(1)                                                        # 500 ml at 300
        Product.objects.filter(pk=self.bottle.pk).update(blend_capacity=400)
        self.sell(self.quick(2), total=50000)                              # 800 ml from 494: overdrawn
        third = self.sell(self.quick(1), total=25000).items.get()
        self.assertEqual(third.display_cost, 400 * 300)                    # average of all pours
        self.assertLess(display.level(self.store)[0], 0)

    def test_undo_pour_is_for_admins_and_puts_the_bottles_back(self):
        from app.models.blends import DisplayPour
        from app.models.human_resource import Role
        pour = self.pour(2)
        clerk = User.objects.create_user('clerk', 'c@example.com', 'pw')
        Role.objects.create(name='Sales').apply_to_user(clerk)
        self.client.force_login(clerk)
        self.client.post(reverse('display_pour_undo', args=[pour.pk]))
        self.assertTrue(DisplayPour.objects.filter(pk=pour.pk).exists())
        self.client.force_login(self.user)
        self.client.post(reverse('display_pour_undo', args=[pour.pk]))
        self.assertFalse(DisplayPour.objects.exists())
        self.assertEqual(self.stock(self.oud), 2000)
        self.assertEqual(self.balance('display_stock'), 0)

    def test_pages_and_report(self):
        from app.services import display
        r = self.client.post(reverse('display_pours'), {'store': self.store.pk, 'product': self.oud.pk,
                                                        'unit': self.bottle500.pk, 'bottles': '1', 'note': 'Morning'})
        self.assertEqual(r.status_code, 302)
        self.assertEqual(self.stock(self.oud), 1500)
        self.sell(self.quick(3), total=75000)
        page = self.client.get(reverse('display_pours'))
        self.assertContains(page, 'Oud')
        self.assertContains(page, '482')                                    # ml left in the display
        for period in ('day', 'week', 'month'):
            r = self.client.get(reverse('blend_sales_report'), {'period': period})
            self.assertEqual(r.status_code, 200)
            self.assertEqual(r.context['totals']['quick_pieces'], 3)
            self.assertEqual(r.context['totals']['revenue'], 75000)
            self.assertEqual(r.context['totals']['bottles'], 1)
        report = display.blend_sales(timezone.localdate(), timezone.localdate())
        self.assertEqual(report['by_size'][0]['pieces'], 3)
        self.assertEqual(self.client.get(reverse('record_sale')).status_code, 200)

    def test_rebuilding_the_journal_keeps_the_display(self):
        from app.services import accounting
        self.pour(1)
        self.sell(self.quick(3), total=75000)
        before = (self.balance('display_stock'), self.balance('cogs'))
        accounting.rebuild_all()
        self.assertEqual((self.balance('display_stock'), self.balance('cogs')), before)
        self.assertEqual(before, (144600, 5400 + 3 * 500))

    def test_quick_blend_rejects_a_bad_quantity(self):
        for q in (0, -1, '2.5', None):
            r = self.client.post(reverse('record_sale'), self.post_data([self.quick(q)], total=0))
            self.assertEqual(r.status_code, 200, q)
        self.assertFalse(Sales.objects.exists())
        self.assertEqual(self.stock(self.bottle), 10)

    def add_musk(self):
        # A second perfume, 100 per ml, also bought in 500 ml bottles
        musk = self.make_product('Musk', self.ml, 200, stock=1000, cost=100)
        ProductUnitPrice.objects.create(product=musk, unit=self.bottle500, conversion_factor=500, price=70000)
        return musk

    def test_display_by_brand_shares_blends_in_proportion_and_adds_up(self):
        from app.services import display
        musk = self.add_musk()
        self.pour(1)                                                        # Oud 500 ml, 150,000
        self.pour(1, product=musk)                                          # Musk 500 ml, 50,000
        self.sell(self.quick(3), total=75000)                               # 18 ml at 200 average
        quantity, value = display.level(self.store)
        self.assertEqual((quantity, value), (982, Decimal(196400)))
        rows, shortfall = display.by_brand(self.store)
        self.assertEqual(shortfall, 0)
        self.assertEqual({r['product'].name: r['left'] for r in rows}, {'Oud': 491, 'Musk': 491})
        self.assertEqual(sum(r['left'] for r in rows), quantity)           # estimates add up to the exact total
        self.assertAlmostEqual(float(sum(r['value'] for r in rows)), 196400, places=2)
        values = {r['product'].name: round(r['value']) for r in rows}
        self.assertEqual(values, {'Oud': 147300, 'Musk': 49100})            # each at its own cost
        self.assertEqual({round(r['share']) for r in rows}, {50})

    def test_display_by_brand_covers_blends_sold_before_the_pour(self):
        from app.services import display
        self.sell(self.quick(3), total=75000)                               # nothing poured yet
        rows, shortfall = display.by_brand(self.store)
        self.assertEqual((rows, shortfall), ([], 18))
        self.pour(1)
        rows, shortfall = display.by_brand(self.store)
        self.assertEqual(([(r['product'].name, r['left']) for r in rows], shortfall), ([('Oud', 482)], 0))

    def test_display_stock_shows_on_the_pages_and_in_stock_value(self):
        musk = self.add_musk()
        self.pour(2)
        self.pour(1, product=musk)
        self.sell(self.quick(5), total=125000)
        page = self.client.get(reverse('display_pours'))
        self.assertContains(page, 'Left (estimate)')
        self.assertContains(page, 'Musk')
        self.assertEqual([b['product'].name for b in page.context['displays'][0]['brands']], ['Oud', 'Musk'])
        report = self.client.get(reverse('blend_sales_report'))
        self.assertContains(report, 'In the display at Shop')
        overview = self.client.get(reverse('all_stores_inventory'))
        from app.services import display
        self.assertEqual(overview.context['display_value'], display.level(self.store)[1])
        self.assertContains(overview, 'of perfume in blend displays')


class PriceSetupTests(TestCase):
    """Prices with a new product (Add Product) and the Price List page (app/services/pricing.py)."""

    def setUp(self):
        self.user = User.objects.create_superuser('prices', 'p@example.com', 'pw')
        self.client.force_login(self.user)
        self.piece = UnitOfMeasure.objects.create(name='Piece', abbreviation='pc')
        self.carton = UnitOfMeasure.objects.create(name='Carton', abbreviation='ctn')

    def add(self, **prices):
        data = {'name': 'Soap', 'sku': '', 'brand': '', 'barcode': '', 'description': '', 'is_active': 'on'}
        data.update({f'price-{k}': v for k, v in prices.items()})
        return self.client.post(reverse('add_products_page'), data)

    def prices(self, product):
        return sorted((p.unit.name, int(p.conversion_factor), p.price_level, int(p.price))
                      for p in product.unit_prices.select_related('unit'))

    def test_new_product_is_saved_with_its_prices(self):
        r = self.add(base_unit=self.piece.pk, retail_price=4500, wholesale_price=4100,
                     bulk_unit=self.carton.pk, bulk_factor=24, bulk_retail_price=105000, bulk_wholesale_price=98000)
        self.assertEqual(r.status_code, 302)
        product = Product.objects.get(name='Soap')
        self.assertEqual(self.prices(product), [
            ('Carton', 24, 'RETAIL', 105000), ('Carton', 24, 'WHOLESALE', 98000),
            ('Piece', 1, 'RETAIL', 4500), ('Piece', 1, 'WHOLESALE', 4100)])
        self.assertEqual(product.get_base_unit(), self.piece)

    def test_base_unit_and_retail_price_are_required_and_nothing_is_half_saved(self):
        for prices in ({}, {'base_unit': self.piece.pk},
                       {'base_unit': self.piece.pk, 'retail_price': 4500, 'bulk_unit': self.carton.pk},
                       {'base_unit': self.piece.pk, 'retail_price': 4500, 'bulk_unit': self.piece.pk,
                        'bulk_factor': 24, 'bulk_retail_price': 1000}):
            r = self.add(**prices)
            self.assertEqual(r.status_code, 200, prices)
            self.assertTrue(r.context['reopen_add'])
        self.assertFalse(Product.objects.exists())
        self.assertContains(self.client.get(reverse('products_page')), 'Base unit')

    def save(self, **payload):
        return self.client.post(reverse('price_list_save'), json.dumps(payload), content_type='application/json')

    def test_price_list_edits_adds_and_removes_prices(self):
        p = Product.objects.create(name='Rice')
        r = self.save(product=p.pk, unit=self.piece.pk, retail='5,000', wholesale='')     # first unit = base
        self.assertEqual(r.json()['factor'], 1)
        self.save(product=p.pk, unit=self.piece.pk, retail='5200', wholesale='4800')        # change + add wholesale
        r = self.save(product=p.pk, unit=self.carton.pk, retail='120000', wholesale='', conversion_factor='25')
        self.assertTrue(r.json()['ok'])
        self.save(product=p.pk, unit=self.piece.pk, retail='5200', wholesale='')            # wholesale removed
        self.assertEqual(self.prices(p), [('Carton', 25, 'RETAIL', 120000), ('Piece', 1, 'RETAIL', 5200)])

    def test_price_list_refuses_bad_prices(self):
        p = Product.objects.create(name='Rice')
        self.save(product=p.pk, unit=self.piece.pk, retail='5000')
        for payload in ({'unit': self.piece.pk, 'retail': ''},                       # retail required
                        {'unit': self.piece.pk, 'retail': '50.5'},                   # whole numbers
                        {'unit': self.piece.pk, 'retail': '-5'},
                        {'unit': self.carton.pk, 'retail': '1000'},                  # new unit: how many?
                        {'unit': self.carton.pk, 'retail': '1000', 'conversion_factor': '1'}):  # 2nd base unit
            r = self.save(product=p.pk, **payload)
            self.assertEqual(r.status_code, 400, payload)
            self.assertFalse(r.json()['ok'])
        self.assertEqual(self.prices(p), [('Piece', 1, 'RETAIL', 5000)])

    def test_price_list_page_filters_and_export_imports_back(self):
        from app.services.unit_price_import import import_unit_prices
        rice = Product.objects.create(name='Rice', sku='RICE-1')
        Product.objects.create(name='Beans', sku='BEAN-1')                               # no price
        self.save(product=rice.pk, unit=self.piece.pk, retail='5000')
        page = self.client.get(reverse('price_list'))
        self.assertEqual(page.status_code, 200)
        self.assertEqual(page.context['no_price_count'], 1)
        self.assertEqual([e.product.name for e in self.client.get(reverse('price_list'), {'show': 'missing'}).context['entries']], ['Beans'])
        self.assertEqual([e.product.name for e in self.client.get(reverse('price_list'), {'show': 'no_wholesale'}).context['entries']], ['Rice'])
        self.assertEqual([e.product.name for e in self.client.get(reverse('price_list'), {'q': 'rice'}).context['entries']], ['Rice'])
        csv_text = self.client.get(reverse('price_list_export')).content.decode()
        self.assertIn('RICE-1,Rice,Piece,1,5000,Retail', csv_text)
        result = import_unit_prices(csv_text.replace(',5000,', ',5500,').encode())          # edit in Excel, import back
        self.assertTrue(result.ok, result.errors)
        self.assertEqual(self.prices(rice), [('Piece', 1, 'RETAIL', 5500)])

    def test_import_from_the_price_list_comes_back_to_it(self):
        from django.core.files.uploadedfile import SimpleUploadedFile
        rice = Product.objects.create(name='Rice', sku='RICE-1')
        upload = SimpleUploadedFile('p.csv', b'product_sku,unit,conversion_factor,price,price_level\nRICE-1,Piece,1,5000,Retail\n')
        r = self.client.post(reverse('bulk_add_product_unit_prices'), {'csv_file': upload, 'next': 'price_list'})
        self.assertRedirects(r, reverse('price_list'), fetch_redirect_response=False)
        self.assertEqual(self.prices(rice), [('Piece', 1, 'RETAIL', 5000)])


class StockLevelTests(TestCase):
    """Stock shown in every unit of a product (app/services/stock_levels.py)."""

    def setUp(self):
        from app.models.products import Inventory, StoreLocation
        self.user = User.objects.create_superuser('levels', 'l@example.com', 'pw')
        self.client.force_login(self.user)
        ml = UnitOfMeasure.objects.create(name='ml', abbreviation='ml')
        bottle = UnitOfMeasure.objects.create(name='Bottle 500 ml', abbreviation='b500')
        piece = UnitOfMeasure.objects.create(name='Piece', abbreviation='pc')
        dozen = UnitOfMeasure.objects.create(name='Dozen', abbreviation='dz')
        carton = UnitOfMeasure.objects.create(name='Carton', abbreviation='ctn')
        self.perfume = Product.objects.create(name='Oud', sku='OUD-1')
        ProductUnitPrice.objects.create(product=self.perfume, unit=ml, conversion_factor=1, price=300)
        ProductUnitPrice.objects.create(product=self.perfume, unit=bottle, conversion_factor=500, price=140000)
        ProductUnitPrice.objects.create(product=self.perfume, unit=bottle, conversion_factor=500, price=130000,
                                        price_level=ProductUnitPrice.WHOLESALE)
        self.soap = Product.objects.create(name='Soap', sku='SOAP-1')
        for unit, factor in ((piece, 1), (dozen, 12), (carton, 48)):
            ProductUnitPrice.objects.create(product=self.soap, unit=unit, conversion_factor=factor, price=1000 * factor)
        self.salt = Product.objects.create(name='Salt', sku='SALT-1')            # no stock anywhere
        self.shop = StoreLocation.objects.create(name='Shop')
        self.store = StoreLocation.objects.create(name='Store')
        Inventory.objects.create(product=self.perfume, store=self.shop, quantity_in_stock=1250, reorder_level=500)
        Inventory.objects.create(product=self.perfume, store=self.store, quantity_in_stock=1000, reorder_level=500)
        Inventory.objects.create(product=self.soap, store=self.shop, quantity_in_stock=113, reorder_level=200)

    def test_breakdown_into_whole_units_biggest_first(self):
        from app.services.stock_levels import level, product_units
        lvl = level(113, product_units(self.soap))
        self.assertEqual(lvl.breakdown_text, '2 Carton + 1 Dozen + 5 Piece')
        # Counted from each bigger unit down: whole units only, the rest in smaller units
        self.assertEqual([(u.name, text) for u, text in lvl.per_unit],
                         [('Carton', '2 Carton + 1 Dozen + 5 Piece'), ('Dozen', '9 Dozen + 5 Piece')])
        self.assertEqual([text for _, text in lvl.other_units], ['9 Dozen + 5 Piece'])
        self.assertEqual(level(1000, product_units(self.perfume)).breakdown_text, '2 Bottle 500 ml')
        self.assertEqual(level(0, product_units(self.perfume)).breakdown_text, '0 ml')
        self.assertEqual(level(7, []).breakdown_text, '7 base units')

    def test_page_totals_stores_and_filters(self):
        url = reverse('stock_levels')
        r = self.client.get(url)
        self.assertEqual(r.status_code, 200)
        rows = {row.product.name: row for row in r.context['levels']}
        self.assertEqual(rows['Oud'].total.quantity, 2250)
        self.assertEqual(rows['Oud'].total.breakdown_text, '4 Bottle 500 ml + 250 ml')
        self.assertEqual([(s.name, lvl.breakdown_text) for s, lvl, _ in rows['Oud'].stores],
                         [('Shop', '2 Bottle 500 ml + 250 ml'), ('Store', '2 Bottle 500 ml')])
        self.assertContains(r, '4 Bottle 500 ml + 250 ml')

        names = lambda **q: [row.product.name for row in self.client.get(url, q).context['levels']]
        self.assertEqual(names(store=self.store.pk, show='in_stock'), ['Oud'])
        self.assertEqual(names(show='out'), ['Salt'])
        self.assertEqual(names(show='low'), ['Salt', 'Soap'])
        self.assertEqual(names(q='oud'), ['Oud'])
        store_row = self.client.get(url, {'store': self.store.pk}).context['levels']
        self.assertEqual({row.product.name: row.total.quantity for row in store_row}, {'Oud': 1000, 'Salt': 0, 'Soap': 0})

    def test_export_csv_and_excel(self):
        import csv as csv_module
        import io
        import openpyxl
        r = self.client.get(reverse('stock_levels_export', args=['csv']), {'q': 'soap'})
        rows = list(csv_module.reader(io.StringIO(r.content.decode())))
        self.assertEqual(rows[0][:9], ['Product', 'SKU', 'Category', 'In stock', 'Base unit', 'In whole units',
                                       'Also counted as', 'Reorder level', 'Status'])
        self.assertEqual(rows[0][9:], ['Shop: in stock', 'Store: in stock', 'Shop: in whole units', 'Store: in whole units'])
        self.assertEqual(rows[1], ['Soap', 'SOAP-1', '', '113', 'Piece', '2 Carton + 1 Dozen + 5 Piece',
                                   '9 Dozen + 5 Piece', '200', 'Low', '113', '0', '2 Carton + 1 Dozen + 5 Piece', ''])
        # One store: no per-store columns; every matching product, not just one page
        r = self.client.get(reverse('stock_levels_export', args=['xlsx']), {'store': self.shop.pk})
        ws = openpyxl.load_workbook(io.BytesIO(r.content)).active
        self.assertEqual(ws['A1'].value, 'Stock levels: Shop')
        self.assertEqual([c.value for c in ws[4]][-1], 'Status')
        self.assertEqual([(row[0], row[3], row[5]) for row in ws.iter_rows(min_row=5, values_only=True)],
                         [('Oud', 1250, '2 Bottle 500 ml + 250 ml'), ('Salt', 0, '0 base units'),
                          ('Soap', 113, '2 Carton + 1 Dozen + 5 Piece')])
        self.assertEqual(self.client.get(reverse('stock_levels_export', args=['pdf'])).status_code, 404)

    def test_product_page_shows_the_breakdown(self):
        r = self.client.get(reverse('product_details_page', args=[self.perfume.pk]))
        self.assertEqual(r.context['stock_level'].breakdown_text, '4 Bottle 500 ml + 250 ml')
        self.assertContains(r, '= 2 Bottle 500 ml + 250 ml')


class NotificationTests(TestCase):
    """The header bell and Notifications page (app/services/notifications.py)."""

    def setUp(self):
        from app.models.organization import Branch
        self.branch_a = Branch.objects.create(name='Town', contact_person='A', contact='1')
        self.branch_b = Branch.objects.create(name='Market', contact_person='B', contact='2')
        self.shop = StoreLocation.objects.create(name='Shop', branch=self.branch_a)
        self.store = StoreLocation.objects.create(name='Store', branch=self.branch_b)
        self.piece = UnitOfMeasure.objects.create(name='Piece', abbreviation='pc')
        self.soap = Product.objects.create(name='Soap', sku='SOAP-1')
        ProductUnitPrice.objects.create(product=self.soap, unit=self.piece, conversion_factor=1, price=1000)
        Inventory.objects.create(product=self.soap, store=self.shop, quantity_in_stock=0, reorder_level=10)
        Inventory.objects.create(product=self.soap, store=self.store, quantity_in_stock=5, reorder_level=10)
        self.admin = User.objects.create_superuser('boss', 'b@example.com', 'pw')

    def user_with(self, name, *modules, branch=None):
        from app.models.human_resource import Department, Employee, Role, RoleModule, UserProfile
        role = Role.objects.create(name=f'role-{name}')
        for m in modules:
            RoleModule.objects.create(role=role, module_id=m, module_name=str(m))
        user = User.objects.create_user(name, f'{name}@example.com', 'pw')
        profile, _ = UserProfile.objects.get_or_create(user=user)
        profile.roles.add(role)
        if branch:
            dept, _ = Department.objects.get_or_create(name='Shop floor')
            employee = Employee.objects.create(user=user, gender='Male', contact='0', branch=branch,
                                               department=dept, date_joined=timezone.localdate())
            profile.employee = employee
            profile.save()
        return user

    def keys(self, user):
        from app.services.notifications import live_alerts
        return {a.key: a for a in live_alerts(user)}

    def test_cashiers_get_stock_alerts_for_their_branch_only(self):
        cashier = self.user_with('cashier', 4, branch=self.branch_a)
        alerts = self.keys(cashier)
        self.assertEqual(list(alerts), [f'stock-{self.shop.pk}'])          # no transfer or price alerts
        self.assertEqual(alerts[f'stock-{self.shop.pk}'].text, '1 product out of stock.')
        self.assertEqual(alerts[f'stock-{self.shop.pk}'].url, f"{reverse('restock_request')}?store={self.shop.pk}")
        # Admins see every store, and link to Stock Levels
        admin = self.keys(self.admin)
        self.assertEqual(admin[f'stock-{self.store.pk}'].text, '1 product running low.')
        self.assertEqual(admin[f'stock-{self.store.pk}'].url, f"{reverse('restock_reorder')}?store={self.store.pk}")

    def test_stock_staff_see_transfers_waiting(self):
        from app.models.transactions import TransferRequest
        storekeeper = self.user_with('keeper', 3, branch=self.branch_b)
        TransferRequest.objects.create(requested_by=self.admin, from_store=self.store, to_store=self.shop)
        alerts = self.keys(storekeeper)
        self.assertEqual(alerts['requests-pending'].count, 1)
        self.assertNotIn('requests-pending', self.keys(self.user_with('seller', 4, branch=self.branch_a)))

    def test_requester_is_told_when_their_request_is_approved_or_rejected(self):
        from app.models.notifications import Notification
        from app.models.transactions import TransferRequest
        from app.services import controls
        seller = self.user_with('seller', 4, branch=self.branch_a)
        tr = TransferRequest.objects.create(requested_by=seller, from_store=self.store, to_store=self.shop)
        self.assertFalse(Notification.objects.exists())                    # creating it tells nobody
        controls.set_current_user(self.admin)
        try:
            tr.status, tr.approved_by = 'approved', self.admin
            tr.save()
            tr.save()                                                      # no change: no second notice
            other = TransferRequest.objects.create(requested_by=seller, from_store=self.store, to_store=self.shop)
            other.status, other.approved_by = 'rejected', self.admin
            other.note = 'Please\n\nRejection Reason: Not enough stock'
            other.save()
            mine = TransferRequest.objects.create(requested_by=self.admin, from_store=self.store, to_store=self.shop)
            mine.status = 'approved'
            mine.save()                                                    # own action: not told
        finally:
            controls.set_current_user(None)
        notes = list(seller.notifications.order_by('id'))
        self.assertEqual([n.title for n in notes], [f'Transfer request #{tr.pk} approved',
                                                    f'Transfer request #{other.pk} rejected'])
        self.assertIn('Reason: Not enough stock', notes[1].message)
        self.assertFalse(self.admin.notifications.exists())

    def test_transfer_moves_and_adjustments_are_reported_once(self):
        from app.models.transactions import StockAdjustment, StockTransfer, TransferRequest
        seller = self.user_with('seller', 4, branch=self.branch_a)
        keeper = self.user_with('keeper', 3, branch=self.branch_b)
        tr = TransferRequest.objects.create(requested_by=seller, from_store=self.store, to_store=self.shop)
        st = StockTransfer.objects.create(transfer_request=tr, from_store=self.store, to_store=self.shop, created_by=keeper)
        for status in ('in_transit', 'completed'):
            st.status = status
            st.save()
        self.assertEqual([n.title for n in seller.notifications.order_by('id')],
                         [f'Stock on its way: ST{st.pk:04d} (request #{tr.pk})', f'Stock received: ST{st.pk:04d} (request #{tr.pk})'])
        self.assertEqual(keeper.notifications.count(), 2)
        # A two-line adjustment applied: its maker is told once
        rice = Product.objects.create(name='Rice')
        ProductUnitPrice.objects.create(product=rice, unit=self.piece, conversion_factor=1, price=500)
        lines = [StockAdjustment.objects.create(store=self.shop, reference='ADJ-9', created_by=keeper, product=p,
                                                unit=self.piece, quantity_change=3, ui_quantity_change=3, ui_unit=self.piece)
                 for p in (self.soap, rice)]
        for adj in lines:
            adj.status = 'applied'
            adj.save(update_fields=['status'])
        self.assertEqual(keeper.notifications.filter(kind='adjustment').count(), 1)

    def test_bell_feed_open_and_mark_all_read(self):
        from app.services.notifications import notify
        seller = self.user_with('seller', 4, branch=self.branch_a)
        notify([seller], 'transfer', 'k1', 'First', 'one', reverse('notifications'))
        notify([seller], 'transfer', 'k1', 'First again')                 # same key: ignored
        notify([seller], 'transfer', 'k2', 'Second', 'two', 'https://evil.example.com/')
        self.client.force_login(seller)
        data = self.client.get(reverse('notification_feed')).json()
        self.assertEqual((data['unread'], data['count']), (2, 3))         # + 1 stock alert
        self.assertEqual([e['title'] for e in data['events']], ['Second', 'First'])
        r = self.client.get(data['events'][0]['url'])                     # outside link: not followed
        self.assertRedirects(r, reverse('notifications'), fetch_redirect_response=False)
        self.assertEqual(self.client.get(reverse('notification_feed')).json()['unread'], 1)
        self.client.post(reverse('notifications_read_all'))
        self.assertEqual(self.client.get(reverse('notification_feed')).json()['unread'], 0)
        other = self.user_with('other', 4)
        self.client.force_login(other)
        self.assertEqual(self.client.get(data['events'][1]['url']).status_code, 404)   # someone else's

    def test_page_lists_low_stock_and_bell_refresh_does_not_keep_session_alive(self):
        seller = self.user_with('seller', 4, branch=self.branch_a)
        self.client.force_login(seller)
        r = self.client.get(reverse('notifications'))
        self.assertEqual(r.status_code, 200)
        self.assertEqual([(inv.store.name, lvl.quantity, coming) for inv, lvl, coming in r.context['low_stock']],
                         [('Shop', 0, 0)])
        import time
        idle_since = time.time() - 120          # idle for 2 minutes
        session = self.client.session
        session['last_activity'] = idle_since
        session.save()
        self.client.get(reverse('notification_feed'))
        self.assertEqual(self.client.session.get('last_activity'), idle_since)
        self.client.get(reverse('notifications'))                          # a real page view does count
        self.assertGreater(self.client.session.get('last_activity'), idle_since)


class SettingsPageTests(TestCase):
    """Settings page sections, stock defaults, notification settings and the header gear."""

    def setUp(self):
        from app.models.organization import OrganizationSetting
        self.admin = User.objects.create_superuser('settings', 's@example.com', 'pw')
        self.client.force_login(self.admin)
        self.config = OrganizationSetting.load

    def save(self, section, **data):
        return self.client.post(reverse('update_settings_page'), dict(section=section, **data))

    def test_sections_save_only_their_own_fields(self):
        page = self.client.get(reverse('settings_page'), {'tab': 'stock'})
        self.assertEqual(page.status_code, 200)
        self.assertEqual(page.context['active'], 'stock')
        self.assertEqual([s['key'] for s in page.context['sections']],
                         ['company', 'sales', 'receipts', 'tax', 'stock', 'notifications'])
        self.save('receipts', receipt_paper='58mm', receipt_footer='No refunds after 7 days.', order_slips='on')
        config = self.config()
        self.assertEqual((config.receipt_paper, config.receipt_footer, config.order_slips, config.receipt_auto_print),
                         ('58mm', 'No refunds after 7 days.', True, False))
        r = self.save('tax', vat_registered='on', vat_rate='18', tin='1000123456')
        self.assertRedirects(r, reverse('settings_page') + '?tab=tax', fetch_redirect_response=False)
        self.save('sales', enable_blends='on')
        config = self.config()
        self.assertEqual((config.vat_registered, config.tin, config.enable_blends), (True, '1000123456', True))
        # A bad value keeps the section open with its error, and saves nothing
        r = self.save('tax', vat_registered='on', vat_rate='150')
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.context['active'], 'tax')
        self.assertTrue(next(s for s in r.context['sections'] if s['key'] == 'tax')['has_errors'])
        self.assertEqual(self.config().vat_rate, 18)
        self.assertTrue(self.config().enable_blends)                     # other sections untouched

    def test_default_reorder_level_for_new_and_existing_stock(self):
        shop = StoreLocation.objects.create(name='Shop')
        old = Inventory.objects.create(product=Product.objects.create(name='Old'), store=shop)
        self.assertEqual(old.reorder_level, 10)
        self.save('stock', default_reorder_level='25', sales_history_days='30', reorder_cover_days='14')
        new = Inventory.objects.create(product=Product.objects.create(name='New'), store=shop)
        self.assertEqual(new.reorder_level, 25)
        old.refresh_from_db()
        self.assertEqual(old.reorder_level, 10)                         # only when asked
        self.save('stock', default_reorder_level='40', sales_history_days='30', reorder_cover_days='14',
                  apply_to_existing='on')
        self.assertEqual(sorted(Inventory.objects.values_list('reorder_level', flat=True)), [40, 40])

    def test_notification_settings_turn_alerts_and_updates_off(self):
        from app.services.notifications import live_alerts, notify
        shop = StoreLocation.objects.create(name='Shop')
        Inventory.objects.create(product=Product.objects.create(name='Soap'), store=shop, quantity_in_stock=0)
        keys = lambda: {a.key for a in live_alerts(self.admin)}
        self.assertEqual(keys(), {f'stock-{shop.pk}', 'products-unpriced'})
        r = self.save('notifications', alert_transfers='on', alert_expiry='on', alert_expiry_days='14',
                      alert_overdue_days='30', escalate_after_days='3', notify_updates='')
        self.assertEqual(r.status_code, 302)
        self.assertEqual(keys(), set())
        other = User.objects.create_user('other', 'o@example.com', 'pw')
        notify([other], 'transfer', 'k', 'Hello')
        self.assertFalse(other.notifications.exists())                  # updates switched off
        r = self.save('notifications', alert_expiry='on', alert_expiry_days='0', alert_overdue_days='30',
                      escalate_after_days='3')
        self.assertEqual(r.status_code, 200)                            # expiry on needs its days
        self.assertEqual(self.config().alert_expiry_days, 14)

    def test_header_gear_opens_settings_for_those_allowed(self):
        self.assertContains(self.client.get(reverse('notifications')), f'href="{reverse("settings_page")}" title="Settings"')
        from app.models.human_resource import Role, RoleModule, UserProfile
        role = Role.objects.create(name='Sales only')
        RoleModule.objects.create(role=role, module_id=4, module_name='Sales')
        seller = User.objects.create_user('seller', 'x@example.com', 'pw')
        UserProfile.objects.get_or_create(user=seller)[0].roles.add(role)
        self.client.force_login(seller)
        self.assertNotContains(self.client.get(reverse('notifications')), 'title="Settings"')


class RestockTests(TestCase):
    """Low stock reminders with a call to action (app/services/restock.py)."""

    def setUp(self):
        from app.models.organization import Branch
        self.town = Branch.objects.create(name='Town', contact_person='A', contact='1')
        self.shop = StoreLocation.objects.create(name='Shop', branch=self.town)
        self.warehouse = StoreLocation.objects.create(name='Warehouse', is_default=True)
        self.piece = UnitOfMeasure.objects.create(name='Piece', abbreviation='pc')
        self.carton = UnitOfMeasure.objects.create(name='Carton', abbreviation='ctn')
        self.soap = Product.objects.create(name='Soap', sku='SOAP-1')
        ProductUnitPrice.objects.create(product=self.soap, unit=self.piece, conversion_factor=1, price=1000)
        ProductUnitPrice.objects.create(product=self.soap, unit=self.carton, conversion_factor=24, price=22000)
        self.boss = User.objects.create_superuser('boss', 'b@example.com', 'pw')
        self.inv = Inventory.objects.create(product=self.soap, store=self.shop, quantity_in_stock=330, reorder_level=50)
        Inventory.objects.create(product=self.soap, store=self.warehouse, quantity_in_stock=500, reorder_level=50)
        # 300 sold in the last 30 days: 10 a day, leaving 30 (low)
        sale = Sales.objects.create(store=self.shop, recorded_by=self.boss, total_amount=300000, balance=0)
        SalesItem.objects.create(order=sale, product=self.soap, unit=self.piece, quantity=300, sale_price=1000)
        self.inv.refresh_from_db()
        self.acme = Supplier.objects.create(name='Acme')

    def user_with(self, name, *modules, role_name=None):
        from app.models.human_resource import Department, Employee, Role, RoleModule, UserProfile
        role = Role.objects.create(name=role_name or f'role-{name}')
        for m in modules:
            RoleModule.objects.create(role=role, module_id=m, module_name=str(m))
        user = User.objects.create_user(name, f'{name}@example.com', 'pw')
        profile, _ = UserProfile.objects.get_or_create(user=user)
        profile.roles.add(role)
        dept, _ = Department.objects.get_or_create(name='Floor')
        profile.employee = Employee.objects.create(user=user, gender='Male', contact='0', branch=self.town,
                                                   department=dept, date_joined=timezone.localdate())
        profile.save()
        return user

    def test_suggestion_from_recent_sales_and_last_purchase(self):
        from app.services.restock import lines_for, suggested_base
        self.assertEqual(self.inv.quantity_in_stock, 30)
        self.assertIsNotNone(self.inv.low_since)
        line = lines_for(self.shop)[0]
        self.assertEqual((line.per_day, line.days_left, line.suggested), (10, 3, 110))   # 14 days x 10 - 30
        self.assertEqual((line.unit, line.quantity), (self.carton, 5))                    # biggest unit, rounded up
        # A pending order counts as on order; its supplier, unit and cost are suggested
        po = PurchaseOrder.objects.create(supplier=self.acme, store=self.shop, status='PENDING', recorded_by='boss')
        PurchaseOrderItem.objects.create(order=po, product=self.soap, unit=self.carton, quantity=1, unit_cost=20000)
        line = lines_for(self.shop)[0]
        self.assertEqual((line.coming, line.suggested, line.quantity), (24, 86, 4))
        self.assertEqual((line.supplier, line.unit_cost), (self.acme, 20000))
        self.assertEqual(suggested_base(0, 10, 0, 0, 14), 20)                               # no sales: 2 x reorder level

    def test_alerts_skip_stock_on_order_and_snoozed_stores(self):
        from app.services.notifications import live_alerts
        from app.services.restock import snooze
        cashier = self.user_with('cashier', 4)
        keys = lambda u: [a.key for a in live_alerts(u)]
        self.assertEqual(keys(cashier), [f'stock-{self.shop.pk}'])
        snooze(cashier, [self.shop], 1)
        self.assertEqual(keys(cashier), [])
        self.assertIn(f'stock-{self.shop.pk}', keys(self.boss))                            # only for the snoozer
        tr = TransferRequest.objects.create(requested_by=cashier, from_store=self.warehouse, to_store=self.shop)
        from app.models.transactions import TransferRequestItem
        TransferRequestItem.objects.create(transfer_request=tr, product=self.soap, units=self.piece, quantity=100)
        self.assertNotIn(f'stock-{self.shop.pk}', keys(self.boss))                         # on order now

    def test_managers_reorder_into_draft_purchase_orders(self):
        url = reverse('restock_reorder')
        cashier = self.user_with('cashier', 3, 4)
        self.client.force_login(cashier)
        self.assertEqual(self.client.get(url).status_code, 403)                          # not a manager
        manager = self.user_with('manager', 3, role_name='Manager')
        self.client.force_login(manager)
        page = self.client.get(url, {'store': self.shop.pk})
        self.assertEqual([l.product for l in page.context['lines']], [self.soap])
        key = self.inv.pk
        r = self.client.post(url, {'store': self.shop.pk, f'pick-{key}': '1', f'qty-{key}': '5',
                                   f'unit-{key}': self.carton.pk, f'cost-{key}': '21000'})
        self.assertEqual(r.status_code, 200)                                              # no supplier chosen
        self.assertFalse(PurchaseOrder.objects.exists())
        r = self.client.post(url, {'store': self.shop.pk, f'pick-{key}': '1', f'qty-{key}': '5',
                                   f'unit-{key}': self.carton.pk, f'cost-{key}': '21000', f'supplier-{key}': self.acme.pk})
        po = PurchaseOrder.objects.get()
        self.assertRedirects(r, reverse('purchase_order_detail', args=[po.pk]), fetch_redirect_response=False)
        self.assertEqual((po.status, po.store, po.supplier), ('PENDING', self.shop, self.acme))
        item = po.items.get()
        self.assertEqual((item.unit, item.quantity, item.base_quantity, int(item.unit_cost)), (self.carton, 5, 120, 21000))
        self.inv.refresh_from_db()
        self.assertEqual(self.inv.quantity_in_stock, 30)                                  # a draft adds no stock

    def test_cashiers_request_stock_from_another_store(self):
        cashier = self.user_with('cashier', 4)
        self.client.force_login(cashier)
        url = reverse('restock_request')
        page = self.client.get(url)
        self.assertEqual((page.context['store'], page.context['default_source']), (self.shop, self.warehouse.pk))
        key = self.inv.pk
        self.client.post(url, {'store': self.shop.pk, 'from_store': self.warehouse.pk, f'pick-{key}': '1',
                               f'qty-{key}': '110', f'unit-{key}': self.piece.pk})
        tr = TransferRequest.objects.get()
        self.assertEqual((tr.requested_by, tr.from_store, tr.to_store, tr.status), (cashier, self.warehouse, self.shop, 'pending'))
        self.assertEqual([(i.product, i.quantity, i.base_quantity) for i in tr.items.all()], [(self.soap, 110, 110)])

    def test_managers_told_once_when_low_stock_is_left_unordered(self):
        from datetime import timedelta
        from app.services.restock import escalate
        manager = self.user_with('manager', 3, role_name='Manager')
        cashier = self.user_with('cashier', 4)
        self.assertEqual(escalate(), 0)                                                  # low for under 3 days
        Inventory.objects.filter(pk=self.inv.pk).update(low_since=timezone.now() - timedelta(days=4))
        self.assertEqual(escalate(), 1)
        note = manager.notifications.get()
        self.assertEqual(note.kind, 'stock')
        self.assertIn('Soap', note.message)
        self.assertFalse(cashier.notifications.exists())
        self.assertEqual(escalate(), 0)                                                  # once per low spell
        # Restocked above the level: the spell ends
        self.inv.refresh_from_db()
        self.inv.quantity_in_stock = 200
        self.inv.save()
        self.inv.refresh_from_db()
        self.assertEqual((self.inv.low_since, self.inv.escalated_at), (None, None))

    def test_daily_banner_shows_once_and_can_be_snoozed(self):
        cashier = self.user_with('cashier', 4)
        self.client.force_login(cashier)
        first = self.client.get(reverse('notifications'))
        self.assertContains(first, 'Restock reminder')
        self.assertNotContains(self.client.get(reverse('notifications')), 'Restock reminder')
        r = self.client.post(reverse('restock_snooze'), {'days': '1', 'next': reverse('notifications')})
        self.assertRedirects(r, reverse('notifications'), fetch_redirect_response=False)
        from app.models.notifications import StockAlertSnooze
        self.assertEqual(StockAlertSnooze.objects.get(user=cashier).store, self.shop)


class SalesApprovalTests(TestCase):
    """Sales person records, cashier takes payment and approves, then dispatch (app/services/sale_flow.py)."""

    def setUp(self):
        from app.models.finance import PaymentMethod
        from app.models.organization import OrganizationSetting
        config = OrganizationSetting.load()
        config.sales_approval = True
        config.save()
        self.piece = UnitOfMeasure.objects.create(name='Piece', abbreviation='pc')
        self.p = Product.objects.create(name='Sugar')
        ProductUnitPrice.objects.create(product=self.p, unit=self.piece, conversion_factor=1, price=1000)
        self.shop = StoreLocation.objects.create(name='Shop')
        Inventory.objects.create(product=self.p, store=self.shop, quantity_in_stock=100)
        InventoryBatch.objects.create(product=self.p, store=self.shop, quantity=100, remaining_quantity=100, unit_cost=500)
        self.cash = PaymentMethod.objects.create(name='Cash')
        self.seller = self.user_with('seller', 4)
        self.cashier = self.user_with('cashier', 4, 17)
        self.dispatcher = self.user_with('dispatcher', 3, 18)

    def user_with(self, name, *modules):
        from app.models.human_resource import Role, RoleModule, UserProfile
        role = Role.objects.create(name=f'role-{name}')
        for m in modules:
            RoleModule.objects.create(role=role, module_id=m, module_name=str(m))
        user = User.objects.create_user(name, f'{name}@example.com', 'pw', first_name=name.title())
        profile, _ = UserProfile.objects.get_or_create(user=user)
        profile.roles.add(role)
        return user

    def stock(self):
        return Inventory.objects.get(product=self.p, store=self.shop).quantity_in_stock

    def record(self, qty=10, customer=None):
        data = {'store': self.shop.pk, 'amount_paid': qty * 1000, 'balance': 0, 'amount_received': qty * 1000, 'change': 0,
                'total_amount': qty * 1000, 'payment_method': self.cash.pk,
                'items-TOTAL_FORMS': 1, 'items-INITIAL_FORMS': 0, 'items-MIN_NUM_FORMS': 0, 'items-MAX_NUM_FORMS': 1000,
                'items-0-product': self.p.pk, 'items-0-unit': self.piece.pk, 'items-0-quantity': qty,
                'items-0-sale_price': 1000}
        if customer:
            data['customer'] = customer.pk
        self.client.force_login(self.seller)
        r = self.client.post(reverse('record_sale'), data)
        sale = Sales.objects.latest('pk')
        self.assertRedirects(r, reverse('sales_detail', args=[sale.pk]), fetch_redirect_response=False)
        return sale

    def pay(self, sale, paid, received=None, **extra):
        self.client.force_login(self.cashier)
        return self.client.post(reverse('sales_take_payment', args=[sale.pk]),
                                {'payment_method': self.cash.pk, 'amount_paid': paid,
                                 'amount_received': paid if received is None else received, **extra})

    def test_recorded_unpaid_then_paid_at_the_cashier_then_dispatched(self):
        from app.models.finance import CashFlow
        from app.services.notifications import live_alerts
        self.client.force_login(self.seller)
        self.assertContains(self.client.get(reverse('record_sale')), 'Save and send to cashier')
        sale = self.record(10)
        self.assertEqual((sale.stage, sale.amount_paid, sale.balance, sale.payment_method), ('awaiting_payment', 0, 10000, None))
        self.assertEqual(self.stock(), 90)                                                # held from recording
        self.assertNotEqual(self.client.get(reverse('sales_take_payment', args=[sale.pk])).status_code, 200)
        self.assertIn('sales-awaiting', [a.key for a in live_alerts(self.cashier)])
        self.assertNotIn('sales-awaiting', [a.key for a in live_alerts(self.seller)])

        r = self.pay(sale, 4000)                                                          # walk-in: in full only
        self.assertEqual(r.status_code, 200)
        sale.refresh_from_db()
        self.assertEqual(sale.stage, 'awaiting_payment')
        r = self.pay(sale, 10000, received=20000)
        self.assertRedirects(r, reverse('sales_cashier'), fetch_redirect_response=False)
        sale.refresh_from_db()
        self.assertEqual((sale.stage, sale.amount_paid, sale.change, sale.status, sale.approved_by),
                         ('ready', 10000, 10000, 'FULFILLED', self.cashier))
        self.assertEqual(sum(c.amount for c in CashFlow.objects.filter(reference=sale.receipt_no)), 10000)
        self.assertEqual(self.seller.notifications.get().title, f'Sale #{sale.receipt_no} paid: ready to dispatch')
        self.assertIn('sales-ready', [a.key for a in live_alerts(self.dispatcher)])
        self.assertNotIn('sales-ready', [a.key for a in live_alerts(self.seller)])        # no Dispatch permission

        self.client.force_login(self.seller)
        self.assertNotEqual(self.client.post(reverse('sales_mark_dispatched', args=[sale.pk])).status_code, 302)
        sale.refresh_from_db()
        self.assertEqual(sale.stage, 'ready')
        self.client.force_login(self.dispatcher)
        self.client.post(reverse('sales_mark_dispatched', args=[sale.pk]))
        sale.refresh_from_db()
        self.assertEqual((sale.stage, sale.dispatched_by), ('dispatched', self.dispatcher))
        self.assertEqual(self.stock(), 90)

    def test_dispatch_needs_payment_first_and_rejection_returns_stock(self):
        sale = self.record(10)
        self.client.force_login(self.dispatcher)
        self.client.post(reverse('sales_mark_dispatched', args=[sale.pk]))
        sale.refresh_from_db()
        self.assertEqual(sale.stage, 'awaiting_payment')
        self.pay(sale, 0, action='reject', reason='Customer left')
        sale.refresh_from_db()
        self.assertTrue(sale.is_cancelled)
        self.assertIn('Customer left', sale.cancellation_reason)
        self.assertEqual(self.stock(), 100)

    def test_named_customer_can_leave_a_balance_within_the_credit_limit(self):
        from app.models.customers import Customer, Payment
        customer = Customer.objects.create(name='Jane', credit_limit=6000)
        sale = self.record(10, customer=customer)                                         # not refused at recording
        r = self.pay(sale, 3000)                                                          # 7,000 owing: over the limit
        self.assertContains(r, 'over their credit limit')
        r = self.pay(sale, 5000)
        sale.refresh_from_db()
        customer.refresh_from_db()
        self.assertEqual((sale.stage, sale.amount_paid, sale.balance), ('ready', 5000, 5000))
        self.assertEqual(customer.balance, 5000)
        self.assertEqual(Payment.objects.get(reference=sale.receipt_no).amount, 5000)

    def test_switched_off_sales_are_paid_and_handed_over_at_the_counter(self):
        from app.models.organization import OrganizationSetting
        config = OrganizationSetting.load()
        config.sales_approval = False
        config.save()
        self.client.force_login(self.seller)
        self.client.post(reverse('record_sale'), {
            'store': self.shop.pk, 'amount_paid': 2000, 'balance': 0, 'amount_received': 2000, 'change': 0, 'total_amount': 2000,
            'payment_method': self.cash.pk, 'items-TOTAL_FORMS': 1, 'items-INITIAL_FORMS': 0,
            'items-MIN_NUM_FORMS': 0, 'items-MAX_NUM_FORMS': 1000, 'items-0-product': self.p.pk,
            'items-0-unit': self.piece.pk, 'items-0-quantity': 2, 'items-0-sale_price': 1000})
        sale = Sales.objects.get()
        self.assertEqual((sale.stage, sale.amount_paid, sale.status), ('', 2000, 'FULFILLED'))

    def test_to_dispatch_menu_item_with_the_dispatch_permission(self):
        from app.models.organization import OrganizationSetting
        storekeeper = self.user_with('storekeeper', 3, 18)
        menu = lambda: {i['label']: i for i in self.client.get(reverse('index_page')).context['app_menu']}
        sale = self.record(2)
        self.pay(sale, 2000)
        self.client.force_login(storekeeper)
        sales_menu = {c['label']: c for c in menu()['Sales']['children']}
        self.assertEqual(list(sales_menu), ['To Dispatch'])                               # no Sales access otherwise
        self.assertEqual((sales_menu['To Dispatch']['url_name'], sales_menu['To Dispatch']['badge']), ('sales_dispatch', 1))
        self.client.force_login(self.seller)                                              # no Dispatch permission
        self.assertNotIn('To Dispatch', [c['label'] for c in menu()['Sales']['children']])
        self.client.force_login(storekeeper)
        config = OrganizationSetting.load()
        config.sales_approval = False
        config.save()
        self.assertNotIn('Sales', menu())

    def test_sales_list_shows_sales_staff_their_own_sales(self):
        from app.models.human_resource import Role, RoleModule
        mine = self.record(1)
        other = self.user_with('other', 4)
        theirs = Sales.objects.create(store=self.shop, recorded_by=other, total_amount=1000, balance=1000)
        gone = Sales.objects.create(store=self.shop, recorded_by=self.seller, total_amount=1000, balance=1000)
        gone.cancel_sale(self.seller, 'mistake')
        self.client.force_login(self.seller)
        listed = lambda **q: [s.pk for s in self.client.get(reverse('sales_list'), q).context['sales']]
        self.assertEqual(listed(), [mine.pk])
        self.assertEqual(listed(show_cancelled='true'), [gone.pk])                        # was always empty
        manager = self.user_with('manager', 4)
        manager.profile.roles.add(Role.objects.create(name='Manager'))
        self.client.force_login(manager)
        self.assertEqual(set(listed()), {mine.pk, theirs.pk})

    def test_queues_as_cards_with_side_panel_and_in_place_actions(self):
        import time
        from datetime import timedelta
        xhr = {'HTTP_X_REQUESTED_WITH': 'XMLHttpRequest'}
        sale = self.record(10)
        Sales.objects.filter(pk=sale.pk).update(created_at=timezone.now() - timedelta(minutes=20))
        self.client.force_login(self.cashier)

        # The queue's cards, and just the cards when refreshing
        page = self.client.get(reverse('sales_cashier'))
        card = page.context['waiting'][0]
        self.assertEqual((card.pk, card.item_count, card.wait_level, card.wait_text), (sale.pk, 1, 'late', '20 min'))
        part = self.client.get(reverse('sales_cashier'), {'part': 'queue'}, HTTP_X_BACKGROUND_REFRESH='1')
        self.assertTemplateUsed(part, 'sales/_cashier_queue.html')
        self.assertNotContains(part, '<html')

        # The side panel, a refusal shown in it, then the payment
        url = reverse('sales_take_payment', args=[sale.pk])
        panel = self.client.get(url, **xhr).json()
        self.assertFalse(panel['ok'])
        self.assertIn('data-panel-form', panel['html'])
        r = self.client.post(url, {'payment_method': self.cash.pk, 'amount_paid': 4000, 'amount_received': 4000}, **xhr).json()
        self.assertIn('must pay the full', r['html'])
        r = self.client.post(url, {'payment_method': self.cash.pk, 'amount_paid': 10000, 'amount_received': 20000}, **xhr).json()
        self.assertTrue(r['ok'])
        self.assertIn('Give change: 10,000', r['message'])

        # Dispatch in place
        self.client.force_login(self.dispatcher)
        self.assertEqual([s.pk for s in self.client.get(reverse('sales_dispatch'), {'part': 'queue'}).context['ready']],
                         [sale.pk])
        r = self.client.post(reverse('sales_mark_dispatched', args=[sale.pk]), **xhr).json()
        self.assertTrue(r['ok'])
        r = self.client.post(reverse('sales_mark_dispatched', args=[sale.pk]), **xhr).json()
        self.assertFalse(r['ok'])                                                         # already dispatched

        # Background refreshes don't keep an idle session alive
        session = self.client.session
        session['last_activity'] = time.time() - 120
        session.save()
        self.client.get(reverse('sales_dispatch'), {'part': 'queue'}, HTTP_X_BACKGROUND_REFRESH='1')
        self.assertLess(self.client.session['last_activity'], time.time() - 100)

    def test_order_slip_then_receipt_then_copies(self):
        from app.models.receipts import SalePrint
        xhr = {'HTTP_X_REQUESTED_WITH': 'XMLHttpRequest'}
        sale = self.record(10)
        receipt = reverse('sale_receipt', args=[sale.pk])

        # Saving prints the order slip on the next page, once
        page = self.client.get(reverse('sales_detail', args=[sale.pk]))
        self.assertContains(page, f'src="{receipt}?kind=slip&amp;auto=1"')
        self.assertNotContains(self.client.get(reverse('sales_detail', args=[sale.pk])), 'title="Receipt"')
        slip = self.client.get(receipt)                                                   # unpaid: a slip whatever asked
        self.assertTrue(slip.context['is_slip'])
        self.assertContains(slip, 'Not a receipt: pay at the cashier')
        self.assertContains(slip, '<svg class="barcode"')

        # Paying prints the receipt from the cashier's queue
        self.client.force_login(self.cashier)
        r = self.client.post(reverse('sales_take_payment', args=[sale.pk]),
                             {'payment_method': self.cash.pk, 'amount_paid': 10000, 'amount_received': 20000}, **xhr).json()
        self.assertEqual(r['print_url'], f'{receipt}?auto=1')
        first = self.client.get(receipt)
        self.assertFalse(first.context['is_slip'])
        self.assertEqual(first.context['copy_number'], 0)
        self.assertContains(first, 'Change')
        self.assertNotContains(first, 'COPY')
        again = self.client.get(receipt, {'paper': 'a4'})
        self.assertContains(again, 'COPY &middot; printed 2 times')
        self.assertContains(again, 'class="items"')
        self.assertEqual(list(sale.prints.values_list('kind', flat=True)), ['slip', 'receipt', 'receipt'])

        # Dispatchers may print (to check), others without Sales/Cashier/Dispatch may not
        self.client.force_login(self.dispatcher)
        self.assertEqual(self.client.get(receipt).status_code, 200)
        self.client.force_login(self.user_with('clerk', 2))
        self.assertEqual(self.client.get(receipt).status_code, 403)

    def test_printing_settings(self):
        from app.models.organization import OrganizationSetting
        config = OrganizationSetting.load()
        config.order_slips = False
        config.save()
        sale = self.record(1)
        self.assertNotContains(self.client.get(reverse('sales_detail', args=[sale.pk])), 'title="Receipt"')
        self.assertEqual(self.client.get(reverse('sale_receipt', args=[sale.pk])).status_code, 404)
        config.sales_approval, config.receipt_auto_print = False, False
        config.save()
        self.client.post(reverse('record_sale'), {
            'store': self.shop.pk, 'amount_paid': 1000, 'balance': 0, 'amount_received': 1000, 'change': 0,
            'total_amount': 1000, 'payment_method': self.cash.pk, 'items-TOTAL_FORMS': 1, 'items-INITIAL_FORMS': 0,
            'items-MIN_NUM_FORMS': 0, 'items-MAX_NUM_FORMS': 1000, 'items-0-product': self.p.pk,
            'items-0-unit': self.piece.pk, 'items-0-quantity': 1, 'items-0-sale_price': 1000})
        self.assertNotContains(self.client.get(reverse('sales_list')), 'title="Receipt"')      # auto print off
        paid = Sales.objects.latest('pk')
        page = self.client.get(reverse('sales_detail', args=[paid.pk]))
        self.assertContains(page, 'Print receipt')

    def test_sales_board_by_stage(self):
        from datetime import timedelta
        waiting, ready, done, earlier = (self.record(n) for n in (1, 2, 3, 4))
        for sale in (ready, done, earlier):
            self.pay(sale, sale.total_amount)
        self.client.force_login(self.dispatcher)
        for sale in (done, earlier):
            self.client.post(reverse('sales_mark_dispatched', args=[sale.pk]))
        Sales.objects.filter(pk=earlier.pk).update(dispatched_at=timezone.now() - timedelta(days=1))
        other = self.user_with('other', 4)
        theirs = Sales.objects.create(store=self.shop, recorded_by=other, total_amount=5000, balance=5000,
                                      stage='awaiting_payment')
        second = StoreLocation.objects.create(name='Second')
        board = lambda **q: self.client.get(reverse('sales_board'), q)
        columns = lambda r: {c['key']: ([s.pk for s in c['sales']], c['count'], c['amount']) for c in r.context['columns']}

        self.client.force_login(self.seller)                                              # own sales, no buttons
        page = board()
        self.assertEqual(columns(page), {'waiting': ([waiting.pk], 1, 1000), 'ready': ([ready.pk], 1, 2000),
                                         'done': ([done.pk], 1, 3000)})
        self.assertNotContains(page, 'data-open-panel')
        self.assertNotContains(page, 'data-dispatch-form')

        self.client.force_login(self.cashier)                                             # the whole store's
        page = board()
        self.assertEqual(columns(page)['waiting'], ([waiting.pk, theirs.pk], 2, 6000))
        self.assertContains(page, 'data-open-panel')
        self.assertContains(page, 'id="payment-panel"')
        self.assertNotContains(page, 'data-dispatch-form')
        self.assertEqual(columns(board(store=second.pk))['waiting'], ([], 0, 0))
        self.assertEqual(board(store='junk').status_code, 200)
        part = board(part='queue')
        self.assertNotContains(part, '<html')
        self.client.force_login(self.user_with('clerk', 2))
        self.assertEqual(board().status_code, 403)

    def test_customer_screen_is_public_by_key_and_shows_numbers_only(self):
        from datetime import timedelta
        from app.models.customers import Customer
        from app.models.human_resource import Role
        customer = Customer.objects.create(name='Jane Private')
        waiting, ready, old = self.record(1), self.record(2, customer=customer), self.record(3)
        for sale in (ready, old):
            self.pay(sale, sale.total_amount)
        Sales.objects.filter(pk=old.pk).update(approved_at=timezone.now() - timedelta(days=1))
        page = reverse('customer_screens')

        # Managers switch it on; dispatch staff can only open it
        self.client.force_login(self.dispatcher)
        self.assertNotContains(self.client.get(page), 'Switch on')
        self.assertEqual(self.client.post(page, {'store': self.shop.pk}).status_code, 403)
        manager = self.user_with('manager', 18)
        manager.profile.roles.add(Role.objects.create(name='Manager'))
        self.client.force_login(manager)
        self.client.post(page, {'store': self.shop.pk})
        self.shop.refresh_from_db()
        address = reverse('customer_screen', args=[self.shop.screen_key])
        self.assertContains(self.client.get(page), address)

        self.client.logout()
        screen = self.client.get(address)
        self.assertEqual([n['id'] for n in screen.context['ready']], [ready.pk])          # not yesterday's
        self.assertEqual([n['id'] for n in screen.context['waiting']], [waiting.pk])
        self.assertContains(screen, ready.receipt_no.rpartition('-')[2])
        for private in ('Jane Private', 'Sugar', '2,000', '2000'):
            self.assertNotContains(screen, private)
        self.assertIn('no-store', screen['Cache-Control'])
        self.assertNotContains(self.client.get(address, {'part': 'numbers'}), '<html')
        self.client.force_login(self.dispatcher)
        self.client.post(reverse('sales_mark_dispatched', args=[ready.pk]))
        self.assertEqual(self.client.get(address).context['ready'], [])

        # A new address, or off: the old one stops working
        self.client.force_login(manager)
        self.client.post(page, {'store': self.shop.pk})
        self.assertEqual(self.client.get(address).status_code, 404)
        self.shop.refresh_from_db()
        address = reverse('customer_screen', args=[self.shop.screen_key])
        self.client.post(page, {'store': self.shop.pk, 'action': 'off'})
        self.assertEqual(self.client.get(address).status_code, 404)
        self.assertEqual(self.client.get(reverse('customer_screen', args=['None'])).status_code, 404)


class UserManagementAccessTests(TestCase):
    """User and role management: admins and managers only, whatever the role's modules say."""

    def user_with(self, name, modules, role_name=None, superuser_role=False):
        from app.models.human_resource import Role, RoleModule, UserProfile
        role = Role.objects.create(name=role_name or f'role-{name}', is_superuser=superuser_role)
        for m in modules:
            RoleModule.objects.get_or_create(role=role, module_id=m, defaults={'module_name': str(m)})
        user = User.objects.create_user(name, f'{name}@example.com', 'pw')
        profile, _ = UserProfile.objects.get_or_create(user=user)
        profile.roles.add(role)
        return user

    def can_open(self, user):
        self.client.force_login(user)
        pages = [self.client.get(reverse(n)).status_code for n in ('users_list_page', 'roles_list_page')]
        menu = [i['label'] for i in self.client.get(reverse('index_page')).context['app_menu']]
        return pages, 'User Management' in menu

    def test_only_admins_and_managers(self):
        clerk = self.user_with('clerk', [1, 4, 7, 15])                  # ticked, but not a manager
        self.assertEqual(self.can_open(clerk), ([403, 403], False))
        manager = self.user_with('manager', [1, 2, 3], role_name='Manager')  # not ticked, but a manager
        self.assertEqual(self.can_open(manager), ([200, 200], True))
        admin = self.user_with('admin', [1], role_name='Admin', superuser_role=True)
        self.assertEqual(self.can_open(admin), ([200, 200], True))

    def test_managers_cannot_make_admins_or_touch_admin_accounts(self):
        from app.models.human_resource import Role
        manager = self.user_with('manager', [1], role_name='Manager')
        admin = self.user_with('admin', [1], role_name='Admin', superuser_role=True)
        clerk = self.user_with('clerk', [1, 4])
        admin_role, sales_role = Role.objects.get(name='Admin'), Role.objects.get(name='role-clerk')
        self.client.force_login(manager)

        # The Admin role: not given, edited, deleted, nor offered
        r = self.client.post(reverse('role_assign_to_user_page', args=[admin_role.pk, manager.pk]))
        self.assertEqual(r.status_code, 403)
        self.client.post(reverse('role_bulk_assign_page', args=[admin_role.pk]), {'user_ids': [manager.pk]})
        self.assertFalse(manager.profile.roles.filter(is_superuser=True).exists())
        self.assertEqual(self.client.get(reverse('role_edit_page', args=[admin_role.pk])).status_code, 403)
        self.assertEqual(self.client.get(reverse('role_delete_page', args=[admin_role.pk])).status_code, 403)
        form = self.client.get(reverse('user_assign_role_page', args=[clerk.pk])).context['form']
        self.assertNotIn(admin_role, form.fields['roles'].queryset)
        self.client.post(reverse('user_assign_role_page', args=[manager.pk]), {'roles': [admin_role.pk]})
        manager.refresh_from_db()
        self.assertFalse(manager.is_superuser or manager.profile.roles.filter(is_superuser=True).exists())

        # No new or edited role becomes an admin role
        self.client.post(reverse('role_create_page'), {'name': 'Sneaky', 'is_active': 'on', 'is_superuser': 'on'})
        self.assertFalse(Role.objects.get(name='Sneaky').is_superuser)
        self.client.post(reverse('role_edit_page', args=[sales_role.pk]),
                         {'name': sales_role.name, 'is_active': 'on', 'is_superuser': 'on'})
        sales_role.refresh_from_db()
        self.assertFalse(sales_role.is_superuser)

        # Admin accounts are left alone
        for name in ('user_edit_page', 'user_delete_page', 'user_assign_role_page'):
            self.assertEqual(self.client.get(reverse(name, args=[admin.pk])).status_code, 403, name)
        self.client.post(reverse('user_delete_page', args=[admin.pk]), {'action': 'deactivate'})
        admin.refresh_from_db()
        self.assertTrue(admin.is_active)

        # Ordinary users and roles: managers still manage them
        self.assertEqual(self.client.get(reverse('user_edit_page', args=[clerk.pk])).status_code, 200)
        self.client.post(reverse('role_assign_to_user_page', args=[sales_role.pk, manager.pk]))
        self.assertTrue(manager.profile.roles.filter(pk=sales_role.pk).exists())

        # Admins can do all of it
        self.client.force_login(admin)
        self.client.post(reverse('role_assign_to_user_page', args=[admin_role.pk, clerk.pk]))
        self.assertTrue(clerk.profile.roles.filter(pk=admin_role.pk).exists())


class LogoutTests(TestCase):
    """Logout really signs out, and pages seen while signed in can't come back from the browser cache."""

    def setUp(self):
        from django.contrib.auth.models import User
        self.user = User.objects.create_superuser('boss', 'boss@example.com', 'x')
        self.client.force_login(self.user)

    def test_header_logout_signs_out_and_goes_to_plain_login(self):
        page = self.client.get(reverse('index_page'))
        self.assertContains(page, f'href="{reverse("logout")}"')
        self.assertNotContains(page, f'class="dropdown-item logout pb-0" href="{reverse("login")}"')
        self.assertIn('no-store', page['Cache-Control'])

        r = self.client.get(reverse('logout'))
        self.assertRedirects(r, reverse('login'), fetch_redirect_response=False)       # no ?next=
        self.assertNotIn('_auth_user_id', self.client.session)
        # Going back to the page asks the server, which sends to the login page
        back = self.client.get(reverse('index_page'))
        self.assertEqual(back.status_code, 302)
        self.assertIn(reverse('login'), back['Location'])

    def test_inactivity_logout_keeps_the_message(self):
        r = self.client.get(reverse('logout'), {'timeout': 1})
        self.assertRedirects(r, reverse('login') + '?timeout=1', fetch_redirect_response=False)
        self.assertNotIn('_auth_user_id', self.client.session)


class ProductExportTests(TestCase):
    """Products page export (Excel/CSV): admins only, with the page's filters."""

    def setUp(self):
        from app.models.products import Category
        self.admin = User.objects.create_superuser('boss', 'boss@example.com', 'x')
        piece = UnitOfMeasure.objects.create(name='Piece', abbreviation='pc')
        box = UnitOfMeasure.objects.create(name='Box', abbreviation='bx')
        oils = Category.objects.create(name='Oils')
        self.oil = Product.objects.create(name='Engine Oil', brand='Shell', category=oils)
        ProductUnitPrice.objects.create(product=self.oil, unit=piece, conversion_factor=1, price=25000)
        ProductUnitPrice.objects.create(product=self.oil, unit=box, conversion_factor=12, price=280000)
        ProductUnitPrice.objects.create(product=self.oil, unit=piece, conversion_factor=1, price=23000,
                                        price_level=ProductUnitPrice.WHOLESALE)
        store = StoreLocation.objects.create(name='Shop')
        Inventory.objects.create(product=self.oil, store=store, quantity_in_stock=40)
        Product.objects.create(name='Brake Pads', brand='Bosch', is_active=False)

    def test_admin_exports_csv_and_excel_with_filters(self):
        import csv as csv_mod, io, openpyxl
        self.client.force_login(self.admin)
        page = self.client.get(reverse('products_page'))
        self.assertContains(page, reverse('products_export', args=['xlsx']))

        r = self.client.get(reverse('products_export', args=['csv']))
        self.assertEqual(r['Content-Type'], 'text/csv')
        rows = list(csv_mod.reader(io.StringIO(r.content.decode())))
        self.assertEqual(rows[0][:3], ['Product', 'SKU', 'Barcode'])
        self.assertEqual([row[0] for row in rows[1:]], ['Brake Pads', 'Engine Oil'])
        oil = dict(zip(rows[0], rows[2]))
        self.assertEqual((oil['Category'], oil['Base unit'], oil['Base retail price'], oil['Available stock']),
                         ('Oils', 'Piece', '25000', '40'))
        self.assertEqual(oil['Retail prices'], 'Piece: 25,000; Box (x12): 280,000')
        self.assertEqual(oil['Wholesale prices'], 'Piece: 23,000')

        r = self.client.get(reverse('products_export', args=['xlsx']), {'status': 'active', 'search': 'oil'})
        ws = openpyxl.load_workbook(io.BytesIO(r.content)).active
        self.assertEqual([c.value for c in ws[5]][:2], ['Engine Oil', self.oil.sku])
        self.assertEqual(ws.max_row, 5)                                    # only the filtered product

    def test_only_admins(self):
        from app.models.human_resource import Role, RoleModule, UserProfile
        clerk = User.objects.create_user('clerk', 'clerk@example.com', 'x')
        role = Role.objects.create(name='Stores')
        RoleModule.objects.create(role=role, module_id=2, module_name='2')
        UserProfile.objects.get_or_create(user=clerk)[0].roles.add(role)
        self.client.force_login(clerk)
        page = self.client.get(reverse('products_page'))
        self.assertEqual(page.status_code, 200)
        self.assertNotContains(page, reverse('products_export', args=['xlsx']))
        self.assertEqual(self.client.get(reverse('products_export', args=['csv'])).status_code, 403)
