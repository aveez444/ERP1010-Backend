"""
Steamlok customer import
------------------------
Source file : Customer_Master.xls  (title row, header on row 2, 16 columns)
Columns     : sr, Customer, Code, Print Name, Contact Person, Address, City,
              State, Country, PIN, Phone, Email, GST Category, GST, PAN,
              Payment Term

Usage:
    python manage.py steamlok_import_customer /path/Customer_Master.xls --tenant steamlok
    python manage.py steamlok_import_customer /path/Customer_Master.xls --tenant steamlok --dry-run

Notes:
    * .xls needs the xlrd package:  pip install xlrd
    * --dry-run runs the full import inside a transaction and rolls it back,
      so you get the report without writing anything.
    * A CSV report (legacy code -> new customer_code, plus every issue found)
      is written after each run.
"""
import csv
import re
from datetime import datetime
from pathlib import Path

import pandas as pd

from django.core.management.base import BaseCommand
from django.db import transaction

from apps.tenants.models import Tenant
from apps.customers.models import Customer, CustomerAddress, CustomerPOC


# ======================================================================
# CLIENT-SPECIFIC CONFIG  (the only part that changes per client file)
# ======================================================================
HEADER_ROW = 1  # 0-based: row 0 is the "Customer Master" title

REQUIRED_COLUMNS = ["Customer", "Code", "State", "Country"]

# Source has ISO codes; the app (e.g. customers stats view) expects full names.
COUNTRY_MAP = {
    "IN": "India", "AE": "United Arab Emirates", "SA": "Saudi Arabia",
    "NP": "Nepal", "OM": "Oman", "ZA": "South Africa", "UG": "Uganda",
    "VN": "Vietnam", "MX": "Mexico", "NG": "Nigeria", "AU": "Australia",
    "DE": "Germany", "ID": "Indonesia", "KW": "Kuwait", "KE": "Kenya",
    "ES": "Spain", "BD": "Bangladesh",
    # common extras in case later exports contain them
    "US": "United States", "GB": "United Kingdom", "SG": "Singapore",
    "QA": "Qatar", "BH": "Bahrain", "LK": "Sri Lanka", "CN": "China",
    "FR": "France", "IT": "Italy", "NL": "Netherlands", "TH": "Thailand",
    "MY": "Malaysia", "EG": "Egypt", "GH": "Ghana", "TZ": "Tanzania",
}

# Source file has no currency column. Domestic customers are assumed INR;
# overseas customers are left blank for the client to fill in.
DOMESTIC_CURRENCY = "INR"

INDIAN_STATES = {
    s.lower() for s in [
        "Andhra Pradesh", "Arunachal Pradesh", "Assam", "Bihar", "Chhattisgarh",
        "Goa", "Gujarat", "Haryana", "Himachal Pradesh", "Jharkhand",
        "Karnataka", "Kerala", "Madhya Pradesh", "Maharashtra", "Manipur",
        "Meghalaya", "Mizoram", "Nagaland", "Odisha", "Punjab", "Rajasthan",
        "Sikkim", "Tamil Nadu", "Telangana", "Tripura", "Uttar Pradesh",
        "Uttarakhand", "West Bengal", "Delhi", "Jammu and Kashmir", "Ladakh",
        "Chandigarh", "Puducherry", "Andaman and Nicobar Islands",
        "Dadra and Nagar Haveli and Daman and Diu", "Lakshadweep",
    ]
}


# ======================================================================
# CLEANERS
# ======================================================================
def fix_mojibake(s):
    """'DÃ¼sseldorf' -> 'Düsseldorf' (UTF-8 text that was read as latin-1)."""
    if "Ã" in s or "Â" in s:
        try:
            return s.encode("latin-1").decode("utf-8")
        except (UnicodeEncodeError, UnicodeDecodeError):
            return s
    return s


def clean_str(value):
    if value is None or pd.isna(value):
        return ""
    s = str(value).replace("\xa0", " ")
    s = fix_mojibake(s)
    return re.sub(r"\s+", " ", s).strip()


def clean_phone(value):
    """
    Pull the first phone number out of free text.
      'Tel: +91 9867665827'                 -> '+919867665827'
      '70002 60809 (MR. PRASHANT RATHORE )' -> '7000260809'
      '+91 99602 53804 | +91 20 6733 7154'  -> '+919960253804'
    """
    s = clean_str(value)
    if not s:
        return ""
    m = re.search(r"\+?\d[\d\s\-]{6,}\d", s)
    if not m:
        return ""
    raw = m.group(0)
    digits = re.sub(r"\D", "", raw)
    return ("+" if raw.startswith("+") else "") + digits[:19]


EMAIL_RE = re.compile(r"[A-Za-z0-9._%+\-']+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}")


def clean_email(value):
    """Return (first_valid_email, extra_emails_found)."""
    s = clean_str(value)
    if not s:
        return "", []
    found = EMAIL_RE.findall(s)
    if not found:
        return "", []
    return found[0].lower(), [e.lower() for e in found[1:]]


def clean_gst(value):
    return re.sub(r"\s+", "", clean_str(value)).upper()


def clean_pan(value):
    return re.sub(r"\s+", "", clean_str(value)).upper()


def clean_country(value):
    code = clean_str(value)
    if not code:
        return ""
    return COUNTRY_MAP.get(code.upper(), code)


def clean_state(value, country):
    state = clean_str(value)
    if not state:
        return ""
    # The old system defaulted state to Maharashtra even for overseas parties.
    if country and country != "India" and state.lower() in INDIAN_STATES:
        return ""
    if state.isupper():
        state = state.title()
    return state


def parse_credit_days(term):
    """
    Payment Term text -> (credit_days, note)
      '30 days credit' -> (30, "")      '08 Days Credit' -> (8, "")
      '45 DAYS'        -> (45, "")      'AGAINST PI'     -> (0, "")
      anything with % / advance splits  -> needs a human look (note returned)
    """
    t = clean_str(term)
    if not t:
        return None, ""
    low = t.lower()

    if re.fullmatch(r"against\s+pi", low):
        return 0, ""

    days = [int(d) for d in re.findall(r"(\d+)\s*days?", low)]

    if "%" in low or len(days) != 1:
        guess = max(days) if days else None
        return guess, f"complex payment term, review: '{t}'"

    return days[0], ""


# ======================================================================
# ROW -> RECORD
# ======================================================================
def build_record(row):
    """Turn one Excel row into clean values. No DB access here."""
    notes = []

    company_name = clean_str(row.get("Customer"))
    print_name = clean_str(row.get("Print Name")) or company_name

    country = clean_country(row.get("Country"))
    state = clean_state(row.get("State"), country)
    city = clean_str(row.get("City"))

    phone = clean_phone(row.get("Phone"))
    if clean_str(row.get("Phone")) and not phone:
        notes.append(f"unreadable phone: '{clean_str(row.get('Phone'))}'")

    email, extra_emails = clean_email(row.get("Email"))
    if clean_str(row.get("Email")) and not email:
        notes.append(f"invalid email: '{clean_str(row.get('Email'))}'")
    if extra_emails:
        notes.append(f"extra emails not imported: {', '.join(extra_emails)}")

    gst = clean_gst(row.get("GST"))
    pan = clean_pan(row.get("PAN"))
    if not pan and len(gst) == 15:
        pan = gst[2:12]  # PAN is embedded in a GSTIN
    if gst and len(gst) != 15:
        notes.append(f"GST not 15 chars: '{gst}'")

    credit_days, term_note = parse_credit_days(row.get("Payment Term"))
    if term_note:
        notes.append(term_note)

    # Address: append PIN only if it isn't already inside the text
    address = clean_str(row.get("Address"))
    pin = re.sub(r"\.0$", "", clean_str(row.get("PIN")))
    if address and pin and pin not in address:
        address = f"{address} - {pin}"

    contact = clean_str(row.get("Contact Person"))
    # Contact person is often just the company name repeated; that isn't a POC.
    if contact and contact.lower() in {company_name.lower(), print_name.lower()}:
        contact = ""

    return {
        "legacy_code": clean_str(row.get("Code")),
        "company_name": company_name,
        "print_name": print_name,
        "country": country,
        "state": state,
        "city": city,
        "phone": phone,
        "email": email,
        "gst": gst,
        "pan": pan,
        "credit_days": credit_days,
        "currency": DOMESTIC_CURRENCY if country == "India" else "",
        "address": address,
        "contact": contact,
        "notes": notes,
    }


# ======================================================================
# COMMAND
# ======================================================================
class Command(BaseCommand):

    help = "Import Steamlok customers from Customer_Master.xls for a tenant"

    def add_arguments(self, parser):
        parser.add_argument("file_path", type=str, help="Path to Customer_Master.xls")
        parser.add_argument("--tenant", type=str, required=True,
                            help="Tenant subdomain to import into")
        parser.add_argument("--dry-run", action="store_true",
                            help="Run everything, then roll back (nothing saved)")
        parser.add_argument("--report-dir", type=str, default=".",
                            help="Folder for the CSV report (default: current dir)")

    # ------------------------------------------------------------------
    def handle(self, *args, **opts):
        file_path = opts["file_path"]
        dry_run = opts["dry_run"]

        # ---------- TENANT ----------
        try:
            tenant = Tenant.objects.get(subdomain=opts["tenant"], is_active=True)
        except Tenant.DoesNotExist:
            self.stdout.write(self.style.ERROR(
                f"Tenant '{opts['tenant']}' not found or inactive"))
            return

        # ---------- READ FILE ----------
        try:
            df = pd.read_excel(file_path, header=HEADER_ROW, dtype=str)
        except ImportError as e:
            self.stdout.write(self.style.ERROR(
                f"Missing Excel reader ({e}). For .xls run: pip install xlrd"))
            return
        except Exception as e:
            self.stdout.write(self.style.ERROR(f"Unable to read file: {e}"))
            return

        df.columns = [str(c).strip() for c in df.columns]

        missing = [c for c in REQUIRED_COLUMNS if c not in df.columns]
        if missing:
            self.stdout.write(self.style.ERROR(
                f"Expected columns not found: {missing}\n"
                f"Columns detected: {df.columns.tolist()}\n"
                f"(Check HEADER_ROW at the top of this file.)"))
            return

        self.stdout.write(
            f"{'[DRY RUN] ' if dry_run else ''}Importing "
            f"{len(df)} rows for {tenant.company_name} ({tenant.subdomain})")

        report = []
        counts = {"created": 0, "duplicate": 0, "no_name": 0, "error": 0}

        with transaction.atomic():
            for pos, (_, row) in enumerate(df.iterrows(), start=1):
                rec = build_record(row)
                entry = {
                    "excel_row": pos + HEADER_ROW + 1,
                    "legacy_code": rec["legacy_code"],
                    "company_name": rec["company_name"],
                    "customer_code": "",
                    "status": "",
                    "notes": "; ".join(rec["notes"]),
                }

                if not rec["company_name"]:
                    entry["status"] = "skipped_no_name"
                    counts["no_name"] += 1
                    report.append(entry)
                    continue

                # Same name can be several branches, so match on more than name.
                if Customer.objects.filter(
                    tenant=tenant,
                    company_name__iexact=rec["company_name"],
                    gst_number=rec["gst"],
                    city__iexact=rec["city"],
                    state__iexact=rec["state"],
                ).exists():
                    entry["status"] = "skipped_duplicate"
                    entry["notes"] = ("same name/GST/city/state already exists; "
                                      + entry["notes"]).strip("; ")
                    counts["duplicate"] += 1
                    report.append(entry)
                    continue

                try:
                    with transaction.atomic():  # one customer = all or nothing
                        customer = self._create_customer(tenant, rec)
                    entry["customer_code"] = customer.customer_code
                    entry["status"] = "created"
                    counts["created"] += 1
                except Exception as e:
                    entry["status"] = "error"
                    entry["notes"] = f"{e}; {entry['notes']}".strip("; ")
                    counts["error"] += 1
                    self.stdout.write(self.style.WARNING(
                        f"Row {entry['excel_row']} ({rec['company_name']}): {e}"))

                report.append(entry)

                if pos % 100 == 0:
                    self.stdout.write(f"  processed {pos} rows...")

            if dry_run:
                transaction.set_rollback(True)

        # ---------- REPORT ----------
        report_path = self._write_report(report, opts["report_dir"], tenant, dry_run)
        flagged = sum(1 for r in report if r["notes"] and r["status"] == "created")

        self.stdout.write(self.style.SUCCESS(
            f"\n{'[DRY RUN - nothing saved] ' if dry_run else ''}"
            f"Import complete for {tenant.company_name}\n"
            f"  Created:              {counts['created']}\n"
            f"  Skipped (duplicate):  {counts['duplicate']}\n"
            f"  Skipped (no name):    {counts['no_name']}\n"
            f"  Errors:               {counts['error']}\n"
            f"  Created with notes:   {flagged} (see report)\n"
            f"  Report: {report_path}"))

    # ------------------------------------------------------------------
    def _create_customer(self, tenant, rec):
        customer = Customer.objects.create(
            tenant=tenant,
            company_name=rec["company_name"],
            country=rec["country"],
            state=rec["state"],
            city=rec["city"],
            telephone_primary=rec["phone"][:20],
            email=rec["email"],
            default_currency=rec["currency"],
            pan_number=rec["pan"][:20],
            gst_number=rec["gst"][:20],
            credit_period_days=rec["credit_days"],
            # tier: source has no category -> model default "C"
        )

        # ---------- BILLING ADDRESS ----------
        if rec["address"]:
            CustomerAddress.objects.create(
                customer=customer,
                address_type="BILLING",
                entity_name=rec["print_name"],
                address_line=rec["address"],
                country=rec["country"],
                state=rec["state"],
                city=rec["city"],
                contact_person=rec["contact"],
                contact_email=rec["email"],
                contact_number=rec["phone"][:20],
                is_default=True,
            )

        # ---------- POC ----------
        if rec["contact"]:
            CustomerPOC.objects.create(
                customer=customer,
                name=rec["contact"],
                email=rec["email"],
                phone=rec["phone"][:20],
                is_primary=True,
            )

        return customer

    # ------------------------------------------------------------------
    def _write_report(self, report, report_dir, tenant, dry_run):
        folder = Path(report_dir)
        folder.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        suffix = "_dryrun" if dry_run else ""
        path = folder / f"{tenant.subdomain}_customer_import_{stamp}{suffix}.csv"

        with open(path, "w", newline="", encoding="utf-8-sig") as f:
            writer = csv.DictWriter(f, fieldnames=[
                "excel_row", "legacy_code", "company_name",
                "customer_code", "status", "notes"])
            writer.writeheader()
            writer.writerows(report)
        return path