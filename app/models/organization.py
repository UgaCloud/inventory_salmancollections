from django.db import models
from django.urls import reverse
from AbstractModels.singleton import SingletonModel
from app.constants import *

class Currency(models.Model):
    code = models.CharField(max_length=10, unique=True, default="UGX")
    desc = models.CharField(max_length=20, default="Ugandan Shillings")
    cost = models.CharField(max_length=20, default="1")

    def __str__(self):
        return self.code


class OrganizationSetting(SingletonModel):
    
    country = models.CharField(max_length=40, choices=COUNTRIES, default="Uganda")
    city = models.CharField(max_length=40, default="Kampala")
    address = models.CharField(max_length=50, default="None")
    postal = models.CharField(max_length=50, default="None")
    website = models.CharField(max_length=50, default="None")
    organization_name = models.CharField(max_length=50, default="None")
    organization_motto = models.CharField(max_length=150, blank=True, null=True)
    mobile = models.CharField(max_length=20, blank=True, null=True)
    office_phone_number1 = models.CharField(max_length=20, blank=True, null=True)
    office_phone_number2 = models.CharField(max_length=40, blank=True, null=True)
    organization_logo = models.ImageField(upload_to="logo", blank=True)
    app_name = models.CharField(max_length=20, default="Inventory")
    currency = models.CharField(max_length=50, choices=CURRENCY_CHOICES, default='UGX')
    # Feature switches: each client turns on only what its business uses
    enable_blends = models.BooleanField(
        default=False, verbose_name='Sell blends',
        help_text='Sell several products mixed into one bottle at a fixed price '
                  '(e.g. perfume blends). Adds Add Blend to Record Sale and a Blends menu.')
    # Sales person records, cashier takes the money, then the goods go out
    # (app/services/sale_flow.py)
    sales_approval = models.BooleanField(
        default=False, verbose_name='Cashier approves sales before dispatch',
        help_text='The sales person records the sale without payment; a cashier receives the money and '
                  'approves it; only then are the items handed over (marked dispatched). Stock is held '
                  'from the moment the sale is recorded and goes back if the cashier rejects it.')
    # Receipts (app/services/receipts.py), printed from the browser
    RECEIPT_PAPER_CHOICES = [('80mm', '80 mm roll (thermal)'), ('58mm', '58 mm roll (thermal)'), ('a4', 'A4 page')]
    receipt_paper = models.CharField(max_length=5, choices=RECEIPT_PAPER_CHOICES, default='80mm',
                                     verbose_name='Paper', help_text='The paper in the receipt printer.')
    receipt_footer = models.TextField(blank=True, default='Thank you for shopping with us.',
                                      verbose_name='Message at the bottom',
                                      help_text='For example a thank-you note or the returns policy.')
    receipt_show_logo = models.BooleanField(default=True, verbose_name='Show the logo')
    receipt_auto_print = models.BooleanField(
        default=True, verbose_name='Print automatically',
        help_text='Open the print window as soon as a sale is saved, or paid at the cashier.')
    order_slips = models.BooleanField(
        default=True, verbose_name='Order slips',
        help_text='With the cashier step on: the sales person prints a slip ("not a receipt, pay at the '
                  'cashier") for the customer to take to the cashier.')
    # VAT: selling prices include VAT; it is taken out of each sale at the
    # rate in force when the sale is made (app/services/vat.py)
    vat_registered = models.BooleanField(
        default=False, verbose_name='VAT registered',
        help_text='Prices include VAT: the VAT in each sale is set aside for the tax authority, '
                  'and VAT paid on purchases is claimed back. Adds the VAT Return report.')
    vat_rate = models.DecimalField(max_digits=5, decimal_places=2, default=18, verbose_name='VAT rate (%)')
    tin = models.CharField(max_length=30, blank=True, verbose_name='TIN',
                           help_text='Tax identification number, printed on receipts.')

    # Stock defaults
    default_reorder_level = models.PositiveIntegerField(
        default=10, verbose_name='Default reorder level',
        help_text='In base units. Given to a product when it is first stocked in a store; '
                  'each store\'s level can still be changed on the product\'s page.')

    # Restocking low stock (app/services/restock.py): suggested quantities
    # come from recent sales
    sales_history_days = models.PositiveSmallIntegerField(
        default=30, verbose_name='Sales history (days)',
        help_text='Suggested reorder quantities use the average daily sales over this many days.')
    reorder_cover_days = models.PositiveSmallIntegerField(
        default=14, verbose_name='Order enough for (days)',
        help_text='A reorder or stock request suggests enough to last this many days at that rate.')

    # Notifications (app/services/notifications.py): which alerts the header
    # bell shows, and when
    alert_low_stock = models.BooleanField(default=True, verbose_name='Low and out of stock',
                                          help_text='Products at or below their reorder level, for everyone in that store.')
    alert_transfers = models.BooleanField(default=True, verbose_name='Transfers and adjustments',
                                          help_text='Requests to approve or send, stock on its way, adjustments to apply.')
    alert_purchases = models.BooleanField(default=True, verbose_name='Purchase orders',
                                          help_text='Orders not received yet, and those past their expected date.')
    alert_expiry = models.BooleanField(default=True, verbose_name='Expiring batches')
    alert_expiry_days = models.PositiveSmallIntegerField(default=30, verbose_name='Warn this many days before expiry')
    alert_customers = models.BooleanField(default=True, verbose_name='Customer balances',
                                          help_text='Customers over their credit limit or long overdue.')
    alert_overdue_days = models.PositiveSmallIntegerField(default=30, verbose_name='Overdue after (days)',
                                                          help_text='A sale unpaid for longer than this is overdue.')
    alert_unpriced = models.BooleanField(default=True, verbose_name='Products without a price')
    escalate_after_days = models.PositiveSmallIntegerField(
        default=3, verbose_name='Tell managers after (days)',
        help_text='When a product stays low this many days with nothing ordered, managers are told. 0 turns it off.')
    notify_updates = models.BooleanField(
        default=True, verbose_name='Updates to the people concerned',
        help_text='Tell people when their transfer requests are approved or rejected, '
                  'their stock is sent or received, and their adjustments are applied.')
    
class Branch(models.Model):

    name = models.CharField(max_length=100)
    location = models.TextField(blank=True)
    contact_person = models.CharField(max_length=150)
    contact = models.CharField(max_length=20)
    is_active = models.BooleanField(default=True)

    class Meta:
        verbose_name = ("Branch")
        verbose_name_plural = ("Branches")

    def __str__(self):
        return self.name

    def get_absolute_url(self):
        return reverse("Branch_detail", kwargs={"pk": self.pk})
  
