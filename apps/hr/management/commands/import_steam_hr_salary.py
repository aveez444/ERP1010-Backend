"""
Steam Equipments salary import (old ERP -> HR payroll)
------------------------------------------------------
Run after import_steam_hr (employees) and HR setup. Gives every current employee imported from the old ERP their
salary with the old ERP's exact monthly components, so the first payroll pays what the old system paid.

Usage:
    python manage.py import_steam_hr_salary --tenant apocorp --dry-run
    python manage.py import_steam_hr_salary --tenant apocorp

How it works:
    * Matches employees by the old ERP id saved during the employee import (tag "old_erp:<EmployeeID>").
    * Only current employees (Active / On notice) - leavers are not paid.
    * Monthly components come straight from the old ERP: Basic, HRA, Conveyance + Performance, Education, Other,
      Mobile and Internet allowances (created as salary components if missing).
    * Employer PF / ESI are added on top with the payroll's own rules (12% PF on wages up to the ceiling,
      50% wage rule, ESI only up to the wage limit), so CTC = (old monthly total + employer PF / ESI) x 12.
    * Employees who already have a salary are skipped - nothing HR has entered is overwritten. Safe to run again.
    * A CSV report is written next to the Excel file (git-ignored: it holds salaries - do not share it).
"""
import csv
from datetime import datetime
from decimal import Decimal

from django.core.management.base import BaseCommand, CommandError
from django.db import transaction

from apps.tenants.models import Tenant

from .import_steam_hr import OLD_ERP_TAG, as_int, as_money, read_rows, stitch, Command as EmployeeImport

D0 = Decimal('0')

# old ERP column -> (component code, name, order on payslip, is the existing ERP component)
OLD_COMPONENTS = [
    ('Basic', 'BASIC', 'Basic salary', 1),
    ('HRA', 'HRA', 'House rent allowance', 3),
    ('Conveyance', 'CONV', 'Conveyance allowance', 4),
    ('PeforAallownce', 'PERF', 'Performance allowance', 6),
    ('EduAllownce', 'EDU', 'Education allowance', 7),
    ('OthereAllowance', 'OTHER_ALW', 'Other allowance', 8),
    ('MobileAllowance', 'MOBILE', 'Mobile allowance', 10),
    ('InternetAllowance', 'INTERNET', 'Internet allowance', 11),
]


class Command(BaseCommand):
    help = 'Import current salaries of Steam Equipments employees from the old ERP Excel export.'

    def add_arguments(self, parser):
        parser.add_argument('file_path', nargs='?', help='Excel file (default: data_imports/STEAM EQUPIMENTS/HR_data.*)')
        parser.add_argument('--tenant', required=True, help='Company subdomain, e.g. apocorp')
        parser.add_argument('--dry-run', action='store_true', help='Report only; nothing is saved')

    def handle(self, *args, **opts):
        path = EmployeeImport._find_file(self, opts['file_path'])
        try:
            tenant = Tenant.objects.get(subdomain=opts['tenant'], is_active=True)
        except Tenant.DoesNotExist:
            raise CommandError(f"Company '{opts['tenant']}' not found or inactive.")

        from apps.hr.models import SalaryStructure
        structure = SalaryStructure.objects.filter(tenant=tenant, is_default=True, is_active=True).first()
        if not structure:
            raise CommandError('No default salary structure. Run HR setup first:  python manage.py hr_setup --tenant '
                               f'{tenant.subdomain}')

        header, records, _ = stitch(read_rows(path))
        ix = {h: i for i, h in enumerate(header)}
        missing = [c for c, *_ in OLD_COMPONENTS if c not in ix] + [c for c in ('TotalSalary',) if c not in ix]
        if missing:
            raise CommandError(f'Salary columns not found in the file: {missing}')
        dry = opts['dry_run']
        self.stdout.write(f"{'[DRY RUN] ' if dry else ''}{path.name}: salaries for {tenant.company_name} ({tenant.subdomain})")

        report, counts = [], {}

        class Rollback(Exception):
            pass

        try:
            with transaction.atomic():
                self._import(tenant, structure, records, ix, report, counts)
                if dry:
                    raise Rollback()
        except Rollback:
            pass

        stamp = datetime.now().strftime('%Y%m%d_%H%M%S') + ('_dryrun' if dry else '')
        out = path.parent / f'hr_salary_review_{stamp}.csv'
        with open(out, 'w', newline='', encoding='utf-8-sig') as f:
            w = csv.writer(f)
            w.writerow(['employee_code', 'name', 'result', 'old_monthly_total', 'gross_monthly', 'old_erp_pf',
                        'new_pf_employee', 'employer_pf', 'employer_esi', 'ctc_annual', 'notes'])
            w.writerows(report)

        self.stdout.write('')
        for k, v in sorted(counts.items()):
            self.stdout.write(f'  {k.replace("_", " "):26} {v}')
        self.stdout.write(f'  report                     {out}')
        style = self.style.WARNING if dry else self.style.SUCCESS
        self.stdout.write(style('Dry run finished - nothing was saved.' if dry else 'Salary import finished.'))

    def _import(self, tenant, structure, records, ix, report, counts):
        from apps.hr import statutory
        from apps.hr.common import r0, settings_for
        from apps.hr.models import Employee, EmployeeSalary, SalaryComponent

        def bump(k):
            counts[k] = counts.get(k, 0) + 1

        s = settings_for(tenant)

        # components: reuse the ERP's own (BASIC / HRA / CONV), create the old ERP allowances if missing
        comps = {}
        for _col, code, name, order in OLD_COMPONENTS:
            comps[code], made = SalaryComponent.objects.get_or_create(
                tenant=tenant, code=code,
                defaults=dict(name=name, kind='EARNING', calc='FIXED', value=D0, taxable=True, pf_wage=False,
                              esi_wage=True, is_basic_da=False, prorate=True, order=order))
            if made:
                bump('components_created')
        employer_comps = {c.code: c for c in SalaryComponent.objects.filter(tenant=tenant, code__in=('PF_ER', 'ESI_ER'))}

        # employees from the old ERP, by old id
        by_old_id = {}
        for emp in Employee.objects.filter(tenant=tenant).only('id', 'tags', 'status', 'employee_code', 'first_name',
                                                               'middle_name', 'last_name', 'pf_applicable',
                                                               'esi_applicable', 'date_of_joining', 'tenant_id'):
            for t in emp.tags or []:
                if str(t).startswith('old_erp:'):
                    by_old_id[str(t)] = emp
        has_salary = set(EmployeeSalary.objects.filter(tenant=tenant).values_list('employee_id', flat=True))

        def v(row, col):
            return row[ix[col]] if ix.get(col) is not None and ix[col] < len(row) else None

        for _excel_row, r in records:
            emp = by_old_id.get(OLD_ERP_TAG.format(as_int(v(r, 'EmployeeID'))))
            if emp is None:
                if as_int(v(r, 'Active')) == 1:
                    bump('active_not_in_hr')
                continue
            if emp.status not in ('ACTIVE', 'ON_NOTICE'):
                continue                          # leavers are not paid
            name = emp.full_name
            old_total = as_money(v(r, 'TotalSalary'))
            if emp.pk in has_salary:
                bump('skipped_has_salary')
                report.append([emp.employee_code, name, 'skipped: already has a salary', old_total] + [''] * 7)
                continue

            notes = []
            amounts = [(code, as_money(v(r, col))) for col, code, _n, _o in OLD_COMPONENTS]
            amounts = [(code, a) for code, a in amounts if a > 0]
            gross = sum((a for _, a in amounts), D0)
            if gross <= 0 and old_total > 0:
                amounts, gross = [('BASIC', old_total)], old_total
                notes.append('old ERP had only a total - all put in Basic, please split')
            if gross <= 0:
                bump('skipped_no_salary_in_old_erp')
                report.append([emp.employee_code, name, 'skipped: no salary in old ERP', old_total] + [''] * 7)
                continue
            if old_total and abs(gross - old_total) >= 1:
                notes.append(f'components add up to {gross}, old ERP total says {old_total}; components used')

            # breakup lines in the payroll's own format (same keys as payroll.build_breakup)
            lines = []

            def add(comp, monthly, kind=None):
                m = r0(monthly)
                lines.append({'code': comp.code, 'name': comp.name, 'kind': kind or comp.kind, 'monthly': m,
                              'annual': m * 12, 'taxable': comp.taxable, 'pf_wage': comp.pf_wage,
                              'esi_wage': comp.esi_wage, 'is_basic_da': comp.is_basic_da or comp.code == 'BASIC',
                              'prorate': comp.prorate})

            for code, a in amounts:
                add(comps[code], a)
            # whole rupees per component; a rounding gap of up to Rs 5 goes on the largest allowance (as payroll does)
            diff = r0(old_total) - sum((x['monthly'] for x in lines), D0)
            if old_total and diff and abs(diff) <= 5:
                others = [x for x in lines if x['code'] != 'BASIC'] or lines
                biggest = max(others, key=lambda x: x['monthly'])
                biggest['monthly'] += diff
                biggest['annual'] = biggest['monthly'] * 12
            gross = sum((x['monthly'] for x in lines), D0)

            # employer contributions, same rules as the monthly payroll calculation
            basic_pf = sum((x['monthly'] for x in lines if x['pf_wage']), D0)
            pf_wage = max(basic_pf, gross / 2) if s.apply_50pct_wage_rule else basic_pf
            pf_er = pf_ee = D0
            if s.pf_enabled and emp.pf_applicable and pf_wage > 0:
                epf_wage = pf_wage if s.pf_on_full_wage else min(pf_wage, Decimal(s.pf_wage_ceiling))
                pf_er = r0(epf_wage * Decimal(s.pf_employer_rate) / 100)
                pf_ee = r0(epf_wage * Decimal(s.pf_employee_rate) / 100)
            old_pf = as_money(v(r, 'PFAmt')) if 'PFAmt' in ix else D0
            if emp.pf_applicable and pf_ee and not old_pf:
                notes.append(f'CHECK PF: old ERP deducted no PF, new payroll will deduct Rs {pf_ee} - '
                             'untick "PF applicable" on the employee if they should stay without PF')
                bump('check_pf_was_zero_in_old_erp')
            elif abs(pf_ee - old_pf) >= 1:
                notes.append(f'PF changes from Rs {old_pf} to Rs {pf_ee} (12% of the actual PF wage)')
                bump('pf_amount_changes')
            esi_gross = sum((x['monthly'] for x in lines if x['esi_wage']), D0)
            esi_er = D0
            if s.esi_enabled and emp.esi_applicable and esi_gross <= Decimal(s.esi_wage_limit):
                esi_er = statutory.ceil_rupee(esi_gross * Decimal(s.esi_employer_rate) / 100)
            if emp.esi_applicable and esi_gross > Decimal(s.esi_wage_limit):
                notes.append('ESI marked applicable but gross is above the ESI limit - no ESI')
            for code, amt in (('PF_ER', pf_er), ('ESI_ER', esi_er)):
                if amt > 0 and code in employer_comps:
                    add(employer_comps[code], amt, 'EMPLOYER')
            basic = sum((x['monthly'] for x in lines if x['is_basic_da']), D0)
            if s.apply_50pct_wage_rule and basic < gross / 2:
                notes.append(f'Basic is {basic / gross * 100:.0f}% of gross - PF uses the 50% wage rule')

            gross_m = sum((x['monthly'] for x in lines if x['kind'] == 'EARNING'), D0)
            ctc_annual = sum((x['monthly'] for x in lines), D0) * 12
            for x in lines:
                x['monthly'], x['annual'] = str(x['monthly']), str(x['annual'])

            EmployeeSalary.objects.create(
                tenant=tenant, employee=emp, effective_from=emp.date_of_joining, ctc_annual=ctc_annual,
                structure=structure, breakup=lines, gross_monthly=gross_m, reason='JOINING',
                note=f'Current salary from old ERP (monthly total {old_total})', warnings=notes)
            bump('salary_created')
            report.append([emp.employee_code, name, 'created', old_total, gross_m, old_pf, pf_ee, pf_er, esi_er,
                           ctc_annual, '; '.join(notes)])
