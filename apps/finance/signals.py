# apps/finance/signals.py

from django.db.models.signals import post_save
from django.dispatch import receiver

@receiver(post_save, sender='customers.Customer')
def handle_customer_save(sender, instance, created, **kwargs):
    """Auto-sync customer into Chart of Accounts as a Sundry Debtor Ledger."""
    try:
        from apps.finance.services import sync_customer_ledger
        sync_customer_ledger(instance)
    except Exception as e:
        # Prevent customer save from failing if finance is uninitialized
        pass


@receiver(post_save, sender='vendors.Vendor')
def handle_vendor_save(sender, instance, created, **kwargs):
    """Auto-sync vendor into Chart of Accounts as a Sundry Creditor Ledger."""
    try:
        from apps.finance.services import sync_vendor_ledger
        sync_vendor_ledger(instance)
    except Exception as e:
        pass
