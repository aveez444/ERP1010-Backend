"""
Demo company for HR:  python manage.py load_hr_demo

Company code `hrdemo` ("ApoCorp Demo Industries"), password Demo@12345 for every login:
  hradmin       HR Administrator            md.demo      Managing Director (leadership)
  payroll.demo  Payroll administrator       hr.pooja     HR executive
  mgr.sales     Sales GM (line manager)     mgr.service  Service & commissioning head
  rep.ahmed / rep.priya / rep.karan        field sales (work mode Field — punch from anywhere, no late marks)
  eng.ravi      commissioning engineer      emp.neha     accounts executive (self-service)

HR V1 demo: people, attendance & leave, payroll and performance only (no field days, expense claims, recruitment,
learning, announcements or letters — those modules come in a later version).
Safe to re-run: it stops if the company already has employees (use --reset to wipe the demo company first).
All names, companies and sites are made up.
"""
import random
from datetime import date, datetime, time, timedelta
from decimal import Decimal

from django.contrib.auth.models import User
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.utils import timezone

from apps.accounts.models import TenantUser
from apps.hr import attendance, leave, payroll, people, performance
from apps.hr import models as m
from apps.hr.common import D, daterange, month_bounds, today
from apps.hr.middleware import india_time
from apps.hr.setup import run_setup
from apps.hr.workcal import holidays_between, holiday_name, is_week_off
from apps.tenants.models import Tenant

PW = 'Demo@12345'
R = random.Random(42)

LOCS = [('Pune HQ — Hinjewadi', 'PNQ', 'Plot 14, Phase 1, Hinjewadi, Pune 411057', 'Pune', 'MH', 18.5913, 73.7389, 250),
        ('Mumbai branch — Andheri', 'BOM', 'Unit 502, Andheri Kurla Road, Mumbai 400059', 'Mumbai', 'MH', 19.1136, 72.8697, 200),
        ('Bengaluru office — Whitefield', 'BLR', 'ITPL Road, Whitefield, Bengaluru 560066', 'Bengaluru', 'KA', 12.9698, 77.7500, 200)]

# code, first, last, gender, dob, doj, dept, designation, grade, loc, mode, manager#, ctc, login, hr_role, extra
PEOPLE = [
    (1, 'Rajesh', 'Mehta', 'M', '1972-03-14', '2012-04-01', 'Management', 'Managing Director', 'G1', 0, 'OFFICE', None, 7200000, 'md.demo', 'LEADERSHIP', {}),
    (2, 'Sunita', 'Rao', 'F', '1981-07-22', '2016-06-15', 'HR & Admin', 'Head of Department', 'G2', 0, 'OFFICE', 1, 2800000, 'hradmin', 'HR_ADMIN', {}),
    (3, 'Anil', 'Joshi', 'M', '1979-11-02', '2017-01-09', 'Finance & Accounts', 'Manager', 'G3', 0, 'OFFICE', 1, 1600000, 'payroll.demo', 'PAYROLL', {}),
    (4, 'Vikram', 'Shah', 'M', '1980-01-30', '2015-08-03', 'Sales & Marketing', 'General Manager', 'G2', 0, 'OFFICE', 1, 3000000, 'mgr.sales', 'EMPLOYEE', {}),
    (5, 'Suresh', 'Iyer', 'M', '1978-05-19', '2014-11-17', 'Service & Commissioning', 'Head of Department', 'G2', 0, 'OFFICE', 1, 2600000, 'mgr.service', 'EMPLOYEE', {}),
    (6, 'Ahmed', 'Khan', 'M', '1994-09-08', '2021-07-12', 'Sales & Marketing', 'Sales Executive', 'G5', 0, 'FIELD', 4, 620000, 'rep.ahmed', 'EMPLOYEE', {}),
    (7, 'Priya', 'Nair', 'F', '1991-12-25', '2019-02-04', 'Sales & Marketing', 'Sales Executive', 'G4', 0, 'FIELD', 4, 960000, 'rep.priya', 'EMPLOYEE', {}),
    (8, 'Karan', 'Malhotra', 'M', '1996-04-11', '2023-05-22', 'Sales & Marketing', 'Sales Executive', 'G5', 1, 'FIELD', 4, 580000, 'rep.karan', 'EMPLOYEE', {}),
    (9, 'Sneha', 'Patil', 'F', '1998-02-17', '2024-09-02', 'Sales & Marketing', 'Sales Executive', 'G5', 1, 'FIELD', 4, 480000, None, None, {}),
    (10, 'Ravi', 'Kumar', 'M', '1990-06-03', '2020-03-16', 'Service & Commissioning', 'Service Engineer', 'G4', 0, 'FIELD', 5, 840000, 'eng.ravi', 'EMPLOYEE', {}),
    (11, 'Arjun', 'Reddy', 'M', '1995-08-27', '2022-10-10', 'Service & Commissioning', 'Service Engineer', 'G5', 2, 'FIELD', 5, 600000, None, None, {}),
    (12, 'Imran', 'Shaikh', 'M', '1999-01-05', '2023-12-04', 'Service & Commissioning', 'Technician', 'G6', 0, 'FIELD', 5, 240000, None, None, {}),
    (13, 'Rohit', 'Deshmukh', 'M', '2000-10-14', '2026-05-04', 'Sales & Marketing', 'Sales Executive', 'G6', 0, 'FIELD', 4, 252000, None, None,
     {'employment_type': 'PROBATION', 'probation_end_date': '2026-11-01'}),
    (14, 'Meera', 'Joshi', 'F', '1983-03-09', '2016-09-12', 'Engineering', 'Head of Department', 'G3', 0, 'OFFICE', 1, 1800000, None, None, {}),
    (15, 'Nikhil', 'Kapoor', 'M', '1990-12-01', '2019-07-01', 'Engineering', 'Senior Engineer', 'G4', 0, 'OFFICE', 14, 1100000, None, None, {}),
    (16, 'Aditi', 'Sharma', 'F', '1997-05-23', '2022-01-17', 'Engineering', 'Engineer', 'G5', 0, 'OFFICE', 14, 650000, None, None, {}),
    (17, 'Ganesh', 'Pawar', 'M', '1977-08-15', '2013-05-06', 'Production', 'Manager', 'G3', 0, 'OFFICE', 1, 1500000, None, None, {'shift': 'S1'}),
    (18, 'Santosh', 'Jadhav', 'M', '1988-02-12', '2018-02-12', 'Production', 'Technician', 'G6', 0, 'OFFICE', 17, 260000, None, None, {'shift': 'S1'}),
    (19, 'Mahesh', 'Shinde', 'M', '1993-07-07', '2020-08-24', 'Production', 'Technician', 'G6', 0, 'OFFICE', 17, 250000, None, None, {'shift': 'S1'}),
    (20, 'Lata', 'More', 'F', '1995-09-30', '2021-11-08', 'Production', 'Technician', 'G6', 0, 'OFFICE', 17, 240000, None, None, {'shift': 'S1'}),
    (21, 'Kavita', 'Menon', 'F', '1986-04-04', '2018-10-01', 'Purchase', 'Assistant Manager', 'G4', 0, 'OFFICE', 1, 900000, None, None, {}),
    (22, 'Ramesh', 'Gaikwad', 'M', '1984-11-19', '2017-04-17', 'Stores & Logistics', 'Executive', 'G5', 0, 'OFFICE', 21, 420000, None, None, {}),
    (23, 'Deepak', 'Verma', 'M', '1987-06-21', '2019-12-02', 'Quality', 'Manager', 'G4', 0, 'OFFICE', 1, 1000000, None, None, {}),
    (24, 'Neha', 'Gupta', 'F', '1996-03-28', '2022-06-20', 'Finance & Accounts', 'Executive', 'G5', 0, 'OFFICE', 3, 450000, 'emp.neha', 'EMPLOYEE', {}),
    (25, 'Pooja', 'Kulkarni', 'F', '1997-10-10', '2023-03-13', 'HR & Admin', 'Executive', 'G5', 0, 'OFFICE', 2, 480000, 'hr.pooja', 'HR_EXEC', {}),
    (26, 'Sameer', 'Qureshi', 'M', '1992-01-15', '2021-02-01', 'IT', 'Engineer', 'G5', 0, 'HYBRID', 1, 720000, None, None, {}),
    (27, 'Farhan', 'Ali', 'M', '1993-05-05', '2020-06-01', 'Engineering', 'Engineer', 'G5', 0, 'OFFICE', 14, 700000, None, None, {}),
    (28, 'Swati', 'Bhosale', 'F', '1995-12-12', '2021-04-05', 'Sales & Marketing', 'Executive', 'G5', 1, 'OFFICE', 4, 500000, None, None,
     {'status': 'SEPARATED', 'date_of_exit': '2026-06-30'}),
    (29, 'Manoj', 'Tiwari', 'M', '1990-03-03', '2019-01-07', 'Production', 'Technician', 'G6', 0, 'OFFICE', 17, 260000, None, None,
     {'status': 'SEPARATED', 'date_of_exit': '2026-03-31', 'shift': 'S1'}),
    (30, 'Tanvi', 'Kulkarni', 'F', '2001-08-08', '2026-10-19', 'Quality', 'Engineer', 'G6', 0, 'OFFICE', 23, 420000, None, None,
     {'status': 'ONBOARDING', 'employment_type': 'PROBATION'}),
    (31, 'Yash', 'Agarwal', 'M', '2002-02-02', '2025-12-01', 'Finance & Accounts', 'Trainee', 'G6', 0, 'OFFICE', 3, 220000, None, None,
     {'employment_type': 'PROBATION', 'probation_end_date': '2026-10-31'}),
    (32, 'Divya', 'Menon', 'F', '1992-07-19', '2020-01-13', 'Sales & Marketing', 'Assistant Manager', 'G4', 0, 'HYBRID', 4, 850000, None, None, {}),
]


class Command(BaseCommand):
    help = 'Load the HR demo company (hrdemo)'

    def add_arguments(self, parser):
        parser.add_argument('--reset', action='store_true', help='Delete the demo company first')
        parser.add_argument('--tenant', help='Load the HR demo into this existing ERP company instead (e.g. erpdemo). '
                                             'Logins that already exist in that company are linked, not created again.')

    @india_time
    def handle(self, *args, **o):
        code = o.get('tenant')
        self.into_erp_company = bool(code)
        if code:
            tenant = Tenant.objects.filter(subdomain__iexact=code).first()
            if not tenant:
                raise CommandError(f'Company "{code}" not found.')
            if o['reset']:
                raise CommandError('--reset only works for the hrdemo company; it would delete a real ERP company.')
        else:
            tenant = Tenant.objects.filter(subdomain='hrdemo').first()
        if tenant and o['reset']:
            with transaction.atomic():
                for model in (m.Payslip, m.LeaveRequest, m.EmployeeSalary, m.Settlement):     # protected links first
                    model.objects.filter(tenant=tenant).delete()
                User.objects.filter(tenantuser__tenant=tenant).delete()
                tenant.delete()
            tenant = None
            self.stdout.write('Old demo company removed.')
        if tenant and m.Employee.objects.filter(tenant=tenant).exists():
            self.stdout.write('The demo company is already loaded (use --reset to load it again).')
            return
        self.t0 = today()
        with transaction.atomic():
            tenant = tenant or Tenant.objects.create(subdomain='hrdemo', company_name='ApoCorp Demo Industries',
                                                     company_address='Plot 14, Phase 1, Hinjewadi, Pune 411057', gstin='27AAACA1234F1Z5')
            self.tenant = tenant
            s = run_setup(tenant)
            s.is_demo = True
            s.employee_code_prefix = 'DEMO'
            s.next_employee_number = 33
            s.pt_state = 'MH'
            s.company_pan, s.company_tan = 'AAACA1234F', 'PNEA12345B'
            s.pf_establishment_code, s.esi_employer_code = 'PUPUN1234567000', '33000123450001001'
            s.save()
            self.settings = s
            self._org()
            self._people()
            self.stdout.write('Employees and salaries created.')
        self._history()
        self.stdout.write(self.style.SUCCESS(f'HR demo loaded. Company code: {tenant.subdomain} — logins hradmin / md.demo / mgr.sales / rep.ahmed / emp.neha … password Demo@12345'))

    # ─────────────────────────────────────────────────────────────────────
    def _org(self):
        t = self.tenant
        self.locs = []
        for name, code, addr, city, state, lat, lng, radius in LOCS:
            self.locs.append(m.WorkLocation.objects.create(tenant=t, name=name, code=code, address=addr, city=city, state=state,
                                                           latitude=Decimal(str(lat)), longitude=Decimal(str(lng)), radius_m=radius))
        self.depts = {d.name: d for d in m.Department.objects.filter(tenant=t)}
        self.desig = {d.name: d for d in m.Designation.objects.filter(tenant=t)}
        self.grades = {g.code: g for g in m.Grade.objects.filter(tenant=t)}
        self.shifts = {s.code: s for s in m.Shift.objects.filter(tenant=t)}
        self.std = m.SalaryStructure.objects.get(tenant=t, is_default=True)
        self.fieldst = m.SalaryStructure.objects.filter(tenant=t, is_default=False).first()

    def _people(self):
        t = self.tenant
        self.emp = {}
        self.users = {}
        hr_user = None
        for (n, first, last, g, dob, doj, dept, desig, grade, loc, mode, mgr, ctc, login, role, extra) in PEOPLE:
            data = {
                'employee_code': f'DEMO{n:04d}', 'first_name': first, 'last_name': last, 'gender': g,
                'date_of_birth': date.fromisoformat(dob), 'date_of_joining': date.fromisoformat(doj),
                'department': self.depts[dept], 'designation': self.desig[desig], 'grade': self.grades[grade], 'location': self.locs[loc],
                'work_mode': mode, 'reporting_manager': self.emp.get(mgr), 'shift': self.shifts[extra.get('shift', 'GEN')],
                'work_email': f'{first.lower()}.{last.lower()}@apocorp-demo.in', 'phone': f'98{R.randint(10000000, 99999999)}',
                'personal_email': f'{first.lower()}{R.randint(10, 99)}@mail-demo.in',
                'pan': f'{"ABCDE"[n % 5]}{"FGHIJ"[n % 5]}{"KLMNP"[n % 5]}P{first[0]}{1000 + n * 37}{"ABCDEFGHJK"[n % 10]}',
                'uan': f'10{R.randint(1000000000, 9999999999)}', 'aadhaar': f'{R.randint(2000, 9999)}{R.randint(10000000, 99999999)}',
                'bank_name': R.choice(['HDFC Bank', 'ICICI Bank', 'State Bank of India', 'Axis Bank', 'Kotak Mahindra Bank']),
                'bank_account': f'{R.randint(10000000000, 99999999999)}', 'bank_ifsc': R.choice(['HDFC0001234', 'ICIC0004567', 'SBIN0011223', 'UTIB0000789', 'KKBK0001010']),
                'city': self.locs[loc].city, 'state': self.locs[loc].state, 'marital_status': R.choice(['SINGLE', 'MARRIED']),
                'blood_group': R.choice(['A+', 'B+', 'O+', 'AB+', 'O-']), 'emergency_name': R.choice(['Spouse', 'Father', 'Mother']),
                'emergency_relation': 'Family', 'emergency_phone': f'97{R.randint(10000000, 99999999)}',
                'current_address': f'{R.randint(1, 400)}, {R.choice(["Green Park", "Sai Nagar", "Lake View", "Sunshine Residency"])}, {self.locs[loc].city}',
                'notice_period_days': self.grades[grade].notice_days,
                'esi_number': f'31{R.randint(10000000, 99999999)}' if ctc <= 252000 else '',
                'tax_regime': 'OLD' if n in (3, 7) else 'NEW',
            }
            for k in ('employment_type', 'status'):
                if k in extra:
                    data[k] = extra[k]
            for k in ('probation_end_date', 'date_of_exit'):
                if k in extra:
                    data[k] = date.fromisoformat(extra[k])
            e = people.create_employee(t, data, hr_user, checklist=n in (13, 30, 31))
            self.emp[n] = e
            if n == 1 and self.into_erp_company:
                # Loading into an ERP company: its own manager login becomes the managing director (full history, whole
                # company below), so My HR is complete for the login people actually use; HR admin rights as before.
                erp_mgr = (TenantUser.objects.filter(tenant=t, role='manager', is_active=True)
                           .exclude(user__username__in=[x[13] for x in PEOPLE if x[13]]).select_related('user').order_by('id').first())
                if erp_mgr:
                    login, role = erp_mgr.user.username, 'HR_ADMIN'
            if login:
                u = User.objects.filter(username__iexact=login).first()
                if u and not TenantUser.objects.filter(user=u, tenant=t).exists():
                    u = None            # the name belongs to a login of another company: leave this employee without one
                    login = None
                elif u is None:
                    u = User.objects.create_user(username=login, password=PW, first_name=first, last_name=last, email=data['work_email'])
                    TenantUser.objects.create(user=u, tenant=t, role='manager' if role in ('HR_ADMIN', 'LEADERSHIP') else 'employee')
                # an existing ERP login of this company is linked as it is (its password is not changed)
            if login:
                m.HrAccess.objects.update_or_create(tenant=t, user=u, defaults={'role': role})
                e.user = u
                e.save(update_fields=['user'])
                self.users[n] = u
                if role == 'HR_ADMIN':
                    hr_user = u
            if e.status == 'SEPARATED' and e.user_id:
                e.user.is_active = False
                e.user.save()
        self.hr = self.users[2]
        self.payroll_user = self.users[3]
        for d, head in (('Management', 1), ('HR & Admin', 2), ('Finance & Accounts', 3), ('Sales & Marketing', 4),
                        ('Service & Commissioning', 5), ('Engineering', 14), ('Production', 17), ('Purchase', 21), ('Quality', 23)):
            self.depts[d].head = self.emp[head]
            self.depts[d].save(update_fields=['head'])
        # salaries: joining CTC, revisions on 1 Apr 2025 / 1 Apr 2026
        for (n, *_rest) in PEOPLE:
            e = self.emp[n]
            ctc = D(dict((p[0], p[12]) for p in PEOPLE)[n])
            st = self.fieldst if e.work_mode == 'FIELD' else self.std
            last_raise = 2025 if n == 7 else 2026          # Priya: no raise since Apr 2025 (a retention signal)
            aprils = [date(y, 4, 1) for y in range(e.date_of_joining.year + 1, last_raise + 1)
                      if date(y, 4, 1) > e.date_of_joining + timedelta(days=200)][-4:]
            if n in (28, 29):
                aprils = []
            amounts = [(ctc / (D('1.085') ** (len(aprils) - i - 1))).quantize(D('1000')) for i in range(len(aprils))]
            first_ctc = (amounts[0] / D('1.085')).quantize(D('1000')) if aprils else ctc
            payroll.set_salary(e, ctc_annual=first_ctc, structure=st, effective_from=e.date_of_joining, reason='JOINING', by_user=self.hr)
            for eff, amount in zip(aprils, amounts):
                payroll.set_salary(e, ctc_annual=amount, structure=st, effective_from=eff, reason='INCREMENT', by_user=self.hr,
                                   note='Annual increment')

    # ─────────────────────────────────────────────────────────────────────
    def _history(self):
        t = self.tenant
        start = date(2026, 4, 1)
        end = self.t0 - timedelta(days=1)
        with transaction.atomic():
            self._leaves(start, end)
            self.stdout.write('Leave history created.')
            self._attendance(start, end)
            self.stdout.write('Attendance created.')
        self._exits_before_payroll()
        self._loans()
        for mo in range(4, 10):
            self._payroll_month(2026, mo)
            self.stdout.write(f'Payroll {mo:02d}/2026 approved.')
        with transaction.atomic():
            self._settlements()
            self._today()
            self._performance()
            self.stdout.write('Goals and reviews created.')
            self._misc()
        performance.refresh_auto_goals(tenant=t)

    def _working_days(self, e, start, end):
        s = self.settings
        hols = holidays_between(self.tenant, start, end)
        return [d for d in daterange(max(start, e.date_of_joining), min(end, e.date_of_exit or end))
                if not is_week_off(d, s, e.shift) and not holiday_name(hols, d, e.location_id)]

    def _leaves(self, start, end):
        types = {lt.code: lt for lt in m.LeaveType.objects.filter(tenant=self.tenant)}
        self.leave_days = {}
        for n, e in self.emp.items():
            if e.status in ('ONBOARDING',) or n in (29,):
                continue
            days = self._working_days(e, start, end)
            if len(days) < 30:
                continue
            taken = set()
            for code, count in R.sample([('CL', 1), ('SL', 2), ('EL', 3), ('CL', 2), ('SL', 1)], R.randint(1, 3)):
                for _ in range(10):
                    i = R.randint(0, len(days) - count - 1)
                    block = days[i:i + count]
                    if (block[-1] - block[0]).days <= count + 2 and not (set(block) & taken):
                        break
                else:
                    continue
                try:
                    leave.apply(e, leave_type=types[code], start=block[0], end=block[-1], reason=R.choice(
                        ['Family function', 'Not feeling well', 'Personal work', 'Travelling to hometown', 'Medical appointment']),
                        by_user=self.hr, by_hr=True, auto_approve=True)
                    taken |= set(block)
                except leave.LeaveError:
                    pass
            self.leave_days[n] = taken

    def _attendance(self, start, end):
        t = self.tenant
        tz = timezone.get_current_timezone()
        punches = []
        for n, e in self.emp.items():
            if e.status == 'ONBOARDING':
                continue
            wd = self._working_days(e, start, end)
            off = self.leave_days.get(n, set())
            for d in wd:
                if d in off or R.random() < 0.015:
                    continue
                def at(h, mi):
                    return timezone.make_aware(datetime.combine(d, time(h, 0)) + timedelta(minutes=mi), tz)
                if e.shift.code == 'S1':
                    tin, tout = at(6, R.randint(45, 72)), at(15, R.randint(30, 65))
                elif e.work_mode == 'FIELD':
                    tin, tout = at(9, R.randint(0, 40)), at(18, R.randint(10, 75))
                else:
                    late = R.random() < (0.22 if n in (16, 26) else 0.07)
                    tin = at(9, R.randint(46, 80) if late else R.randint(5, 42))
                    tout = at(18, R.randint(20, 70))
                loc = e.location
                if e.work_mode == 'FIELD':
                    lat, lng, ok = loc.latitude + D(R.uniform(-0.03, 0.03)), loc.longitude + D(R.uniform(-0.03, 0.03)), None
                    src = 'MOBILE'
                else:
                    lat, lng, ok, src = loc.latitude + D(R.uniform(-0.0006, 0.0006)), loc.longitude + D(R.uniform(-0.0006, 0.0006)), True, R.choice(['WEB', 'MOBILE'])
                punches.append(m.AttendancePunch(tenant=t, employee=e, at=tin, kind='IN', latitude=lat.quantize(D('0.000001')),
                                                 longitude=lng.quantize(D('0.000001')), accuracy_m=R.randint(5, 30), location=loc,
                                                 distance_m=R.randint(5, 120) if ok else None, geofence_ok=ok, source=src))
                if R.random() > 0.012:
                    punches.append(m.AttendancePunch(tenant=t, employee=e, at=tout, kind='OUT', latitude=lat.quantize(D('0.000001')),
                                                     longitude=lng.quantize(D('0.000001')), accuracy_m=R.randint(5, 30), location=loc,
                                                     distance_m=R.randint(5, 120) if ok else None, geofence_ok=ok, source=src))
        m.AttendancePunch.objects.bulk_create(punches, batch_size=1000)
        emps = list(m.Employee.objects.filter(tenant=t).exclude(status='ONBOARDING').select_related('shift'))
        attendance.rebuild(t, emps, start, end)

    def _exits_before_payroll(self):
        t = self.tenant
        for n, kind, reason, submitted, lwd in ((29, 'RESIGNATION', 'HEALTH', date(2026, 2, 27), date(2026, 3, 31)),
                                                (28, 'RESIGNATION', 'BETTER_OPPORTUNITY', date(2026, 6, 1), date(2026, 6, 30))):
            e = self.emp[n]
            m.Separation.objects.create(tenant=t, employee=e, kind=kind, reason_category=reason, reason='Moving on.', submitted_on=submitted,
                                        last_working_day=lwd, notice_days=30, status='COMPLETED', approved_by=self.hr, rehire_eligible=True,
                                        exit_interview={'would_rejoin': 'Yes', 'liked': 'Team and learning', 'improve': 'Pay reviews could be faster'})
            m.EmploymentEvent.objects.create(tenant=t, employee=e, kind='SEPARATED', effective_date=lwd, details={'reason': reason}, created_by=self.hr)

    def _loans(self):
        t = self.tenant
        m.Loan.objects.create(tenant=t, employee=self.emp[12], kind='ADVANCE', amount=D(20000), emi=D(5000), start_year=2026, start_month=8,
                              balance=D(20000), reason='Family medical expenses', status='ACTIVE', approved_by=self.payroll_user)
        m.Loan.objects.create(tenant=t, employee=self.emp[19], kind='LOAN', amount=D(50000), emi=D(5000), start_year=2026, start_month=11,
                              balance=D(50000), reason='Two-wheeler purchase', status='PENDING')

    def _payroll_month(self, y, mo):
        t = self.tenant
        start, end = month_bounds(y, mo)
        run, _ = m.PayrollRun.objects.get_or_create(tenant=t, year=y, month=mo)
        if mo in (6, 9):
            inc = m.SalaryComponent.objects.get(tenant=t, code='INCENTIVE')
            for n, amt in ((7, 25000), (6, 12000), (9, 8000), (8, 4000)):
                m.PayrollInput.objects.create(tenant=t, run=run, employee=self.emp[n], component=inc, amount=D(amt), note='Quarterly sales incentive')
        if mo == 8:
            ot = m.SalaryComponent.objects.get(tenant=t, code='OT')
            for n in (18, 19, 20):
                m.PayrollInput.objects.create(tenant=t, run=run, employee=self.emp[n], component=ot, amount=D(R.randrange(1500, 4000, 100)), note='Overtime — shutdown week')
        payroll.calculate_run(run, self.payroll_user)
        payroll.approve_run(run, self.users[1])
        if mo < 9:
            payroll.mark_paid(run, end, f'NEFT-{y}{mo:02d}-SAL', self.payroll_user)

    def _settlements(self):
        for n in (28, 29):
            e = self.emp[n]
            sep = e.separations.first()
            lines = payroll.compute_settlement(e, sep.last_working_day, sep)
            earn, ded, net = payroll.settlement_totals(lines)
            m.Settlement.objects.create(tenant=self.tenant, employee=e, separation=sep, last_working_day=sep.last_working_day, lines=lines,
                                        total_earnings=earn, total_deductions=ded, net_amount=net, status='PAID', approved_by=self.users[1],
                                        paid_on=sep.last_working_day + timedelta(days=25))

    def _today(self):
        t = self.tenant
        tz = timezone.get_current_timezone()
        now = timezone.now()
        d = self.t0
        types = {lt.code: lt for lt in m.LeaveType.objects.filter(tenant=t)}
        # leave: on leave today, pending requests, a rejected one
        for n, code, s, e_, status in ((16, 'SL', d, d, 'APPROVED'), (18, 'CL', d, d, 'APPROVED'), (24, 'CL', d + timedelta(days=6), d + timedelta(days=7), 'PENDING'),
                                       (15, 'EL', d + timedelta(days=12), d + timedelta(days=14), 'PENDING'), (6, 'CL', d + timedelta(days=3), d + timedelta(days=3), 'PENDING'),
                                       (21, 'EL', d + timedelta(days=20), d + timedelta(days=24), 'PENDING')):
            try:
                req = leave.apply(self.emp[n], leave_type=types[code], start=s, end=e_, reason=R.choice(['Family wedding', 'Fever', 'Personal work', 'Vacation with family']),
                                  by_user=self.emp[n].user or self.hr, by_hr=True, auto_approve=False)
                if status == 'APPROVED':
                    leave.decide(req, True, self.hr, 'Get well soon' if code == 'SL' else '')
            except leave.LeaveError as exc:
                self.stdout.write(f'  (leave skipped: {exc})')
        # today's punches (field staff punch from wherever they are)
        if not is_week_off(d, self.settings) and not holiday_name(holidays_between(t, d, d), d, None):
            rows = []
            for n, e in self.emp.items():
                if e.status not in ('ACTIVE', 'ON_NOTICE') or n in (16, 18):
                    continue
                if e.shift.code == 'S1':
                    tin = timezone.make_aware(datetime.combine(d, time(6, 50)) + timedelta(minutes=R.randint(0, 25)), tz)
                else:
                    tin = timezone.make_aware(datetime.combine(d, time(9, 5)) + timedelta(minutes=R.randint(0, 42) if n not in (26, 32) else R.randint(50, 75)), tz)
                if tin > now or R.random() < 0.06:
                    continue
                loc = e.location
                if e.work_mode == 'FIELD':
                    rows.append(m.AttendancePunch(tenant=t, employee=e, at=tin, kind='IN',
                                                  latitude=(loc.latitude + D(R.uniform(-0.03, 0.03))).quantize(D('0.000001')),
                                                  longitude=(loc.longitude + D(R.uniform(-0.03, 0.03))).quantize(D('0.000001')),
                                                  accuracy_m=R.randint(5, 25), location=loc, geofence_ok=None, source='MOBILE'))
                    continue
                rows.append(m.AttendancePunch(tenant=t, employee=e, at=tin, kind='IN', latitude=loc.latitude, longitude=loc.longitude,
                                              accuracy_m=R.randint(5, 25), location=loc, distance_m=R.randint(5, 90), geofence_ok=True, source='MOBILE'))
                if e.shift.code == 'S1' and now > timezone.make_aware(datetime.combine(d, time(15, 40)), tz):
                    rows.append(m.AttendancePunch(tenant=t, employee=e, at=timezone.make_aware(datetime.combine(d, time(15, 35)), tz), kind='OUT',
                                                  latitude=loc.latitude, longitude=loc.longitude, location=loc, geofence_ok=True, source='MOBILE'))
            m.AttendancePunch.objects.bulk_create(rows)
        # regularisation requests waiting
        for n, back, kind, reason in ((24, 3, 'MISSED_PUNCH', 'Forgot to punch out — left at 6:40 pm after month-end closing.'),
                                      (26, 6, 'WFH', 'Worked from home for the server migration (approved on e-mail).')):
            dd = d - timedelta(days=back)
            m.Regularisation.objects.create(tenant=t, employee=self.emp[n], date=dd, reason_kind=kind, reason=reason,
                                            requested_in=time(9, 30), requested_out=time(18, 40), requested_status='P' if kind == 'MISSED_PUNCH' else 'WFH')
        emps = list(m.Employee.objects.filter(tenant=t).exclude(status='ONBOARDING').select_related('shift'))
        attendance.rebuild(t, emps, d - timedelta(days=7), d)
        # on notice / resignation waiting
        farhan = self.emp[27]
        sep = people.resign(farhan, {'kind': 'RESIGNATION', 'reason_category': 'HIGHER_STUDIES', 'reason': 'Joining a master\'s programme in Germany.',
                                     'submitted_on': d - timedelta(days=18)}, self.users[2])
        people.approve_separation(sep, self.hr, last_working_day=d + timedelta(days=12), note='Notice accepted; handover to Aditi.')
        for i, task in enumerate(m.ChecklistTask.objects.filter(employee=farhan, kind='OFFBOARDING').order_by('order')[:3]):
            task.done, task.done_by, task.done_at = True, self.hr, now - timedelta(days=2 - i)
            task.save()
        people.resign(self.emp[32], {'kind': 'RESIGNATION', 'reason_category': 'COMPENSATION', 'reason': 'Got an offer with a higher role and pay.',
                                     'submitted_on': d - timedelta(days=1)}, self.users[2])
        for task in m.ChecklistTask.objects.filter(employee=self.emp[30], kind='ONBOARDING').order_by('order')[:3]:
            task.done, task.done_by, task.done_at = True, self.hr, now
            task.save()

    def _performance(self):
        t = self.tenant
        comps = list(m.Competency.objects.filter(tenant=t))
        last = m.ReviewCycle.objects.create(tenant=t, name='FY 2025-26 Annual review', kind='ANNUAL', start_date=date(2025, 4, 1),
                                            end_date=date(2026, 3, 31), status='CLOSED', bell_curve={'5': 10, '4': 20, '3': 45, '2': 20, '1': 5})
        ratings = {1: 4.5, 2: 4, 3: 4, 4: 4, 5: 3.5, 6: 3, 7: 4.5, 8: 2.5, 9: 3, 10: 4, 11: 3.5, 12: 3, 14: 4, 15: 3.5, 16: 3,
                   17: 3, 18: 3, 19: 2, 20: 3, 21: 3.5, 22: 3, 23: 3, 24: 3.5, 25: 3, 26: 3, 27: 3.5, 28: 3, 32: 4}
        for n, r in ratings.items():
            e = self.emp[n]
            if e.date_of_joining > date(2025, 10, 1):
                continue
            inc = performance.suggested_increment(type('A', (), {'tenant': t, 'final_rating': D(str(r)), 'manager_rating': None})())
            m.Appraisal.objects.create(tenant=t, cycle=last, employee=e, reviewer=e.reporting_manager, status='ACKNOWLEDGED',
                                       goal_score=D(str(min(130, r * 24))), goal_rating=D(str(round(r))), competency_rating=D(str(r)),
                                       overall_score=D(str(r)), manager_rating=D(str(r)), final_rating=D(str(r)),
                                       potential=R.choice(['MEDIUM', 'HIGH', 'MEDIUM', 'LOW']), increment_pct=inc, increment_applied=True,
                                       manager_summary='Solid year with good customer feedback.' if r >= 3 else 'Missed several targets; needs closer follow-up.',
                                       self_submitted_at=timezone.make_aware(datetime(2026, 4, 10, 11)), manager_submitted_at=timezone.make_aware(datetime(2026, 4, 20, 16)),
                                       shared_at=timezone.make_aware(datetime(2026, 4, 28, 12)), acknowledged_at=timezone.make_aware(datetime(2026, 4, 30, 10)))
        cyc = m.ReviewCycle.objects.create(tenant=t, name='FY 2026-27 Annual review', kind='ANNUAL', start_date=date(2026, 4, 1),
                                           end_date=date(2027, 3, 31), status='MANAGER_REVIEW', self_review_due=date(2026, 10, 15),
                                           manager_review_due=date(2026, 10, 31), bell_curve={'5': 10, '4': 20, '3': 45, '2': 20, '1': 5})
        fy_s, fy_e = cyc.start_date, cyc.end_date
        G = m.Goal

        def goal(**kw):
            base = dict(tenant=t, cycle=cyc, start_date=fy_s, due_date=fy_e, status='ACTIVE', approved_by=self.users[1], created_by=self.hr)
            base.update(kw)
            g = G.objects.create(**base)
            return g
        c1 = goal(title='Grow order intake to ₹12 crore', kind='OBJECTIVE', category='BUSINESS', source='ROLLUP', weight=40)
        c2 = goal(title='Commission projects on time, first time right', kind='OBJECTIVE', category='CUSTOMER', source='ROLLUP', weight=30)
        goal(title='Customer satisfaction score of 90% or more', kind='OBJECTIVE', category='CUSTOMER', metric='PERCENT', start_value=D(82),
             target_value=D(90), current_value=D(87), weight=15)
        goal(title='Zero lost-time safety incidents', kind='OBJECTIVE', category='PROCESS', metric='MILESTONE', current_value=D(55), weight=15)
        sales_dept = goal(title='Sales team: ₹9 crore of orders', kind='KEY_RESULT', department=self.depts['Sales & Marketing'], source='ROLLUP', parent=c1, weight=70)
        svc_dept = goal(title='Service team: 120 commissioning & service jobs', kind='KEY_RESULT', department=self.depts['Service & Commissioning'],
                        source='ROLLUP', parent=c2, weight=60)
        sales_targets = {6: (25000000, 700, 20000000), 7: (60000000, 650, 20000000), 8: (15000000, 900, 18000000), 9: (12000000, 700, 16000000),
                         13: (4000000, 400, 6000000)}
        for n, (orders, visits, coll) in sales_targets.items():
            e = self.emp[n]
            s0 = max(fy_s, e.date_of_joining)
            p1, p2, p3 = R.uniform(0.35, 0.7), R.uniform(0.4, 0.75), R.uniform(0.3, 0.65)
            goal(employee=e, title='Book orders worth ₹{:.1f} crore'.format(orders / 1e7), kind='KRA', metric='CURRENCY', unit='₹',
                 target_value=D(orders), current_value=D(round(orders * p1, -4)), parent=sales_dept, weight=50, start_date=s0)
            goal(employee=e, title=f'Complete {visits} customer visits', kind='KRA', metric='NUMBER', unit='visits', target_value=D(visits),
                 current_value=D(round(visits * p2)), weight=25, start_date=s0)
            goal(employee=e, title='Collect ₹{:.1f} crore of payments'.format(coll / 1e7), kind='KRA', metric='CURRENCY', unit='₹',
                 target_value=D(coll), current_value=D(round(coll * p3, -4)), weight=25, start_date=s0)
        for n, (comm, svc) in {10: (290, 120), 11: (140, 280), 12: (100, 300)}.items():
            e = self.emp[n]
            goal(employee=e, title=f'Commission {comm} projects', kind='KRA', metric='NUMBER', unit='jobs', target_value=D(comm),
                 current_value=D(round(comm * R.uniform(0.4, 0.7))), parent=svc_dept, weight=45)
            goal(employee=e, title=f'Close {svc} service / AMC calls', kind='KRA', metric='NUMBER', unit='calls', target_value=D(svc),
                 current_value=D(round(svc * R.uniform(0.35, 0.65))), parent=svc_dept, weight=35)
            goal(employee=e, title='Attendance of 95% or more', kind='KRA', metric='PERCENT', target_value=D(95), source='ATTENDANCE', weight=20)
        manual = {
            3: [('Close the books by the 5th working day every month', 'MILESTONE', 'UP', 0, 100, [40, 55, 70], 40),
                ('Reduce debtor days from 78 to 60', 'NUMBER', 'DOWN', 78, 60, [74, 70, 69], 35)],
            24: [('Clear vendor bills within 3 days of receipt', 'PERCENT', 'UP', 60, 95, [70, 78, 84], 50),
                 ('Finish the GST reconciliation for every month', 'MILESTONE', 'UP', 0, 100, [30, 50, 60], 50)],
            21: [('Cut average purchase lead time to 12 days', 'NUMBER', 'DOWN', 19, 12, [17, 15, 14], 50),
                 ('Save ₹25 lakh through negotiation', 'CURRENCY', 'UP', 0, 2500000, [400000, 900000, 1300000], 50)],
            15: [('Release 40 engineering drawings for new orders', 'NUMBER', 'UP', 0, 40, [8, 15, 19], 60),
                 ('Introduce the standard panel design', 'MILESTONE', 'UP', 0, 100, [20, 25, 30], 40)],
            16: [('Release 30 drawings without revision', 'NUMBER', 'UP', 0, 30, [4, 7, 9], 60), ('Learn PLC programming basics', 'MILESTONE', 'UP', 0, 100, [10, 30, 45], 40)],
            17: [('Plant output of 1,200 panels', 'NUMBER', 'UP', 0, 1200, [210, 420, 640], 60), ('Bring rework below 2%', 'PERCENT', 'DOWN', 4.5, 2, [3.8, 3.1, 2.7], 40)],
            23: [('Customer complaints closed within 7 days', 'PERCENT', 'UP', 55, 90, [62, 71, 78], 60), ('ISO 9001 surveillance audit with no major NC', 'MILESTONE', 'UP', 0, 100, [20, 40, 70], 40)],
            25: [('Fill open positions within 45 days', 'PERCENT', 'UP', 0, 90, [50, 60, 70], 50), ('Run the POSH & safety training for all', 'MILESTONE', 'UP', 0, 100, [20, 45, 60], 50)],
            26: [('Move servers to the cloud', 'MILESTONE', 'UP', 0, 100, [20, 50, 65], 60), ('IT tickets closed within 1 day', 'PERCENT', 'UP', 60, 90, [72, 80, 84], 40)],
            32: [('Inside-sales pipeline of ₹3 crore', 'CURRENCY', 'UP', 0, 30000000, [6000000, 11000000, 15000000], 100)],
        }
        months = [date(2026, 6, 28), date(2026, 7, 30), date(2026, 9, 1)]
        for n, rows in manual.items():
            e = self.emp[n]
            for title, metric, direction, s0, tgt, vals, w in rows:
                g = goal(employee=e, title=title, kind='KRA', metric=metric, direction=direction, start_value=D(s0), target_value=D(tgt),
                         current_value=D(vals[-1]), weight=w)
                for when, v in zip(months, vals):
                    ci = m.GoalCheckIn.objects.create(tenant=t, goal=g, value=D(v), progress=performance.progress_of(g, v),
                                                      confidence=R.choice(['ON_TRACK', 'ON_TRACK', 'AT_RISK']),
                                                      comment=R.choice(['Good progress this month.', 'Slight delay due to customer dependency.',
                                                                        'Back on track after the audit.', 'Need support from purchase.']),
                                                      created_by=e.user or self.hr)
                    m.GoalCheckIn.objects.filter(id=ci.id).update(created_at=timezone.make_aware(datetime.combine(when, time(17, 0))))
                g.last_checkin_at = timezone.make_aware(datetime.combine(months[-1], time(17, 0)))
                g.save(update_fields=['last_checkin_at'])
        for n in (6, 7, 8, 10, 24):
            e = self.emp[n]
            goal(employee=e, title='Complete 2 training courses', kind='DEVELOPMENT', category='LEARNING', metric='NUMBER', target_value=D(2),
                 current_value=D(R.choice([0, 1, 1, 2])), weight=0)
        performance.refresh_auto_goals(tenant=t)
        for g in G.objects.filter(tenant=t, source='ROLLUP'):
            performance.refresh_goal(g)
        performance.launch_cycle(cyc, self.hr)
        for a in m.Appraisal.objects.filter(cycle=cyc).select_related('employee'):
            n = int(a.employee.employee_code[-4:])
            if n in (6, 7, 8, 10, 11, 24, 15, 16, 21):
                performance.submit_self(a, {'summary': 'I met most of my targets and helped the team on key accounts.',
                                            'rating': R.choice([3, 3.5, 4]), 'competencies': {str(c.id): R.choice([3, 4]) for c in comps}, 'submit': True},
                                        a.employee.user or self.hr)
            if n in (7, 10, 15, 16, 21):
                performance.submit_manager(a, {'manager_summary': 'Strong half year; keep the momentum.' if n in (7, 10) else 'On track overall.',
                                               'competencies': {str(c.id): {'manager': R.choice([3, 4, 4, 5] if n in (7, 10) else [3, 3, 4])} for c in comps},
                                               'potential': 'HIGH' if n in (7, 10) else 'MEDIUM', 'strengths': 'Customer handling, ownership',
                                               'improvements': 'Documentation discipline', 'submit': True}, self.hr)
        for a in m.Appraisal.objects.filter(cycle=cyc, status='NOT_STARTED'):
            a.status = 'SELF_REVIEW'
            a.save(update_fields=['status'])
        # kudos & feedback
        kudos = [(4, 7, 'CUSTOMER_HERO', 'Closed the Indus Water Works order after three months of follow-up — brilliant!'),
                 (5, 10, 'PROBLEM_SOLVER', 'Saved the Talegaon start-up by re-wiring the analyser panel overnight.'),
                 (10, 12, 'TEAM_PLAYER', 'Imran stayed back to finish the loop checks with me. Thank you!'),
                 (14, 16, 'GO_GETTER', 'Aditi delivered the panel GA drawings two days early.'),
                 (2, 25, 'TEAM_PLAYER', 'Pooja organised the safety week flawlessly.'),
                 (3, 24, 'PROBLEM_SOLVER', 'Found the duplicate vendor payment before it went out.'),
                 (17, 18, 'SAFETY_STAR', 'Spotted the loose earthing on line 2 and stopped the machine.'),
                 (7, 6, 'MENTOR', 'Thanks for helping me with the Chakan account handover.')]
        for giver, rec, badge, msg in kudos:
            fb = m.Feedback.objects.create(tenant=t, kind='KUDOS', giver=self.emp[giver], receiver=self.emp[rec], badge=badge, message=msg,
                                           submitted_at=timezone.now())
            m.Feedback.objects.filter(id=fb.id).update(created_at=timezone.now() - timedelta(days=R.randint(1, 40)))
        for giver in (6, 9, 4):
            m.Feedback.objects.create(tenant=t, kind='REVIEW_360', giver=self.emp[giver], receiver=self.emp[7], cycle=cyc,
                                      relation='MANAGER' if giver == 4 else 'PEER', status='SUBMITTED', submitted_at=timezone.now(),
                                      ratings={str(c.id): R.choice([4, 5]) for c in comps}, message='Very dependable with key customers.', is_private=True,
                                      requested_by=self.users[4])
        m.Feedback.objects.create(tenant=t, kind='REVIEW_360', giver=self.emp[6], receiver=self.emp[8], cycle=cyc, relation='PEER',
                                  status='REQUESTED', requested_by=self.users[4])
        for emp_n, mgr_n, back, agenda, mood in ((7, 4, 9, 'Q3 pipeline review; Indus order follow-up', 4), (8, 4, 12, 'Targets are behind — plan for Thane & Bhiwandi', 2),
                                                 (10, 5, 6, 'Talegaon commissioning; certification plan', 5), (24, 3, 15, 'GST reconciliation backlog', 3)):
            m.OneOnOne.objects.create(tenant=t, manager=self.emp[mgr_n], employee=self.emp[emp_n], date=self.t0 - timedelta(days=back), agenda=agenda,
                                      notes='Discussed progress and blockers.', mood=mood,
                                      action_items=[{'text': 'Share revised account plan', 'owner': 'employee', 'done': False},
                                                    {'text': 'Arrange joint visit to top 3 accounts', 'owner': 'manager', 'done': back > 10}])
        m.ImprovementPlan.objects.create(tenant=t, employee=self.emp[19], reviewer=self.emp[17], start_date=self.t0 - timedelta(days=20),
                                         end_date=self.t0 + timedelta(days=40), reason='Repeated quality rejections on line 2 and late arrivals.',
                                         objectives=[{'text': 'Rework below 2% on own jobs', 'measure': 'QC report', 'done': False},
                                                     {'text': 'No late arrivals for 30 days', 'measure': 'Attendance', 'done': False}],
                                         created_by=self.hr)

    def _misc(self):
        t = self.tenant
        assets = [('LAP-0101', 'Dell Latitude 5440', 'LAPTOP', 72000, 3), ('LAP-0102', 'Dell Latitude 5440', 'LAPTOP', 72000, 24),
                  ('LAP-0103', 'HP ProBook 450', 'LAPTOP', 64000, 15), ('LAP-0104', 'HP ProBook 450', 'LAPTOP', 64000, 16),
                  ('LAP-0105', 'Lenovo ThinkPad E14', 'LAPTOP', 68000, 27), ('LAP-0106', 'Lenovo ThinkPad E14', 'LAPTOP', 68000, None),
                  ('PHN-0201', 'Samsung Galaxy M35', 'PHONE', 18000, 6), ('PHN-0202', 'Samsung Galaxy M35', 'PHONE', 18000, 7),
                  ('PHN-0203', 'Samsung Galaxy M35', 'PHONE', 18000, 8), ('PHN-0204', 'Redmi Note 13', 'PHONE', 16000, 10),
                  ('PHN-0205', 'Redmi Note 13', 'PHONE', 16000, 11), ('VEH-0301', 'Mahindra Bolero (MH12 AB 4521)', 'VEHICLE', 950000, 10),
                  ('TLK-0401', 'Calibration tool kit (Fluke 754)', 'TOOLKIT', 310000, 10), ('TLK-0402', 'Calibration tool kit (Fluke 754)', 'TOOLKIT', 310000, 11)]
        for code, name, kind, cost, who in assets:
            e = self.emp.get(who) if who else None
            m.Asset.objects.create(tenant=t, asset_code=code, name=name, kind=kind, cost=D(cost), purchase_date=date(2025, R.randint(1, 12), 10),
                                   serial_number=f'SN{R.randint(100000, 999999)}', status='ASSIGNED' if e else 'IN_STOCK', assigned_to=e,
                                   assigned_on=date(2025, 6, 1) if e else None,
                                   history=[{'action': 'assigned', 'employee': e.full_name, 'date': '2025-06-01', 'by': 'Sunita Rao'}] if e else [])
        m.TaxDeclaration.objects.create(tenant=t, employee=self.emp[7], fy_start=2026, regime='OLD', status='SUBMITTED',
                                        items={'RENT_MONTHLY': '25000', 'METRO': '0', '80C': '150000', '80D_SELF': '25000', '80D_PARENTS': '30000'})
        m.TaxDeclaration.objects.create(tenant=t, employee=self.emp[3], fy_start=2026, regime='OLD', status='VERIFIED', verified_by=self.payroll_user,
                                        items={'80C': '120000', '24B': '200000', '80D_SELF': '25000'})
        m.TaxDeclaration.objects.create(tenant=t, employee=self.emp[4], fy_start=2026, regime='NEW', status='SUBMITTED', items={'OTHER_INCOME': '40000'})
        # October payroll is waiting to be calculated
        m.PayrollRun.objects.get_or_create(tenant=t, year=self.t0.year, month=self.t0.month)


D0 = Decimal('0')
