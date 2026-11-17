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
from apps.hr.common import D, today
from apps.tenants.models import Tenant

PASSWORD_DEFAULT = 'Demo@12345'


class Command(BaseCommand):
    help = 'Create 6 realistic dummy employees and operational HR data for testing.'

    def add_arguments(self, parser):
        parser.add_argument('--tenant', default='demoerp', help='Subdomain of the company (default: demoerp)')
        parser.add_argument('--reset', action='store_true', help='Remove existing 6 dummy accounts and recreate them')

    def handle(self, *args, **options):
        subdomain = options['tenant']
        reset = options['reset']

        tenant = Tenant.objects.filter(subdomain=subdomain).first()
        if not tenant:
            raise CommandError(f'Tenant with subdomain "{subdomain}" not found.')

        self.stdout.write(f'Target Company: {tenant.company_name} ({tenant.subdomain})')

        target_usernames = ['hr.pooja', 'payroll.anil', 'mgr.vikram', 'emp.priya', 'rep.rahul', 'emp.sneha']
        target_codes = ['EMP101', 'EMP102', 'EMP103', 'EMP104', 'EMP105', 'EMP106']

        if reset:
            self.stdout.write('Reset requested. Removing previous dummy data...')
            with transaction.atomic():
                dummy_emps = m.Employee.objects.filter(tenant=tenant, employee_code__in=target_codes)
                # Remove dependencies
                m.Separation.objects.filter(tenant=tenant, employee__in=dummy_emps).delete()
                m.LeaveRequest.objects.filter(tenant=tenant, employee__in=dummy_emps).delete()
                m.LeaveLedger.objects.filter(tenant=tenant, employee__in=dummy_emps).delete()
                m.AttendancePunch.objects.filter(tenant=tenant, employee__in=dummy_emps).delete()
                m.Attendance.objects.filter(tenant=tenant, employee__in=dummy_emps).delete()
                m.Goal.objects.filter(tenant=tenant, employee__in=dummy_emps).delete()
                m.OneOnOne.objects.filter(tenant=tenant, employee__in=dummy_emps).delete()
                m.OneOnOne.objects.filter(tenant=tenant, manager__in=dummy_emps).delete()
                m.EmployeeSalary.objects.filter(tenant=tenant, employee__in=dummy_emps).delete()
                m.ChecklistTask.objects.filter(tenant=tenant, employee__in=dummy_emps).delete()
                m.EmploymentEvent.objects.filter(tenant=tenant, employee__in=dummy_emps).delete()
                dummy_emps.delete()

                # Clean up users & TenantUsers
                for u in User.objects.filter(username__in=target_usernames):
                    TenantUser.objects.filter(user=u, tenant=tenant).delete()
                    m.HrAccess.objects.filter(user=u, tenant=tenant).delete()
                    u.delete()
            self.stdout.write(self.style.SUCCESS('Previous dummy users cleaned up.'))

        # Check if already created
        if m.Employee.objects.filter(tenant=tenant, employee_code='EMP101').exists():
            self.stdout.write(self.style.WARNING(
                'Dummy accounts already exist. Run with --reset if you want to rebuild them fresh.'
            ))
            return

        with transaction.atomic():
            # Org structures
            depts = {d.name: d for d in m.Department.objects.filter(tenant=tenant)}
            desigs = {d.name: d for d in m.Designation.objects.filter(tenant=tenant)}
            grades = {g.code: g for g in m.Grade.objects.filter(tenant=tenant)}
            shifts = {s.code: s for s in m.Shift.objects.filter(tenant=tenant)}
            loc = m.WorkLocation.objects.filter(tenant=tenant).first()
            if not loc:
                loc = m.WorkLocation.objects.create(
                    tenant=tenant, name='Pune HQ', code='HQ-PUN', address='Cyber City, Magarpatta',
                    city='Pune', state='MH', latitude=Decimal('18.51957'), longitude=Decimal('73.93015'), radius_m=200
                )

            std_structure = m.SalaryStructure.objects.filter(tenant=tenant, is_default=True).first()
            field_structure = m.SalaryStructure.objects.filter(tenant=tenant, is_default=False).first() or std_structure
            gen_shift = shifts.get('GEN') or m.Shift.objects.filter(tenant=tenant).first()

            # Personas definition:
            # (code, first, last, gender, dob, doj, dept_name, desig_name, grade_code, mode, ctc, username, erp_role, hr_role, is_probation)
            PERSONAS = [
                ('EMP101', 'Pooja', 'Sharma', 'F', '1988-06-12', '2021-03-01', 'HR & Admin', 'Head of Department', 'G2', 'OFFICE', 1800000, 'hr.pooja', 'manager', 'HR_ADMIN', False),
                ('EMP102', 'Anil', 'Joshi', 'M', '1985-11-20', '2020-08-15', 'Finance & Accounts', 'Manager', 'G3', 'OFFICE', 1400000, 'payroll.anil', 'employee', 'PAYROLL', False),
                ('EMP103', 'Vikram', 'Malhotra', 'M', '1982-04-10', '2019-05-02', 'Sales & Marketing', 'General Manager', 'G2', 'OFFICE', 2400000, 'mgr.vikram', 'manager', 'EMPLOYEE', False),
                ('EMP104', 'Priya', 'Nair', 'F', '1995-09-18', '2022-07-11', 'Sales & Marketing', 'Sales Executive', 'G4', 'OFFICE', 750000, 'emp.priya', 'employee', 'EMPLOYEE', False),
                ('EMP105', 'Rahul', 'Verma', 'M', '1996-01-25', '2023-02-01', 'Sales & Marketing', 'Sales Executive', 'G5', 'FIELD', 540000, 'rep.rahul', 'employee', 'EMPLOYEE', False),
                ('EMP106', 'Sneha', 'Patel', 'F', '1999-12-05', '2026-09-01', 'Engineering', 'Engineer', 'G5', 'OFFICE', 600000, 'emp.sneha', 'employee', 'EMPLOYEE', True),
            ]

            created_employees = {}
            created_users = {}

            t_now = today()

            for item in PERSONAS:
                code, first, last, gender, dob, doj, dept_name, desig_name, grade_code, mode, ctc, uname, erp_role, hr_role, is_prob = item

                # 1. Create Django User
                user, _ = User.objects.get_or_create(
                    username=uname,
                    defaults={
                        'first_name': first,
                        'last_name': last,
                        'email': f'{uname}@{subdomain}.com',
                        'is_active': True,
                    }
                )
                user.set_password(PASSWORD_DEFAULT)
                user.save()
                created_users[uname] = user

                # 2. Link TenantUser
                TenantUser.objects.update_or_create(
                    user=user,
                    tenant=tenant,
                    defaults={'role': erp_role, 'is_active': True}
                )

                # 3. Assign HrAccess role
                m.HrAccess.objects.update_or_create(
                    user=user,
                    tenant=tenant,
                    defaults={'role': hr_role}
                )

                # 4. Create Employee record
                doj_date = date.fromisoformat(doj)
                dob_date = date.fromisoformat(dob)
                dept_obj = depts.get(dept_name) or m.Department.objects.filter(tenant=tenant).first()
                desig_obj = desigs.get(desig_name) or m.Designation.objects.filter(tenant=tenant).first()
                grade_obj = grades.get(grade_code) or m.Grade.objects.filter(tenant=tenant).first()

                extra_data = {
                    'employment_type': 'PROBATION' if is_prob else 'PERMANENT',
                    'probation_end_date': doj_date + timedelta(days=180) if is_prob else None,
                }

                emp = m.Employee.objects.create(
                    tenant=tenant,
                    user=user,
                    employee_code=code,
                    first_name=first,
                    last_name=last,
                    gender=gender,
                    date_of_birth=dob_date,
                    date_of_joining=doj_date,
                    department=dept_obj,
                    designation=desig_obj,
                    grade=grade_obj,
                    location=loc,
                    work_mode=mode,
                    shift=gen_shift,
                    work_email=f'{first.lower()}.{last.lower()}@{subdomain}.com',
                    phone=f'98{random.randint(10000000, 99999999)}',
                    pan=f'ABC{gender}P{1000 + int(code[-3:]):04d}A',
                    aadhaar=f'{random.randint(2000, 8999)}{random.randint(10000000, 99999999)}',
                    uan=f'10{random.randint(1000000000, 9999999999)}',
                    bank_name='HDFC Bank',
                    bank_account=f'50100{random.randint(1000000, 9999999)}',
                    bank_ifsc='HDFC0000123',
                    tax_regime='NEW',
                    status='ACTIVE',
                    notice_period_days=grade_obj.notice_days if grade_obj else 30,
                    **extra_data
                )
                created_employees[code] = emp

                # 5. Salary Structure & CTC
                struct = field_structure if mode == 'FIELD' else std_structure
                payroll.set_salary(
                    emp,
                    ctc_annual=D(ctc),
                    structure=struct,
                    effective_from=doj_date,
                    reason='JOINING',
                    by_user=user,
                    note='Initial joining compensation'
                )

                # 6. Employment Event
                m.EmploymentEvent.objects.create(
                    tenant=tenant,
                    employee=emp,
                    kind='JOINED',
                    effective_date=doj_date,
                    details={'designation': desig_obj.name, 'department': dept_obj.name},
                    created_by=user
                )

            # Set reporting hierarchy:
            # Vikram (EMP103) is reporting manager for Priya (EMP104) and Rahul (EMP105)
            mgr_vikram = created_employees['EMP103']
            for code in ('EMP104', 'EMP105'):
                emp = created_employees[code]
                emp.reporting_manager = mgr_vikram
                emp.save(update_fields=['reporting_manager'])

            # 7. Credit Leave Quotas
            for code, emp in created_employees.items():
                leave.ensure_credits(emp)

            # 8. Create sample operational records for rich test experience
            hr_admin_user = created_users['hr.pooja']
            emp_priya = created_employees['EMP104']
            emp_rahul = created_employees['EMP105']

            # A) A pending Leave Request from Priya to Vikram
            cl_type = m.LeaveType.objects.filter(tenant=tenant, code='CL').first()
            if cl_type:
                leave_start = t_now + timedelta(days=3)
                leave_end = t_now + timedelta(days=4)
                m.LeaveRequest.objects.create(
                    tenant=tenant,
                    employee=emp_priya,
                    leave_type=cl_type,
                    start_date=leave_start,
                    end_date=leave_end,
                    days=Decimal('2.0'),
                    reason='Attending cousin wedding in hometown',
                    status='PENDING',
                    applied_by=emp_priya.user
                )

            # B) Attendance Punches for the past 3 days and today
            tz = timezone.get_current_timezone()
            punches = []
            for day_offset in range(3, -1, -1):
                p_date = t_now - timedelta(days=day_offset)
                # Weekends skip
                if p_date.weekday() >= 5:
                    continue

                for emp in [created_employees['EMP103'], emp_priya, created_employees['EMP106']]:
                    dt_in = timezone.make_aware(datetime.combine(p_date, time(9, 15 + random.randint(0, 15))), tz)
                    punches.append(m.AttendancePunch(
                        tenant=tenant, employee=emp, at=dt_in, kind='IN',
                        latitude=loc.latitude, longitude=loc.longitude, accuracy_m=10,
                        location=loc, geofence_ok=True, source='WEB'
                    ))
                    # If not today, add punch OUT
                    if day_offset > 0:
                        dt_out = timezone.make_aware(datetime.combine(p_date, time(18, 10 + random.randint(0, 30))), tz)
                        punches.append(m.AttendancePunch(
                            tenant=tenant, employee=emp, at=dt_out, kind='OUT',
                            latitude=loc.latitude, longitude=loc.longitude, accuracy_m=10,
                            location=loc, geofence_ok=True, source='WEB'
                        ))

                # Field punches for Rahul
                dt_in_field = timezone.make_aware(datetime.combine(p_date, time(9, 30)), tz)
                punches.append(m.AttendancePunch(
                    tenant=tenant, employee=emp_rahul, at=dt_in_field, kind='IN',
                    latitude=loc.latitude + Decimal('0.02'), longitude=loc.longitude + Decimal('0.02'),
                    accuracy_m=20, location=loc, geofence_ok=None, source='MOBILE'
                ))
                if day_offset > 0:
                    dt_out_field = timezone.make_aware(datetime.combine(p_date, time(18, 45)), tz)
                    punches.append(m.AttendancePunch(
                        tenant=tenant, employee=emp_rahul, at=dt_out_field, kind='OUT',
                        latitude=loc.latitude + Decimal('0.02'), longitude=loc.longitude + Decimal('0.02'),
                        accuracy_m=20, location=loc, geofence_ok=None, source='MOBILE'
                    ))

            m.AttendancePunch.objects.bulk_create(punches)
            attendance.rebuild(tenant, list(created_employees.values()), t_now - timedelta(days=5), t_now)

            # C) Goals for Performance Management testing
            m.Goal.objects.create(
                tenant=tenant,
                employee=emp_priya,
                title='Achieve Q4 Enterprise Sales Target',
                description='Close 5 enterprise software renewals and 2 new accounts.',
                category='BUSINESS',
                start_date=t_now - timedelta(days=30),
                due_date=t_now + timedelta(days=60),
                start_value=Decimal('0.0'),
                target_value=Decimal('100.0'),
                current_value=Decimal('65.0'),
                weight=Decimal('50.0'),
                status='ACTIVE',
                progress=Decimal('65.0'),
                health='ON_TRACK',
                approved_by=created_users['mgr.vikram'],
                created_by=emp_priya.user
            )

            # A draft/pending goal submitted by Priya to test manager approval
            m.Goal.objects.create(
                tenant=tenant,
                employee=emp_priya,
                title='Conduct 15 Product Demos for Western Region',
                description='Pipeline expansion target for high-value leads.',
                category='BUSINESS',
                start_date=t_now,
                due_date=t_now + timedelta(days=45),
                start_value=Decimal('0.0'),
                target_value=Decimal('15.0'),
                current_value=Decimal('0.0'),
                weight=Decimal('30.0'),
                status='PENDING',
                progress=Decimal('0.0'),
                health='ON_TRACK',
                created_by=emp_priya.user
            )

            # D) A 1-on-1 Meeting with private notes
            m.OneOnOne.objects.create(
                tenant=tenant,
                manager=mgr_vikram,
                employee=emp_priya,
                date=t_now - timedelta(days=2),
                agenda='Bi-weekly pipeline and customer feedback sync.',
                notes='Priya exceeded lead conversion benchmarks this month.',
                private_notes='Candidate demonstrates high leadership potential. Recommended for senior sales executive review in next cycle.',
                action_items='Follow up with lead in Mumbai by Friday.'
            )

            # E) A sample Resignation / Exit for Rahul in SUBMITTED status
            # This directly tests the Manager 'Accept' -> HR 'Approve' lifecycle!
            m.Separation.objects.create(
                tenant=tenant,
                employee=emp_rahul,
                kind='RESIGNATION',
                reason_category='HIGHER_STUDIES',
                reason='Offered a full-time executive program closer to hometown.',
                submitted_on=t_now - timedelta(days=1),
                last_working_day=t_now + timedelta(days=30),
                notice_days=30,
                status='SUBMITTED'
            )

        self.stdout.write(self.style.SUCCESS('Successfully seeded 6 dummy HR accounts and operational data!'))
