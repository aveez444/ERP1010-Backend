# apps/finance/signals.py
"""
Keeps ERP masters and Finance ledgers in step: saving a Customer / Vendor (or one of its addresses, contacts or
bank details) creates or updates its Sundry Debtor / Creditor ledger. Nothing happens until Finance is set up for
the company; setup then makes ledgers for every existing customer and vendor (erp_link.after_setup).

A Finance problem never stops the ERP save — it is logged instead.
"""
import logging

from django.db import transaction
from django.db.models.signals import post_save
from django.dispatch import receiver

log = logging.getLogger(__name__)


def _safe(fn, obj):
    try:
        with transaction.atomic():
            fn(obj)
    except Exception as exc:
        log.warning('Finance ledger sync failed for %s: %s', obj, exc)


def _customer(customer):
    from apps.finance.erp_link import sync_customer
    _safe(sync_customer, customer)


def _vendor(vendor):
    from apps.finance.erp_link import sync_vendor
    _safe(sync_vendor, vendor)


@receiver(post_save, sender='customers.Customer')
def handle_customer_save(sender, instance, **kwargs):
    _customer(instance)


@receiver(post_save, sender='customers.CustomerAddress')
@receiver(post_save, sender='customers.CustomerPOC')
def handle_customer_detail_save(sender, instance, **kwargs):
    _customer(instance.customer)


@receiver(post_save, sender='vendors.Vendor')
def handle_vendor_save(sender, instance, **kwargs):
    _vendor(instance)


@receiver(post_save, sender='vendors.VendorAddress')
@receiver(post_save, sender='vendors.VendorContact')
@receiver(post_save, sender='vendors.VendorBankDetail')
def handle_vendor_detail_save(sender, instance, **kwargs):
    _vendor(instance.vendor)
