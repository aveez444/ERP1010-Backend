import pandas as pd

from django.core.management.base import BaseCommand
from django.contrib.auth.models import User

from apps.tenants.models import Tenant
from apps.accounts.models import TenantUser
from apps.customers.models import Customer, CustomerAddress, CustomerPOC


# ---------- CLEANERS ----------
def clean_str(value):
    if pd.isna(value):
        return ""
    return str(value).strip()


def clean_int(value):
    if pd.isna(value) or str(value).strip() in ["", "-", "NULL"]:
        return None
    try:
        return int(float(value))
    except (TypeError, ValueError):
        return None


def clean_decimal(value):
    if pd.isna(value) or str(value).strip() in ["", "-", "NULL"]:
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def clean_bool(value):
    if pd.isna(value):
        return False
    if isinstance(value, (int, float)):
        return int(value) == 1
    return str(value).strip().lower() in ["1", "true", "yes", "y"]


def map_tier(value):
    val = str(value).strip().upper()
    if val in ["A", "B", "C"]:
        return val
    return "C"


# ---------- COMMAND ----------
class Command(BaseCommand):

    help = "Import customers from Excel for a specific tenant"

    def add_arguments(self, parser):
        parser.add_argument(
            "file_path",
            type=str,
            help="Path to the Excel file"
        )

        parser.add_argument(
            "--tenant",
            type=str,
            required=True,
            help="Tenant subdomain/company code to import data for"
        )

    def handle(self, *args, **kwargs):

        file_path = kwargs["file_path"]
        tenant_code = kwargs["tenant"]

        # ---------- GET TENANT ----------
        try:
            tenant = Tenant.objects.get(
                subdomain=tenant_code,
                is_active=True
            )
        except Tenant.DoesNotExist:
            self.stdout.write(
                self.style.ERROR(
                    f"Tenant '{tenant_code}' not found or inactive"
                )
            )
            return

        # ---------- GET A USER FROM THIS TENANT ----------
        tenant_user = (
            TenantUser.objects
            .filter(tenant=tenant, is_active=True)
            .select_related("user")
            .first()
        )

        user = tenant_user.user if tenant_user else None

        # ---------- READ EXCEL ----------
        try:
            df = pd.read_excel(file_path, header=1)
            df.columns = df.columns.str.strip()
        except Exception as e:
            self.stdout.write(
                self.style.ERROR(f"Unable to read Excel file: {e}")
            )
            return

        self.stdout.write(
            f"Importing customers for tenant: {tenant.company_name} "
            f"({tenant.subdomain})"
        )
        self.stdout.write(f"Columns detected: {df.columns.tolist()}")

        created = 0
        skipped = 0

        for index, row in df.iterrows():

            company_name = clean_str(row.get("NAME"))

            if not company_name:
                skipped += 1
                continue

            # ---------- PREVENT DUPLICATES WITHIN THIS TENANT ----------
            if Customer.objects.filter(
                tenant=tenant,
                company_name=company_name
            ).exists():
                skipped += 1
                continue

            try:
                customer = Customer.objects.create(
                    tenant=tenant,
                    company_name=company_name,
                    tier=map_tier(row.get("Category")),
                    country=clean_str(row.get("COUNTRY")),
                    state=clean_str(row.get("STATE")),
                    city=clean_str(row.get("CITY")),
                    telephone_primary=clean_str(row.get("MobileNo"))[:20],
                    email=clean_str(row.get("Email")),
                    website=clean_str(row.get("www")),
                    default_currency=clean_str(row.get("Currency")),
                    pan_number=clean_str(row.get("PanNo"))[:20],
                    gst_number=clean_str(row.get("TaxID"))[:20],
                    credit_period_days=clean_int(row.get("CrPeriod")),
                    tds_percentage=clean_decimal(row.get("TDS_PER")),
                )

                # ---------- BILLING ADDRESS ----------
                if clean_str(row.get("ADDRESS")):
                    CustomerAddress.objects.create(
                        customer=customer,
                        address_type="BILLING",
                        entity_name=company_name,
                        address_line=clean_str(row.get("ADDRESS")),
                        country=clean_str(row.get("COUNTRY")),
                        state=clean_str(row.get("STATE")),
                        city=clean_str(row.get("CITY")),
                        is_default=True,
                    )

                # ---------- SHIPPING ADDRESS ----------
                if clean_str(row.get("ShipToAddress")):
                    CustomerAddress.objects.create(
                        customer=customer,
                        address_type="SHIPPING",
                        entity_name=(
                            clean_str(row.get("ShipToName"))
                            or company_name
                        ),
                        address_line=clean_str(row.get("ShipToAddress")),
                        country=clean_str(row.get("ShipToCountry")),
                        state=clean_str(row.get("ShipToState")),
                        city=clean_str(row.get("ShipToCity")),
                    )

                # ---------- POC ----------
                if clean_str(row.get("ContactPerson")):
                    CustomerPOC.objects.create(
                        customer=customer,
                        name=clean_str(row.get("ContactPerson")),
                        email=clean_str(row.get("Email")),
                        phone=(
                            clean_str(row.get("MobileNo"))
                            or clean_str(row.get("TeleNo"))
                        ),
                        is_primary=True,
                    )

                created += 1

            except Exception as e:
                skipped += 1
                self.stdout.write(
                    self.style.WARNING(
                        f"Skipped row {index}: {e}"
                    )
                )

            if created % 500 == 0 and created != 0:
                self.stdout.write(
                    f"{created} customers imported..."
                )

        self.stdout.write(
            self.style.SUCCESS(
                f"\nImport complete for {tenant.company_name}!\n"
                f"Created: {created}, Skipped: {skipped}"
            )
        )