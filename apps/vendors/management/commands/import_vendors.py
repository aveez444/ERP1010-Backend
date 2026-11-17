"""
Management command to import vendors from Excel (.xls / .xlsx) into the Vendor master
for a specific tenant.

Usage:
    python manage.py import_vendors data_imports/STEAMLOK/Vendor_Master.xls --tenant steamlok01
    python manage.py import_vendors data_imports/STEAMLOK/Vendor_Master.xls --tenant steamlok01 --dry-run
"""

import re
from pathlib import Path

import pandas as pd
from django.core.management.base import BaseCommand
from django.db import transaction
from django.utils import timezone

from apps.accounts.models import TenantUser
from apps.tenants.models import Tenant
from apps.vendors.models import (
    AddressType,
    Vendor,
    VendorAddress,
    VendorCategory,
    VendorContact,
    VendorStatus,
    VendorType,
)

COUNTRY_MAP = {
    "IN": "India",
    "CN": "China",
    "US": "United States",
    "GB": "United Kingdom",
    "AE": "United Arab Emirates",
    "DE": "Germany",
    "SG": "Singapore",
}


def clean_str(val):
    if pd.isna(val) or val is None:
        return ""
    s = str(val).strip()
    return "" if s.lower() in ("nan", "none", "null") else s


def extract_credit_days(val):
    if not val:
        return 0
    m = re.search(r"(\d+)\s*days?", str(val), re.IGNORECASE)
    if m:
        return int(m.group(1))
    return 0


class Command(BaseCommand):
    help = "Import vendors from Excel for a specific tenant"

    def add_arguments(self, parser):
        parser.add_argument("file_path", type=str, help="Path to Excel file (.xls / .xlsx)")
        parser.add_argument("--tenant", type=str, required=True, help="Tenant subdomain")
        parser.add_argument("--sheet", type=str, default="Supplier / Vendor Master", help="Sheet name or index")
        parser.add_argument("--header", type=int, default=1, help="0-indexed header row (default: 1)")
        parser.add_argument("--dry-run", action="store_true", help="Run in transaction and roll back without writing")

    def handle(self, *args, **options):
        file_path = options["file_path"]
        tenant_subdomain = options["tenant"]
        sheet = options["sheet"]
        header_row = options["header"]
        dry_run = options["dry_run"]

        # Validate tenant
        try:
            tenant = Tenant.objects.get(subdomain=tenant_subdomain, is_active=True)
        except Tenant.DoesNotExist:
            self.stderr.write(self.style.ERROR(f"Tenant with subdomain '{tenant_subdomain}' not found or inactive."))
            return

        tenant_user = (
            TenantUser.objects
            .filter(tenant=tenant, is_active=True)
            .select_related("user")
            .first()
        )
        user = tenant_user.user if tenant_user else None

        self.stdout.write(f"Target Tenant: {tenant.company_name} ({tenant.subdomain})")
        self.stdout.write(f"Reading file: {file_path}")

        # Read file
        try:
            # Try by sheet name, fallback to 0 if name not found
            try:
                df = pd.read_excel(file_path, sheet_name=sheet, header=header_row)
            except Exception:
                df = pd.read_excel(file_path, sheet_name=0, header=header_row)

            df.columns = df.columns.str.strip()
        except Exception as e:
            self.stderr.write(self.style.ERROR(f"Failed to read Excel file: {e}"))
            return

        self.stdout.write(f"Columns detected: {df.columns.tolist()}")

        if "Vendor Name" not in df.columns:
            self.stderr.write(self.style.ERROR("Column 'Vendor Name' not found in file."))
            return

        # Filter out empty rows
        df = df[df["Vendor Name"].notna()].copy()
        total_rows = len(df)
        self.stdout.write(f"Total valid vendor rows to process: {total_rows}")

        created_count = 0
        updated_count = 0
        skipped_count = 0
        errors = []

        # Find existing vendor sequence count for tenant
        existing_vendor_count = (
            Vendor.objects
            .filter(tenant=tenant, vendor_code__startswith="VND")
            .count()
        )
        next_code_seq = existing_vendor_count + 1

        # Cache existing legacy codes to handle idempotency
        existing_by_legacy = {
            v.legacy_vendor_code: v
            for v in Vendor.objects.filter(tenant=tenant, legacy_vendor_code__isnull=False)
        }

        def run_import():
            nonlocal next_code_seq, created_count, updated_count, skipped_count

            for index, row in df.iterrows():
                try:
                    name = clean_str(row.get("Vendor Name"))
                    if not name:
                        skipped_count += 1
                        continue

                    # Legacy code format: pad with 0s if numeric (e.g. 708 -> '000708')
                    raw_code = row.get("Code")
                    if pd.notna(raw_code):
                        try:
                            legacy_code = f"{int(float(raw_code)):06d}"
                        except (ValueError, TypeError):
                            legacy_code = clean_str(raw_code)
                    else:
                        legacy_code = None

                    contact_person = clean_str(row.get("Contact Person"))
                    address_str = clean_str(row.get("Address"))
                    city_str = clean_str(row.get("City"))
                    state_str = clean_str(row.get("State"))
                    country_raw = clean_str(row.get("Country"))
                    country_str = COUNTRY_MAP.get(country_raw.upper(), country_raw) if country_raw else "India"

                    raw_pin = row.get("PIN")
                    if pd.notna(raw_pin):
                        try:
                            pin_str = str(int(float(raw_pin)))
                        except (ValueError, TypeError):
                            pin_str = clean_str(raw_pin)
                    else:
                        pin_str = ""

                    raw_phone = clean_str(row.get("Phone"))
                    raw_email = clean_str(row.get("Email"))
                    payment_terms = clean_str(row.get("Payment Term"))
                    credit_days = extract_credit_days(payment_terms)

                    # Check if email is in phone field (handling data entry anomalies)
                    phone_str = raw_phone
                    email_str = raw_email
                    if "@" in phone_str and not email_str:
                        email_str = phone_str
                        phone_str = ""

                    # Check if vendor already exists by legacy_vendor_code
                    vendor = existing_by_legacy.get(legacy_code) if legacy_code else None

                    if not vendor:
                        # Auto generate VND00001 format
                        vendor_code = f"VND{next_code_seq:05d}"
                        next_code_seq += 1

                        vendor = Vendor(
                            tenant=tenant,
                            vendor_code=vendor_code,
                            legacy_vendor_code=legacy_code,
                            name=name[:255],
                            vendor_type=VendorType.SUPPLIER,
                            category=VendorCategory.OTHER,
                            payment_terms=payment_terms,
                            credit_days=credit_days,
                            currency="INR",
                            status=VendorStatus.ACTIVE,
                            is_approved=True,
                            approved_by=user,
                            approved_at=timezone.now(),
                            created_by=user,
                        )
                        vendor.save()
                        created_count += 1
                        if legacy_code:
                            existing_by_legacy[legacy_code] = vendor
                    else:
                        # Update basic terms if needed
                        vendor.name = name[:255]
                        if payment_terms and not vendor.payment_terms:
                            vendor.payment_terms = payment_terms
                            vendor.credit_days = credit_days
                        vendor.save()
                        updated_count += 1

                    # Create or update primary address
                    # If address_str or city_str or state_str exists
                    line1 = address_str[:255] if address_str else (name[:255])
                    city = city_str[:100] if city_str else (state_str[:100] if state_str else "Pune")
                    state = state_str[:100] if state_str else "Maharashtra"
                    pincode = pin_str[:10] if pin_str else "411001"
                    country = country_str[:100] if country_str else "India"

                    VendorAddress.objects.update_or_create(
                        vendor=vendor,
                        address_type=AddressType.BILLING,
                        defaults={
                            "line1": line1,
                            "city": city,
                            "state": state,
                            "pincode": pincode,
                            "country": country,
                        },
                    )

                    # Create contact if contact_person, phone or email is available
                    if contact_person or phone_str or email_str:
                        contact_name = contact_person[:150] if contact_person else (name[:150])
                        # Take first email if multiple separated by ; or ,
                        email_first = email_str.split(";")[0].split(",")[0].strip()[:254]
                        phone_first = phone_str.split("/")[0].split(",")[0].strip()[:20]

                        VendorContact.objects.update_or_create(
                            vendor=vendor,
                            is_primary=True,
                            defaults={
                                "name": contact_name,
                                "phone": phone_first,
                                "email": email_first,
                                "designation": "Primary Contact",
                            },
                        )

                except Exception as ex:
                    skipped_count += 1
                    errors.append(f"Row {index} ({row.get('Vendor Name')}): {ex}")

                if (created_count + updated_count) % 200 == 0 and (created_count + updated_count) > 0:
                    self.stdout.write(f"Processed {created_count + updated_count} vendors...")

        if dry_run:
            self.stdout.write(self.style.WARNING("Running in DRY-RUN mode. Changes will be rolled back."))
            with transaction.atomic():
                run_import()
                transaction.set_rollback(True)
            self.stdout.write(self.style.SUCCESS(
                f"[DRY RUN COMPLETE] Created: {created_count}, Updated: {updated_count}, Skipped: {skipped_count}"
            ))
        else:
            with transaction.atomic():
                run_import()
            self.stdout.write(self.style.SUCCESS(
                f"[IMPORT COMPLETE] Successfully imported vendors for {tenant.company_name} ({tenant.subdomain})!"
            ))
            self.stdout.write(f"Created: {created_count}, Updated: {updated_count}, Skipped: {skipped_count}")

        if errors:
            self.stdout.write(self.style.WARNING(f"Total errors/warnings: {len(errors)}"))
            for err in errors[:10]:
                self.stdout.write(self.style.WARNING(f"  * {err}"))
            if len(errors) > 10:
                self.stdout.write(f"  ...and {len(errors) - 10} more.")
