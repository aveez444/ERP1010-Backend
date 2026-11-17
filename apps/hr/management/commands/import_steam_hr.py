"""
Steam Equipments employee import (old ERP -> HR)
------------------------------------------------
Source file : HR_data.xlsx (one sheet, header on row 1, 101 columns: EmployeeID, EmployeeCode, FirstName, ...)

Usage:
    python manage.py import_steam_hr --tenant apocorp --dry-run
    python manage.py import_steam_hr --tenant apocorp
    python manage.py import_steam_hr "data_imports/STEAM EQUPIMENTS/HR_data.xlsx" --tenant apocorp

Options:
    --dry-run       runs everything inside a transaction and rolls it back (report only, nothing saved)
    --only-active   imports only people marked Active in the old ERP (default: everyone, leavers as "Left")
    --link-logins   links an active employee to an existing ERP login with the same company e-mail

Salaries are a separate step, after HR setup:  python manage.py import_steam_hr_salary --tenant apocorp

What is imported (whatever fits the HR employee master; the rest can be completed in the ERP):
    names, gender, birth date, marital status, blood group, phones, e-mails, address / city / state / PIN,
    department, designation (job title), grade, work location (branch), reporting manager, joining date,
    probation end, notice period, status (Active / Left with exit date and reason), PAN, Aadhaar, PF / UAN,
    PF / ESI applicable, pay mode, bank name + account, education, father's name, attendance requirement.
Not imported: photos (corrupted in the export), shifts / week-offs (old ids only), loans, OT, salary (own command).

Notes:
    * The old export broke 38 records over several lines (the photo column). They are stitched back together.
    * Safe to run again: employees whose code is already in HR are skipped, nothing is overwritten.
    * Two CSVs are written next to the Excel file: an import report (no ID numbers in it) and a salary review
      sheet. Both contain personal data - they are git-ignored, do not commit or share them.
    * Only HR tables are written (apps.hr). No other module is touched.
"""
import csv
import re
from collections import Counter
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path

from django.contrib.auth.models import User
from django.core.exceptions import ValidationError
from django.core.management.base import BaseCommand, CommandError
from django.core.validators import validate_email
from django.db import transaction

from apps.tenants.models import Tenant

DEFAULT_GLOB = 'data_imports/STEAM EQUPIMENTS/HR_data.*'
OLD_ERP_TAG = 'old_erp:{}'

# Old ERP department ids -> names (inferred from the job titles in each department; edit if HR knows better).
# Names match the HR setup defaults where possible so "HR setup" does not create duplicates.
DEPARTMENTS = {
    1: 'Management', 3: 'Finance & Accounts', 5: 'Stores & Logistics', 6: 'Stores & Logistics', 14: 'HR & Admin',
    15: 'Projects', 17: 'Purchase', 18: 'Engineering', 19: 'Sales & Marketing', 21: 'Quality',
    22: 'Engineering', 33: 'Service & Commissioning', 34: 'Production', 35: 'IT', 36: 'Housekeeping',
    37: 'HR & Admin', 38: 'HR & Admin',
}
DEPARTMENT_CODES = {
    'Management': 'MGT', 'Sales & Marketing': 'SAL', 'Service & Commissioning': 'SRV', 'Engineering': 'ENG',
    'Production': 'PRD', 'Purchase': 'PUR', 'Stores & Logistics': 'STR', 'Quality': 'QC', 'Finance & Accounts': 'FIN',
    'HR & Admin': 'HR', 'IT': 'IT', 'Projects': 'PRJ', 'Housekeeping': 'HK',
}
FIELD_DEPARTMENTS = {33}   # service engineers work on customer sites

# Old ERP branch ids -> work locations
LOCATIONS = {
    1: ('Pune HQ (Kondhwa)', 'PUN', 'Plot No. 44, Tiny Industrial Area, Kondhwa, Pune 411048', 'Pune', 'MH'),
    2: ('Bengaluru', 'BLR', '', 'Bengaluru', 'KA'),
    3: ('Hyderabad', 'HYD', '', 'Hyderabad', 'TG'),
    6: ('Mundra', 'MUN', '', 'Mundra', 'GJ'),
    9: ('Delhi', 'DEL', '', 'Delhi', 'DL'),
}

STATE_ALIASES = {
    'maharashtra': 'MH', 'maharastra': 'MH', 'mahrashtra': 'MH', 'mahashtra': 'MH', 'maharashta': 'MH',
    'maharshtra': 'MH', 'mharashtra': 'MH', 'maharahtra': 'MH', 'karnataka': 'KA', 'karanataka': 'KA',
    'mangalore': 'KA', 'gujarat': 'GJ', 'gujrat': 'GJ', 'bihar': 'BR', 'jharkhand': 'JH', 'madhyapradesh': 'MP',
    'mp': 'MP', 'uttarpradesh': 'UP', 'up': 'UP', 'delhi': 'DL', 'newdelhi': 'DL', 'tamilnadu': 'TN',
    'chennai': 'TN', 'westbengal': 'WB', 'andhrapradesh': 'AP', 'andrapradesh': 'AP', 'aundhrapreadesh': 'AP',
    'kerala': 'KL', 'kerla': 'KL', 'odisha': 'OD', 'odhisa': 'OD', 'orissa': 'OD', 'chhattisgarh': 'CT',
    'chattigarh': 'CT', 'haryana': 'HR', 'haryyana': 'HR', 'hyderabad': 'TG', 'telangana': 'TG',
    'rajasthan': 'RJ', 'assam': 'AS', 'punjab': 'PB', 'goa': 'GA',
}
BANK_WORDS = ('bank', 'sbi', 'hdfc', 'icici', 'axis', 'kotak', 'boi', 'idbi', 'yes', 'cosmos', 'saraswat', 'union',
              'canara', 'baroda', 'maharashtra', 'indusind', 'federal', 'karur', 'janata', 'sahakari', 'co-op')
PLACEHOLDER_DATES = {date(2012, 5, 30), date(2010, 12, 27)}   # mass defaults in the old ERP, not real dates

SALARY_COLUMNS = ['Basic', 'PeforAallownce', 'HRA', 'Conveyance', 'EduAllownce', 'OthereAllowance',
                  'MobileAllowance', 'InternetAllowance', 'TotalSalary']


# ── value cleaning ──────────────────────────────────────────────────────────

def blank(v):
    if v is None:
        return True
    s = str(v).strip()
    return s == '' or s.upper() == 'NULL' or set(s) <= set('-._ ') or s == '0'


def text(v, limit=None):
    if blank(v):
        return ''
    s = re.sub(r'\s+', ' ', str(v)).strip().strip(',').strip()
    return s[:limit] if limit else s


def name_case(v, limit=80):
    s = text(v, limit).strip(' .')
    if re.search(r'\d', s):
        return ''
    return s.title() if (s.isupper() or s.islower()) else s


def as_date(v):
    if isinstance(v, datetime):
        d = v.date()
    elif isinstance(v, date):
        d = v
    else:
        return None
    return None if d in PLACEHOLDER_DATES else d


def as_int(v, default=0):
    try:
        return int(Decimal(str(v).strip()))
    except Exception:
        return default


def as_money(v):
    try:
        return Decimal(str(v).strip()).quantize(Decimal('0.01'))
    except Exception:
        return Decimal('0')


def phone(v):
    if blank(v) or isinstance(v, datetime):
        return ''
    digits = re.sub(r'\D', '', str(v))
    if len(digits) == 12 and digits.startswith('91'):
        digits = digits[2:]
    if len(digits) < 8 or len(set(digits)) == 1:
        return ''
    return digits[:20]


def email(v):
    s = text(v).lower().replace(' ', '')
    if not s:
        return ''
    try:
        validate_email(s)
        return s[:254]
    except ValidationError:
        return ''


def pan(v):
    s = text(v).upper().replace(' ', '')
    return s if re.fullmatch(r'[A-Z]{5}\d{4}[A-Z]', s) else ''


def aadhaar(v):
    digits = re.sub(r'\D', '', str(v or ''))
    return digits if len(digits) == 12 else ''


def blood_group(v):
    s = text(v).upper().replace(' ', '').replace('RH', '').replace('VE', '')
    s = s.replace('POSITIVE', '+').replace('NEGATIVE', '-')
    return s if re.fullmatch(r'(A|B|AB|O)[+-]', s) else ''


def state_code(v):
    key = re.sub(r'[^a-z]', '', text(v).lower())
    return STATE_ALIASES.get(key, '')


def pincode(v):
    digits = re.sub(r'\D', '', str(v or ''))
    return digits if len(digits) == 6 else ''


# ── reading the export ──────────────────────────────────────────────────────

def read_rows(path):
    suffix = path.suffix.lower()
    if suffix in ('.xlsx', '.xlsm'):
        import openpyxl
        wb = openpyxl.load_workbook(path, read_only=True, data_only=True)
        rows = [list(r) for r in wb.worksheets[0].iter_rows(values_only=True)]
        wb.close()
        return rows
    if suffix == '.xls':
        import pandas as pd
        df = pd.read_excel(path, header=None)          # needs xlrd for .xls
        return [[None if pd.isna(v) else (v.to_pydatetime() if hasattr(v, 'to_pydatetime') else v) for v in row]
                for row in df.itertuples(index=False)]
    raise CommandError(f'Unsupported file type {suffix}. Use .xlsx, .xlsm or .xls.')


def stitch(rows):
    """
    Rebuilds records the old export split across lines. A broken record is: a first piece (EmployeeID is a number,
    stops at the Photo column), lines of photo data, then a piece whose 2nd cell onwards are the columns from
    StartDate. Returns (header, [(first excel row number, values)], problems).
    """
    header = [str(h).strip() if h is not None else '' for h in rows[0]]
    ix = {h: i for i, h in enumerate(header)}
    for col in ('EmployeeID', 'EmployeeCode', 'FirstName', 'StartDate', 'Active'):
        if col not in ix:
            raise CommandError(f'Column "{col}" not found. Columns found: {header[:15]} ...')
    sd, act = ix['StartDate'], ix['Active']
    width = len(header)
    records, problems, pending = [], [], None
    for n, r in enumerate(rows[1:], start=2):
        r = (r + [None] * width)[:width]
        is_id = isinstance(r[0], (int, float)) and not isinstance(r[0], bool)
        if is_id and r[act] in (0, 1):
            if pending:
                problems.append(f'row {pending[0]}: incomplete record (no second half), skipped')
                pending = None
            records.append((n, r))
        elif is_id:
            if pending:
                problems.append(f'row {pending[0]}: incomplete record (no second half), skipped')
            pending = (n, r)
        elif any(not blank(v) for v in r[1:]):
            if not pending:
                problems.append(f'row {n}: second half of a record without a first half, skipped')
                continue
            merged = pending[1][:sd] + list(r[1:width - sd + 1])
            merged += [None] * (width - len(merged))
            records.append((pending[0], merged))
            pending = None
    if pending:
        problems.append(f'row {pending[0]}: incomplete record (no second half), skipped')
    return header, records, problems


# ── command ─────────────────────────────────────────────────────────────────

class Command(BaseCommand):
    help = 'Import Steam Equipments employees from the old ERP Excel export into HR.'

    def add_arguments(self, parser):
        parser.add_argument('file_path', nargs='?', help=f'Excel file (default: {DEFAULT_GLOB})')
        parser.add_argument('--tenant', required=True, help='Company subdomain, e.g. apocorp')
        parser.add_argument('--dry-run', action='store_true', help='Report only; nothing is saved')
        parser.add_argument('--only-active', action='store_true', help='Skip people who have left')
        parser.add_argument('--link-logins', action='store_true', help='Link to ERP logins with the same e-mail')

    def handle(self, *args, **opts):
        path = self._find_file(opts['file_path'])
        try:
            tenant = Tenant.objects.get(subdomain=opts['tenant'], is_active=True)
        except Tenant.DoesNotExist:
            raise CommandError(f"Company '{opts['tenant']}' not found or inactive.")

        header, records, problems = stitch(read_rows(path))
        self.ix = {h: i for i, h in enumerate(header)}
        dry = opts['dry_run']
        self.stdout.write(f"{'[DRY RUN] ' if dry else ''}{path.name}: {len(records)} employee records "
                          f"for {tenant.company_name} ({tenant.subdomain})")
        for p in problems:
            self.stdout.write(self.style.WARNING('  ' + p))

        report, salary_rows = [], []
        counts = Counter()

        class Rollback(Exception):
            pass

        try:
            with transaction.atomic():
                self._import(tenant, records, opts, report, salary_rows, counts)
                if dry:
                    raise Rollback()
        except Rollback:
            pass

        stamp = datetime.now().strftime('%Y%m%d_%H%M%S') + ('_dryrun' if dry else '')
        report_path = path.parent / f'hr_import_report_{stamp}.csv'
        self._write_csv(report_path, ['excel_row', 'old_employee_id', 'old_code', 'name', 'status', 'result',
                                      'new_employee_code', 'notes'], report)
        salary_path = path.parent / f'hr_salary_review_{stamp}_old_erp.csv'
        self._write_csv(salary_path, ['employee_code', 'name', 'department', 'designation'] + SALARY_COLUMNS +
                        ['pf_applicable', 'esi_applicable', 'open_loan'], salary_rows)

        self.stdout.write('')
        for k in ('created', 'skipped_existing', 'skipped_left', 'error', 'manager_linked', 'manager_left_blank',
                  'login_linked'):
            if counts[k]:
                self.stdout.write(f'  {k.replace("_", " "):22} {counts[k]}')
        self.stdout.write(f'  report                 {report_path}')
        self.stdout.write(f'  salary review          {salary_path}')
        style = self.style.WARNING if dry else self.style.SUCCESS
        self.stdout.write(style('Dry run finished - nothing was saved.' if dry else 'Import finished.'))

    # ── helpers ─────────────────────────────────────────────────────────────

    def _find_file(self, given):
        if given:
            p = Path(given)
            if not p.exists():
                raise CommandError(f'File not found: {p}')
            return p
        matches = sorted(Path('.').glob(DEFAULT_GLOB))
        matches = [m for m in matches if m.suffix.lower() in ('.xlsx', '.xlsm', '.xls')]
        if not matches:
            raise CommandError(f'No file matching {DEFAULT_GLOB}. Pass the file path.')
        return matches[0]

    def _write_csv(self, path, header, rows):
        with open(path, 'w', newline='', encoding='utf-8-sig') as f:
            w = csv.writer(f)
            w.writerow(header)
            w.writerows(rows)

    def v(self, row, col):
        i = self.ix.get(col)
        return row[i] if i is not None and i < len(row) else None

    def _import(self, tenant, records, opts, report, salary_rows, counts):
        from apps.hr.common import settings_for
        from apps.hr.models import Department, Designation, Employee, Grade, WorkLocation
        from apps.hr.people import create_employee, link_login

        settings_for(tenant)   # makes sure the company has an HR settings row
        existing = set(Employee.objects.filter(tenant=tenant).values_list('employee_code', flat=True))
        existing_tags = set()
        for tags in Employee.objects.filter(tenant=tenant).values_list('tags', flat=True):
            existing_tags.update(t for t in (tags or []) if str(t).startswith('old_erp:'))

        depts, desigs, grades, locs = {}, {}, {}, {}

        def department(old_id):
            name = DEPARTMENTS.get(as_int(old_id))
            if not name:
                return None
            if name not in depts:
                depts[name] = (Department.objects.filter(tenant=tenant, name__iexact=name).first()
                               or Department.objects.create(tenant=tenant, name=name, code=DEPARTMENT_CODES.get(name, '')))
            return depts[name]

        def designation(title, dept):
            title = text(title, 120)
            if not title:
                return None
            if title.isupper() or title.islower():
                title = title.title()
            key = title.lower()
            if key not in desigs:
                desigs[key] = (Designation.objects.filter(tenant=tenant, name__iexact=title).first()
                               or Designation.objects.create(tenant=tenant, name=title, department=dept))
            return desigs[key]

        def grade(old):
            code = text(old, 20).upper()
            if not code or re.search(r'\d', code):
                return None
            if code not in grades:
                grades[code] = (Grade.objects.filter(tenant=tenant, code__iexact=code).first()
                                or Grade.objects.create(tenant=tenant, code=code, name=code.title()))
            return grades[code]

        def location(branch_id):
            spec = LOCATIONS.get(as_int(branch_id))
            if not spec:
                return None
            name, code, address, city, state = spec
            if name not in locs:
                locs[name] = (WorkLocation.objects.filter(tenant=tenant, name__iexact=name).first()
                              or WorkLocation.objects.create(tenant=tenant, name=name, code=code, address=address,
                                                             city=city, state=state))
            return locs[name]

        today = date.today()
        by_old_id, manager_of, active_ids = {}, {}, set()

        for excel_row, r in records:
            old_id = as_int(self.v(r, 'EmployeeID'))
            raw_code = text(self.v(r, 'EmployeeCode'), 30)
            code = raw_code if raw_code and raw_code.lower() != 'xxxx' else f'OLD-{old_id}'
            first = name_case(self.v(r, 'FirstName')) or f'Employee {code}'
            middle = name_case(self.v(r, 'FathersName'))
            last = name_case(self.v(r, 'SurName'))
            if middle and middle.lower() in first.lower().split():   # "Sajid Abbas" + father "Abbas"
                middle = ''
            display = ' '.join(p for p in (first, middle, last) if p)
            is_active = as_int(self.v(r, 'Active')) == 1
            notes = []

            def add(result, new_code='', status=''):
                report.append([excel_row, old_id, raw_code, display, status, result, new_code, '; '.join(notes)])

            if code in existing or OLD_ERP_TAG.format(old_id) in existing_tags:
                counts['skipped_existing'] += 1
                add('skipped: already in HR')
                continue
            if opts['only_active'] and not is_active:
                counts['skipped_left'] += 1
                add('skipped: has left (--only-active)')
                continue

            # dates and status
            doj = as_date(self.v(r, 'StartDate'))
            if not doj:
                doj = as_date(self.v(r, 'CreatedDate')) or date(2012, 5, 30)
                notes.append('joining date missing/placeholder in old ERP - please check')
            dob = as_date(self.v(r, 'BirthDate'))
            if dob and not (1940 <= dob.year <= today.year - 15):
                dob = None
            term = as_date(self.v(r, 'TerminationDate'))
            status, exit_date, exit_reason = 'ACTIVE', None, ''
            if is_active:
                if term and term > today:
                    status, exit_date = 'ON_NOTICE', term
                    notes.append(f'on notice until {term}')
            else:
                status = 'SEPARATED'
                exit_reason = text(self.v(r, 'TerminationReason'), 200).capitalize() or 'Left (old ERP)'
                if term and term >= doj:
                    exit_date = term
                else:
                    modified = as_date(self.v(r, 'ModifiedDate'))
                    exit_date = modified if modified and modified >= doj else doj
                    notes.append('exit date not in old ERP - used last-modified date')
                if exit_date > today:
                    exit_date = today

            prob_end = as_date(self.v(r, 'ProbEndDate')) if as_int(self.v(r, 'ProbationApplicable')) else None
            if prob_end and prob_end < doj:
                prob_end = None
            title = text(self.v(r, 'JobTitle'))
            if as_int(self.v(r, 'isConsultant')):
                emp_type = 'CONSULTANT'
            elif 'trainee' in title.lower():
                emp_type = 'TRAINEE'
            elif is_active and prob_end and prob_end > today:
                emp_type = 'PROBATION'
            else:
                emp_type = 'PERMANENT'

            dept = department(self.v(r, 'DeptID'))
            gender = {'male': 'M', 'female': 'F'}.get(text(self.v(r, 'Gender')).lower(), '')
            marital = text(self.v(r, 'MaritalStatus')).lower()
            marital = 'MARRIED' if marital.startswith('ma') else 'SINGLE' if marital.startswith('si') else ''

            pf_no = re.sub(r'\s', '', text(self.v(r, 'PFNo')))
            uan = pf_no if re.fullmatch(r'10\d{10}', pf_no) else ''
            pf_number = '' if uan or len(pf_no) < 5 else pf_no[:30]
            esi = re.sub(r'\D', '', text(self.v(r, 'ESINo')))
            bank = text(self.v(r, 'BankName'), 80)
            if bank and not any(w in bank.lower() for w in BANK_WORDS):
                bank = ''
            account = re.sub(r'\D', '', str(self.v(r, 'AccountNo') or ''))
            account = account if 6 <= len(account) <= 30 and len(set(account)) > 1 else ''

            education = []
            qual = text(self.v(r, 'Qualification'), 120)
            if qual:
                education.append({k: val for k, val in {
                    'qualification': qual, 'institute': text(self.v(r, 'University'), 120),
                    'year': as_int(self.v(r, 'YearOfPassing')) or '',
                    'score': text(self.v(r, 'Percentage')) or text(self.v(r, 'Class')),
                }.items() if val not in ('', None)})
            family = [{'name': middle, 'relation': 'Father'}] if middle else []

            data = dict(
                employee_code=code, first_name=first, middle_name=middle, last_name=last,
                gender=gender, date_of_birth=dob, marital_status=marital, blood_group=blood_group(self.v(r, 'BloodGroup')),
                nationality=text(self.v(r, 'Nationality'), 40) or 'Indian',
                work_email=email(self.v(r, 'CompanyEmail')), personal_email=email(self.v(r, 'PersonalEmail')),
                phone=phone(self.v(r, 'MobilePhone')), alt_phone=phone(self.v(r, 'HomePhone')),
                current_address=text(self.v(r, 'Address')), city=name_case(self.v(r, 'City')),
                state=state_code(self.v(r, 'State')), pincode=pincode(self.v(r, 'PinCode')),
                department=dept, designation=designation(title, dept), grade=grade(self.v(r, 'Grade')),
                location=location(self.v(r, 'BranchID')),
                employment_type=emp_type, status=status,
                work_mode='FIELD' if as_int(self.v(r, 'DeptID')) in FIELD_DEPARTMENTS else 'OFFICE',
                punch_rule='AUTO' if as_int(self.v(r, 'AttendanceRequired')) else 'DISABLED',
                date_of_joining=doj, probation_end_date=prob_end, date_of_exit=exit_date, exit_reason=exit_reason,
                notice_period_days=as_int(self.v(r, 'NoticePeriod')) or 30,
                pan=pan(self.v(r, 'PANNo')), aadhaar=aadhaar(self.v(r, 'Aadhaar')), uan=uan, pf_number=pf_number,
                esi_number=esi if 10 <= len(esi) <= 17 else '',
                pf_applicable=as_int(self.v(r, 'PFApplicable')) == 1,
                esi_applicable=as_int(self.v(r, 'ESIApplicable')) == 1,
                payment_mode={'cash': 'CASH', 'cheque': 'CHEQUE'}.get(text(self.v(r, 'PayMode')).lower(), 'BANK'),
                bank_name=bank, bank_account=account,
                education=education, family=family, tags=['Imported from old ERP', OLD_ERP_TAG.format(old_id)],
            )
            if not data['department']:
                notes.append('no department')
            if not data['phone'] and not data['work_email']:
                notes.append('no phone or e-mail')

            try:
                with transaction.atomic():
                    emp = create_employee(tenant, data, None, checklist=False)
            except Exception as exc:   # one bad row must not stop the rest (PeopleError, bad data, ...)
                counts['error'] += 1
                notes.append(f'error: {exc}')
                add('error', status=status)
                continue

            existing.add(code)
            by_old_id[old_id] = emp
            manager_of[old_id] = as_int(self.v(r, 'Manager'))
            if is_active:
                active_ids.add(old_id)
            counts['created'] += 1

            if opts['link_logins'] and is_active and emp.work_email:
                user = (User.objects.filter(email__iexact=emp.work_email, hr_employee__isnull=True,
                                            tenantuser__tenant=tenant).first())
                if user:
                    link_login(emp, user)
                    counts['login_linked'] += 1
                    notes.append(f'linked to ERP login {user.username}')

            if is_active:
                salary_rows.append([code, emp.full_name, dept.name if dept else '', title] +
                                   [as_money(self.v(r, c)) for c in SALARY_COLUMNS] +
                                   ['yes' if data['pf_applicable'] else 'no', 'yes' if data['esi_applicable'] else 'no',
                                    as_money(self.v(r, 'OpenLoan'))])
            add('created', emp.employee_code, status)

        # reporting managers (second pass, once everyone exists)
        rows_by_id = {row[1]: row for row in report}
        for old_id, emp in by_old_id.items():
            mgr_old = manager_of.get(old_id)
            mgr = by_old_id.get(mgr_old) if mgr_old and mgr_old != old_id else None
            if mgr is None:
                continue
            if old_id in active_ids and mgr_old not in active_ids:
                counts['manager_left_blank'] += 1
                rows_by_id[old_id][7] = '; '.join(filter(None, [rows_by_id[old_id][7],
                                                               f'old manager {mgr.full_name} has left - set a new one']))
                continue
            # never create a reporting loop
            cur, seen = mgr, set()
            while cur is not None and cur.pk not in seen:
                if cur.pk == emp.pk:
                    break
                seen.add(cur.pk)
                cur = cur.reporting_manager
            else:
                Employee.objects.filter(pk=emp.pk).update(reporting_manager=mgr)
                emp.reporting_manager = mgr
                counts['manager_linked'] += 1
