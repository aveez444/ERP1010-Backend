"""
HR tests:  venv\\Scripts\\python manage.py test apps.hr

Covers the numbers that must be right (income tax, PF/ESI/PT, CTC break-up, leave days and balances, attendance
status, payroll with loss of pay and loans), punch rules and geofence,
goal progress, and who may see / approve what.
"""
import zoneinfo
from datetime import date, datetime, time, timedelta
from decimal import Decimal

from django.contrib.auth.models import User
from django.test import Client, TestCase
from django.utils import timezone

from apps.accounts.models import TenantUser
from apps.tenants.models import Tenant

from . import attendance, leave, payroll, people, performance, statutory
from . import models as m
from .common import settings_for, today
from .setup import run_setup

IST = zoneinfo.ZoneInfo('Asia/Kolkata')
D = Decimal


class Base(TestCase):
    json = 'application/json'

    def setUp(self):
        timezone.activate(IST)
        self.t = Tenant.objects.create(company_name='Test Co', subdomain='testco')
        run_setup(self.t)
        self.s = settings_for(self.t)
        self.s.saturday_rule = 'ALL'
        self.s.save()
        self.loc = m.WorkLocation.objects.create(tenant=self.t, name='Pune office', state='MH', latitude=D('18.591300'),
                                                 longitude=D('73.738900'), radius_m=200)
        self.shift = m.Shift.objects.get(tenant=self.t, code='GEN')
        self.hr_user = self._user('hr', 'manager')
        m.HrAccess.objects.create(tenant=self.t, user=self.hr_user, role='HR_ADMIN')
        self.boss = self._emp('Boss', user=self._user('boss'))
        self.emp = self._emp('Asha', manager=self.boss, user=self._user('asha'), gender='F')
        self.rep = self._emp('Ravi', manager=self.boss, user=self._user('ravi'), work_mode='FIELD')
        self.other = self._emp('Omar', user=self._user('omar'))

    def _user(self, name, role='employee'):
        u = User.objects.create_user(name, password='Pass@12345')
        TenantUser.objects.create(user=u, tenant=self.t, role=role)
        return u

    def _emp(self, first, manager=None, user=None, work_mode='OFFICE', gender='M', doj=date(2024, 1, 1)):
        return people.create_employee(self.t, {'first_name': first, 'date_of_joining': doj, 'location': self.loc, 'shift': self.shift,
                                               'reporting_manager': manager, 'work_mode': work_mode, 'gender': gender,
                                               'employment_type': 'PERMANENT'}, None, checklist=False) if user is None else \
            self._link(people.create_employee(self.t, {'first_name': first, 'date_of_joining': doj, 'location': self.loc, 'shift': self.shift,
                                                       'reporting_manager': manager, 'work_mode': work_mode, 'gender': gender,
                                                       'employment_type': 'PERMANENT'}, None, checklist=False), user)

    def _workday(self, d):
        return d.weekday() < 5 and not m.Holiday.objects.filter(tenant=self.t, date=d).exists()

    def _link(self, e, u):
        e.user = u
        e.save(update_fields=['user'])
        return e

    def api(self, user):
        c = Client()
        r = c.post('/api/accounts/login/', {'company_code': 'testco', 'username': user, 'password': 'Pass@12345'}, content_type='application/json')
        tok = r.json()
        c.defaults['HTTP_AUTHORIZATION'] = f"Bearer {tok['access']}"
        c.defaults['HTTP_X_TENANT_ID'] = tok['tenant_id']
        return c


class StatutoryTests(TestCase):
    def test_new_regime_rebate_and_marginal_relief(self):
        self.assertEqual(statutory.income_tax(1200000, 'NEW')['total'], 0)
        t = statutory.income_tax(1250000, 'NEW')          # slab tax 67,500 → limited to the 50,000 above ₹12 L, + 4% cess
        self.assertEqual(t['total'], 52000)

    def test_new_regime_high_income_with_surcharge(self):
        t = statutory.income_tax(7064160, 'NEW')
        self.assertEqual(t['surcharge_rate'], 10)
        self.assertEqual(t['total'], 1943940)

    def test_old_regime(self):
        self.assertEqual(statutory.income_tax(1000000, 'OLD')['total'], 117000)
        self.assertEqual(statutory.income_tax(500000, 'OLD')['total'], 0)          # 87A rebate
        self.assertEqual(statutory.income_tax(400000, 'OLD', age=62)['total'], 0)  # senior slab

    def test_professional_tax(self):
        self.assertEqual(statutory.professional_tax('MH', 9000, 5), 175)
        self.assertEqual(statutory.professional_tax('MH', 12000, 5), 200)
        self.assertEqual(statutory.professional_tax('MH', 12000, 2), 300)
        self.assertEqual(statutory.professional_tax('MH', 20000, 5, 'F'), 0)
        self.assertEqual(statutory.professional_tax('KA', 30000, 6), 200)
        self.assertEqual(statutory.professional_tax('DL', 90000, 6), 0)

    def test_hra_exemption(self):
        # least of HRA 2.4 L, rent 3 L − 10% of basic 6 L = 2.4 L, 40% of basic = 2.4 L
        self.assertEqual(statutory.hra_exemption(240000, 600000, 300000, False), 240000)
        self.assertEqual(statutory.hra_exemption(240000, 600000, 0, False), 0)


class SalaryTests(Base):
    def test_breakup_adds_up_to_ctc(self):
        st = m.SalaryStructure.objects.get(tenant=self.t, is_default=True)
        lines, gross, warns = payroll.build_breakup(st, D(600000), self.s)
        total = sum(D(x['monthly']) for x in lines)
        self.assertEqual(total, D(50000))
        by = {x['code']: D(x['monthly']) for x in lines}
        self.assertEqual(by['BASIC'], D(25000))
        self.assertEqual(by['HRA'], D(10000))
        self.assertEqual(by['PF_ER'], D(1800))           # 12% of the ₹15,000 ceiling
        self.assertNotIn('ESI_ER', by)                    # gross above ₹21,000
        self.assertEqual(gross, D(48200))

    def test_low_salary_gets_esi(self):
        st = m.SalaryStructure.objects.get(tenant=self.t, is_default=True)
        lines, gross, _ = payroll.build_breakup(st, D(240000), self.s)
        by = {x['code']: D(x['monthly']) for x in lines}
        self.assertIn('ESI_ER', by)
        self.assertLessEqual(gross, D(21000))
        self.assertEqual(sum(by.values()), D(20000))


class LeaveTests(Base):
    def test_count_days_skips_week_offs_and_holidays(self):
        cl = m.LeaveType.objects.get(tenant=self.t, code='CL')
        m.Holiday.objects.create(tenant=self.t, date=date(2026, 10, 2), name='Gandhi Jayanti')
        # Mon 28 Sep – Mon 5 Oct 2026: Sat/Sun off, Fri 2 Oct holiday → 5 working days
        self.assertEqual(leave.count_days(self.emp, cl, date(2026, 9, 28), date(2026, 10, 5)), D(5))
        self.assertEqual(leave.count_days(self.emp, cl, date(2026, 9, 29), date(2026, 9, 29), 'FIRST'), D('0.5'))
        ml = m.LeaveType.objects.get(tenant=self.t, code='ML')
        self.assertEqual(leave.count_days(self.emp, ml, date(2026, 9, 28), date(2026, 10, 5)), D(8))   # sandwich

    def test_apply_approve_cancel_and_balance(self):
        cl = m.LeaveType.objects.get(tenant=self.t, code='CL')
        start = today() + timedelta(days=14)
        while not self._workday(start):    # weekends and company holidays (e.g. Diwali) need no leave
            start += timedelta(days=1)
        before = next(b for b in leave.balances(self.emp)['types'] if b['code'] == 'CL')
        req = leave.apply(self.emp, leave_type=cl, start=start, end=start, reason='x', by_user=self.emp.user)
        mid = next(b for b in leave.balances(self.emp)['types'] if b['code'] == 'CL')
        self.assertEqual(mid['pending'], D(1))
        self.assertEqual(mid['available'], before['available'] - 1)
        with self.assertRaises(leave.LeaveError):
            leave.apply(self.emp, leave_type=cl, start=start, end=start, reason='again', by_user=self.emp.user)
        leave.decide(req, True, self.boss.user)
        after = next(b for b in leave.balances(self.emp)['types'] if b['code'] == 'CL')
        self.assertEqual(after['taken'], D(1))
        leave.cancel(req, self.emp.user)
        back = next(b for b in leave.balances(self.emp)['types'] if b['code'] == 'CL')
        self.assertEqual(back['balance'], before['balance'])

    def test_not_enough_balance(self):
        cl = m.LeaveType.objects.get(tenant=self.t, code='CL')
        start = today() + timedelta(days=30)
        with self.assertRaises(leave.LeaveError):
            leave.apply(self.emp, leave_type=cl, start=start, end=start + timedelta(days=40), reason='long', by_user=self.emp.user)

    def test_gender_specific_leave(self):
        ml = m.LeaveType.objects.get(tenant=self.t, code='ML')
        self.assertFalse(leave.applicable(ml, self.boss))
        self.assertTrue(leave.applicable(ml, self.emp))


class AttendanceTests(Base):
    def test_office_punch_needs_geofence(self):
        with self.assertRaises(attendance.PunchError):
            attendance.punch(self.emp, kind='IN', lat='18.70', lng='73.90', accuracy=20)     # ~20 km away
        with self.assertRaises(attendance.PunchError):
            attendance.punch(self.emp, kind='IN')                                           # no GPS
        p = attendance.punch(self.emp, kind='IN', lat='18.5914', lng='73.7390', accuracy=15)
        self.assertTrue(p.geofence_ok)

    def test_punch_rules(self):
        far = dict(lat='18.70', lng='73.90', accuracy=20)          # ~20 km from the office
        self.emp.punch_rule = 'ANYWHERE'                            # office employee allowed to punch from anywhere
        self.emp.save()
        p = attendance.punch(self.emp, kind='IN', **far)
        self.assertFalse(p.geofence_ok)                             # still recorded as outside the office
        self.rep.punch_rule = 'OFFICE'                              # field employee who must now punch at the office
        self.rep.save()
        with self.assertRaises(attendance.PunchError):
            attendance.punch(self.rep, kind='IN', **far)
        self.other.punch_rule = 'DISABLED'                          # biometric / HR only
        self.other.save()
        with self.assertRaises(attendance.PunchError):
            attendance.punch(self.other, kind='IN', lat='18.5914', lng='73.7390', accuracy=15)
        attendance.punch(self.other, kind='IN', source='MANUAL')    # HR can still mark it
        self.assertEqual(attendance.punch_policy(self.boss), 'OFFICE')   # follow work mode: office + company geofence

    def test_bulk_punch_rule_change(self):
        url = '/api/hr/employees/punch-rule/'
        body = {'employees': [self.emp.id, self.rep.id], 'rule': 'ANYWHERE'}
        self.assertEqual(self.api('asha').post(url, body, content_type='application/json').status_code, 403)
        r = self.api('hr').post(url, body, content_type='application/json')
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json()['updated'], 2)
        self.assertEqual(set(m.Employee.objects.filter(punch_rule='ANYWHERE').values_list('id', flat=True)), {self.emp.id, self.rep.id})
        self.assertEqual(self.api('hr').post(url, {'employees': [self.emp.id], 'rule': 'NOPE'}, content_type='application/json').status_code, 400)

    def test_field_staff_punch_anywhere_is_on_duty(self):
        d = today() - timedelta(days=1)
        tin = timezone.make_aware(datetime.combine(d, time(9, 10)), IST)
        attendance.punch(self.rep, kind='IN', lat='19.10', lng='72.87', accuracy=20, at=tin)
        attendance.punch(self.rep, kind='OUT', lat='19.10', lng='72.87', accuracy=20, at=tin + timedelta(hours=9))
        a = m.Attendance.objects.get(employee=self.rep, date=d)
        if d.weekday() < 5:
            self.assertEqual(a.status, 'OD')
            self.assertEqual(a.paid_fraction, D(1))

    def test_missing_out_punch_is_absent_with_out_matching_in(self):
        d = today() - timedelta(days=1)
        while not self._workday(d):
            d -= timedelta(days=1)
        attendance.punch(self.emp, kind='IN', lat='18.5913', lng='73.7389', accuracy=10, at=timezone.make_aware(datetime.combine(d, time(9, 20)), IST))
        att = m.Attendance.objects.get(employee=self.emp, date=d)
        self.assertEqual(att.status, 'A')
        self.assertEqual(att.last_out, att.first_in)
        attendance.rebuild(self.t, [self.other], d, d)
        self.assertEqual(m.Attendance.objects.get(employee=self.other, date=d).status, 'A')

    def test_late_mark(self):
        d = today() - timedelta(days=1)
        while not self._workday(d):
            d -= timedelta(days=1)
        tin = timezone.make_aware(datetime.combine(d, time(10, 5)), IST)
        attendance.punch(self.emp, kind='IN', lat='18.5913', lng='73.7389', accuracy=10, at=tin)
        attendance.punch(self.emp, kind='OUT', lat='18.5913', lng='73.7389', accuracy=10, at=tin + timedelta(hours=8, minutes=40))
        a = m.Attendance.objects.get(employee=self.emp, date=d)
        self.assertEqual(a.late_minutes, 35)
        self.assertEqual(a.status, 'P')


class PayrollTests(Base):
    def test_run_with_loss_of_pay_and_loan(self):
        st = m.SalaryStructure.objects.get(tenant=self.t, is_default=True)
        payroll.set_salary(self.emp, ctc_annual=D(600000), structure=st, effective_from=date(2024, 1, 1), by_user=self.hr_user)
        y, mo = 2026, 8
        start, end = date(y, mo, 1), date(y, mo, 31)
        for d in (start + timedelta(days=i) for i in range(31)):
            if d.weekday() < 5:
                attendance.set_manual(self.emp, d, 'P', self.hr_user)
        absent = date(2026, 8, 12)
        attendance.set_manual(self.emp, absent, 'A', self.hr_user)
        m.Loan.objects.create(tenant=self.t, employee=self.emp, amount=D(10000), emi=D(2500), start_year=2026, start_month=8,
                              balance=D(10000), status='ACTIVE')
        run = m.PayrollRun.objects.create(tenant=self.t, year=y, month=mo)
        payroll.calculate_run(run, self.hr_user)
        p = run.payslips.get(employee=self.emp)
        self.assertEqual(p.lop_days, D(1))
        self.assertEqual(p.days_in_period, D(31))
        basic = next(D(e['amount']) for e in p.earnings if e['code'] == 'BASIC')
        self.assertEqual(basic, D(round(25000 * 30 / 31)))
        codes = {d_['code']: D(d_['amount']) for d_ in p.deductions}
        self.assertEqual(codes['PF_EE'], D(1800))
        self.assertEqual(codes['PT'], D(200))
        self.assertEqual(codes['LOAN'], D(2500))
        self.assertEqual(p.net_pay, p.gross - p.total_deductions)
        payroll.approve_run(run, self.boss.user)
        loan = m.Loan.objects.get(employee=self.emp)
        self.assertEqual(loan.balance, D(7500))
        self.assertTrue(m.Attendance.objects.filter(employee=self.emp, date=absent, is_locked=True).exists())
        acc = payroll.accounting_summary(run)
        self.assertEqual(D(acc['total_debit']), D(acc['total_credit']))
        payroll.reopen_run(run, self.boss.user)
        self.assertEqual(m.Loan.objects.get(employee=self.emp).balance, D(10000))

    def test_settlement_includes_encashment_and_recoveries(self):
        st = m.SalaryStructure.objects.get(tenant=self.t, is_default=True)
        e = self._emp('Old', doj=date(2018, 4, 1))
        payroll.set_salary(e, ctc_annual=D(600000), structure=st, effective_from=date(2018, 4, 1))
        m.Asset.objects.create(tenant=self.t, asset_code='L1', name='Laptop', cost=D(50000), status='ASSIGNED', assigned_to=e)
        lines = payroll.compute_settlement(e, today())
        labels = ' '.join(x['label'] for x in lines)
        self.assertIn('Gratuity', labels)
        self.assertIn('Asset not returned', labels)
        grat = next(x for x in lines if x['label'].startswith('Gratuity ('))
        self.assertGreater(D(grat['amount']), 0)


class PerformanceTests(Base):
    def test_progress_directions(self):
        g = m.Goal(metric='NUMBER', direction='UP', start_value=0, target_value=200, current_value=50)
        self.assertEqual(performance.progress_of(g), D('25.00'))
        g = m.Goal(metric='NUMBER', direction='DOWN', start_value=78, target_value=60, current_value=69)
        self.assertEqual(performance.progress_of(g), D('50.00'))
        g = m.Goal(metric='MILESTONE', current_value=130)
        self.assertEqual(performance.progress_of(g), D(100))

    def test_rating_bands(self):
        self.assertEqual(performance.score_to_rating(D(112)), D(5))
        self.assertEqual(performance.score_to_rating(D(80)), D(3))
        self.assertEqual(performance.score_to_rating(D(10)), D(1))


class AccessTests(Base):
    def test_who_sees_whom(self):
        boss, asha, hr_ = self.api('boss'), self.api('asha'), self.api('hr')
        ids = lambda c: {e['id'] for e in c.get('/api/hr/employees/').json()}
        self.assertEqual(ids(asha), {self.emp.id})
        self.assertEqual(ids(boss), {self.boss.id, self.emp.id, self.rep.id})
        self.assertTrue({self.other.id, self.emp.id}.issubset(ids(hr_)))
        self.assertEqual(asha.get(f'/api/hr/employees/{self.other.id}/').status_code, 404)
        self.assertEqual(asha.get('/api/hr/dashboard/').status_code, 403)
        self.assertEqual(boss.get('/api/hr/dashboard/').status_code, 200)
        self.assertEqual(asha.get('/api/hr/payroll/runs/').status_code, 403)

    def test_cannot_approve_own_leave_but_manager_can(self):
        cl = m.LeaveType.objects.get(tenant=self.t, code='CL')
        start = today() + timedelta(days=10)
        while not self._workday(start):    # weekends and company holidays (e.g. Diwali) need no leave
            start += timedelta(days=1)
        req = leave.apply(self.boss, leave_type=cl, start=start, end=start, by_user=self.boss.user)
        self.assertEqual(self.api('boss').post(f'/api/hr/leave/requests/{req.id}/decide/', {'approve': True}, content_type='application/json').status_code, 403)
        req2 = leave.apply(self.emp, leave_type=cl, start=start, end=start, by_user=self.emp.user)
        r = self.api('boss').post(f'/api/hr/leave/requests/{req2.id}/decide/', {'approve': True}, content_type='application/json')
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json()['status'], 'APPROVED')

    def test_sensitive_fields_masked(self):
        self.emp.pan = 'ABCDE1234F'
        self.emp.save()
        data = self.api('boss').get(f'/api/hr/employees/{self.emp.id}/').json()
        self.assertTrue(data['pan'].endswith('234F'))
        self.assertTrue(data['pan'].startswith('•'))
        own = self.api('asha').get(f'/api/hr/employees/{self.emp.id}/').json()
        self.assertEqual(own['pan'], 'ABCDE1234F')

    def test_other_company_cannot_be_used(self):
        t2 = Tenant.objects.create(company_name='Other', subdomain='other')
        c = self.api('asha')
        c.defaults['HTTP_X_TENANT_ID'] = str(t2.id)
        self.assertEqual(c.get('/api/hr/me/').status_code, 403)

    def test_main_endpoints_respond(self):
        c = self.api('hr')
        for url in ('me/', 'dashboard/', 'home/', 'lookups/', 'org-chart/', 'attendance/register/', 'leave/calendar/', 'payroll/runs/',
                    'performance/goals/', 'exits/', 'onboarding/', 'reports/headcount/', 'settings/'):
            self.assertEqual(c.get(f'/api/hr/{url}').status_code, 200, url)

    def test_v2_modules_are_not_exposed(self):
        # HR V1: field force, expenses, talent (recruitment / learning / skills), announcements and letters come later
        c = self.api('hr')
        for url in ('field/live/', 'field/day/', 'expenses/', 'recruit/candidates/', 'learning/courses/', 'skills/',
                    'announcements/', 'letters/', 'letter-templates/'):
            self.assertEqual(c.get(f'/api/hr/{url}').status_code, 404, url)
        home = c.get('/api/hr/home/').json()
        self.assertNotIn('announcements', home)
        self.assertNotIn('expenses', home['approvals'])
        sources = [x[0] for x in c.get('/api/hr/lookups/').json()['choices']['goal_source']]
        self.assertNotIn('FIELD_ORDERS', sources)


class ErpLoginLinkTests(Base):
    """In the ERP, logins exist before HR: list them, make employee records for them, and let HR staff set up their own."""

    def test_hr_lists_logins_and_creates_records_for_unlinked_ones(self):
        loose = self._user('neha.sales')
        loose.first_name, loose.last_name, loose.email = 'Neha', 'Shah', 'neha@testco.example'
        loose.save()
        c = self.api('hr')
        rows = {r['username']: r for r in c.get('/api/hr/logins/').json()}
        self.assertIsNone(rows['neha.sales']['employee'])
        self.assertEqual(rows['asha']['employee']['id'], self.emp.id)
        r = c.post('/api/hr/logins/', {}, content_type='application/json')
        self.assertEqual(r.status_code, 200, r.content)
        e = m.Employee.objects.get(tenant=self.t, user=loose)
        self.assertEqual((e.first_name, e.last_name, e.work_email), ('Neha', 'Shah', 'neha@testco.example'))
        # the HR login itself had no record either; running again creates nothing new
        self.assertEqual(c.post('/api/hr/logins/', {}, content_type='application/json').json()['created'], 0)

    def test_employees_cannot_list_or_create(self):
        c = self.api('asha')
        self.assertEqual(c.get('/api/hr/logins/').status_code, 403)
        self.assertEqual(c.post('/api/hr/logins/', {}, content_type='application/json').status_code, 403)

    def test_hr_admin_links_self_to_an_existing_employee(self):
        c = self.api('hr')
        nolog = self._emp('Sunita')
        r = c.post('/api/hr/me/setup/', {'employee': nolog.id}, content_type='application/json')
        self.assertEqual(r.status_code, 200, r.content)
        nolog.refresh_from_db()
        self.assertEqual(nolog.user, self.hr_user)
        self.assertEqual(c.get('/api/hr/me/').json()['employee']['id'], nolog.id)
        # already linked now
        self.assertEqual(c.post('/api/hr/me/setup/', {'employee': nolog.id}, content_type='application/json').status_code, 400)

    def test_hr_admin_creates_own_record_and_cannot_take_a_linked_one(self):
        c = self.api('hr')
        self.assertEqual(c.post('/api/hr/me/setup/', {'employee': self.emp.id}, content_type='application/json').status_code, 400)
        r = c.post('/api/hr/me/setup/', {'create': {'first_name': 'Hema', 'last_name': 'Rao', 'date_of_joining': '2025-04-01'}},
                   content_type='application/json')
        self.assertEqual(r.status_code, 200, r.content)
        e = m.Employee.objects.get(user=self.hr_user)
        self.assertEqual((e.first_name, str(e.date_of_joining)), ('Hema', '2025-04-01'))

    def test_employee_without_record_is_told_to_ask_hr(self):
        self._user('loose')
        r = self.api('loose').post('/api/hr/me/setup/', {'create': {'first_name': 'X', 'date_of_joining': '2025-01-01'}},
                                   content_type='application/json')
        self.assertEqual(r.status_code, 403)



class SafetyTests(Base):
    """The clean-up of 29 Oct 2026: HR stays inside /api/hr/, and HR rights cannot reach logins they should not."""

    def _exec(self):
        u = self._user('exec')                                   # an ERP employee working as HR executive
        m.HrAccess.objects.create(tenant=self.t, user=u, role='HR_EXEC')
        return self.api('exec')

    def test_first_manager_becomes_hr_admin_the_next_one_does_not(self):
        t2 = Tenant.objects.create(company_name='New Co', subdomain='newco')
        for name in ('first.mgr', 'second.mgr'):
            TenantUser.objects.create(user=User.objects.create_user(name, password='Pass@12345'), tenant=t2, role='manager')
        roles = []
        for name in ('first.mgr', 'second.mgr'):
            c = Client()
            tok = c.post('/api/accounts/login/', {'company_code': 'newco', 'username': name, 'password': 'Pass@12345'},
                         content_type='application/json').json()
            r = c.get('/api/hr/me/', HTTP_AUTHORIZATION=f"Bearer {tok['access']}", HTTP_X_TENANT_ID=tok['tenant_id'])
            roles.append(r.json()['role'])
        self.assertEqual(roles, ['HR_ADMIN', 'EMPLOYEE'])

    def test_hr_exec_cannot_take_over_a_manager_login(self):
        mgr = self._user('erp.boss', 'manager')
        c = self._exec()
        e = self._emp('Bossman')
        self.assertEqual(c.post(f'/api/hr/employees/{e.id}/login/', {'link_user': mgr.id}, content_type='application/json').status_code, 200)
        r = c.post(f'/api/hr/employees/{e.id}/login/', {'reset': True, 'password': 'Taken@Over123'}, content_type='application/json')
        self.assertEqual(r.status_code, 403)
        self.assertEqual(c.delete(f'/api/hr/employees/{e.id}/login/').status_code, 403)
        mgr.refresh_from_db()
        self.assertTrue(mgr.check_password('Pass@12345') and mgr.is_active)

    def test_hr_exec_can_reset_an_employee_login_with_a_strong_password(self):
        c = self._exec()
        url = f'/api/hr/employees/{self.other.id}/login/'
        self.assertEqual(c.post(url, {'reset': True, 'password': '12345678'}, content_type='application/json').status_code, 400)
        self.assertEqual(c.post(url, {'reset': True, 'password': 'Better@Pass42'}, content_type='application/json').status_code, 200)
        self.other.user.refresh_from_db()
        self.assertTrue(self.other.user.check_password('Better@Pass42'))

    def test_hr_exec_cannot_create_an_erp_manager_login(self):
        c = self._exec()
        e = self._emp('Newbie')
        r = c.post(f'/api/hr/employees/{e.id}/login/', {'username': 'newbie', 'password': 'Strong@Pass42', 'erp_role': 'manager'},
                   content_type='application/json')
        self.assertEqual(r.status_code, 200, r.content)
        self.assertEqual(TenantUser.objects.get(user__username='newbie').role, 'employee')

    def test_login_of_another_company_cannot_be_linked(self):
        t2 = Tenant.objects.create(company_name='Other', subdomain='other2')
        stranger = User.objects.create_user('stranger', password='Pass@12345')
        TenantUser.objects.create(user=stranger, tenant=t2, role='manager')
        e = self._emp('Nobody')
        r = self.api('hr').post(f'/api/hr/employees/{e.id}/login/', {'link_user': stranger.id}, content_type='application/json')
        self.assertEqual(r.status_code, 400)
        e.refresh_from_db()
        self.assertIsNone(e.user_id)

    def test_huge_date_ranges_are_refused(self):
        c = self.api('hr')
        self.assertEqual(c.post('/api/hr/attendance/rebuild/', {'from': '2001-01-01'}, content_type='application/json').status_code, 400)
        self.assertEqual(self.api('asha').get('/api/hr/attendance/', {'from': '2001-01-01'}).status_code, 400)
        self.assertEqual(c.get('/api/hr/attendance/register/', {'year': 'abc'}).status_code, 400)
        self.assertEqual(c.get('/api/hr/attendance/register/').status_code, 200)

    def test_hr_uses_india_time_and_leaves_the_erp_in_utc(self):
        timezone.deactivate()
        r = self.api('asha').get('/api/hr/me/')
        self.assertEqual(r.json()['today'], str(timezone.now().astimezone(IST).date()))
        self.assertEqual(timezone.get_current_timezone_name(), 'UTC')


class PermissionRegressionTests(Base):
    """Each of these was once possible through the API."""

    def test_nobody_creates_an_appraisal_directly(self):
        cy = m.ReviewCycle.objects.create(tenant=self.t, name='C', start_date=date(2026, 1, 1), end_date=date(2026, 12, 31))
        r = self.api('asha').post('/api/hr/performance/appraisals/', {'cycle': cy.id, 'employee': self.emp.id, 'final_rating': '5.0',
                                                                      'increment_pct': '50.00'}, content_type=self.json)
        self.assertEqual(r.status_code, 405)
        self.assertFalse(m.Appraisal.objects.exists())

    def test_manager_cannot_finalise_a_resignation(self):
        sep = people.resign(self.emp, {'kind': 'RESIGNATION'}, self.emp.user)
        c = self.api('boss')
        self.assertEqual(c.post(f'/api/hr/exits/{sep.id}/decide/', {'approve': True}, content_type=self.json).json()['status'], 'MANAGER_APPROVED')
        self.assertEqual(c.post(f'/api/hr/exits/{sep.id}/decide/', {'approve': True}, content_type=self.json).status_code, 400)
        self.emp.refresh_from_db()
        self.assertEqual(self.emp.status, 'ACTIVE')
        self.assertEqual(self.api('hr').post(f'/api/hr/exits/{sep.id}/decide/', {'approve': True}, content_type=self.json).json()['status'], 'APPROVED')

    def test_completed_exit_cannot_be_decided_again(self):
        sep = people.resign(self.emp, {'kind': 'RESIGNATION'}, self.emp.user)
        c = self.api('hr')
        c.post(f'/api/hr/exits/{sep.id}/decide/', {'approve': True}, content_type=self.json)
        c.post(f'/api/hr/exits/{sep.id}/complete/', {}, content_type=self.json)
        self.assertEqual(c.post(f'/api/hr/exits/{sep.id}/decide/', {'approve': True}, content_type=self.json).status_code, 400)
        self.emp.refresh_from_db()
        self.assertEqual(self.emp.status, 'SEPARATED')

    def test_only_manager_or_hr_deletes_an_improvement_plan(self):
        p = m.ImprovementPlan.objects.create(tenant=self.t, employee=self.emp, start_date=today(), end_date=today(), reason='x')
        self.assertEqual(self.api('asha').delete(f'/api/hr/performance/pips/{p.id}/').status_code, 403)
        self.assertTrue(m.ImprovementPlan.objects.filter(id=p.id).exists())
        self.assertEqual(self.api('boss').delete(f'/api/hr/performance/pips/{p.id}/').status_code, 204)

    def test_private_one_on_one_notes_stay_with_the_manager(self):
        o = m.OneOnOne.objects.create(tenant=self.t, manager=self.boss, employee=self.emp, date=today(), private_notes='SECRET')
        c = self.api('asha')
        self.assertEqual(c.get('/api/hr/performance/one-on-ones/').json()[0]['private_notes'], '')
        self.assertEqual(c.get(f'/api/hr/performance/one-on-ones/{o.id}/').json()['private_notes'], '')
        self.assertEqual(c.patch(f'/api/hr/performance/one-on-ones/{o.id}/', {'mood': 4}, content_type=self.json).json()['private_notes'], '')
        boss = self.api('boss')
        self.assertEqual(boss.get('/api/hr/performance/one-on-ones/').json()[0]['private_notes'], 'SECRET')
        self.assertEqual(boss.get(f'/api/hr/performance/one-on-ones/{o.id}/').json()['private_notes'], 'SECRET')

    def test_private_feedback_is_hidden_from_the_receiver(self):
        m.Feedback.objects.create(tenant=self.t, kind='REVIEW_360', giver=self.boss, receiver=self.emp, status='SUBMITTED', is_private=True, message='private')
        c = self.api('asha')
        self.assertEqual(c.get('/api/hr/performance/feedback/', {'box': 'received'}).json(), [])
        self.assertEqual(c.get('/api/hr/performance/feedback/', {'box': 'team'}).json(), [])
        self.assertEqual(len(self.api('boss').get('/api/hr/performance/feedback/', {'box': 'team'}).json()), 1)

    def test_owner_cannot_approve_own_goal(self):
        g = m.Goal.objects.create(tenant=self.t, employee=self.emp, title='G', status='PENDING', start_date=today(), due_date=today() + timedelta(days=30))
        c = self.api('asha')
        self.assertEqual(c.patch(f'/api/hr/performance/goals/{g.id}/', {'status': 'ACTIVE'}, content_type=self.json).status_code, 200)
        g.refresh_from_db()
        self.assertEqual(g.status, 'PENDING')
        g.status = 'DRAFT'
        g.save()
        self.assertEqual(c.patch(f'/api/hr/performance/goals/{g.id}/', {'status': 'ACTIVE'}, content_type=self.json).json()['status'], 'PENDING')

    def test_manager_cannot_read_team_tax_declaration(self):
        self.assertEqual(self.api('boss').get('/api/hr/payroll/declaration/', {'employee': self.emp.id}).status_code, 403)
        self.assertEqual(self.api('asha').get('/api/hr/payroll/declaration/').status_code, 200)
        self.assertEqual(self.api('hr').get('/api/hr/payroll/declaration/', {'employee': self.emp.id}).status_code, 200)


class EmployeeCodeTests(Base):
    def test_empty_code_takes_the_next_number(self):
        c = self.api('hr')
        body = {'first_name': 'New', 'date_of_joining': '2026-01-01'}
        first = c.post('/api/hr/employees/', body, content_type=self.json)
        self.assertEqual(first.status_code, 201, first.content)
        second = c.post('/api/hr/employees/', {**body, 'employee_code': ''}, content_type=self.json)
        self.assertEqual(second.status_code, 201, second.content)
        self.assertTrue(first.json()['employee_code'].startswith('EMP'))
        self.assertNotEqual(first.json()['employee_code'], second.json()['employee_code'])

    def test_typed_code_is_kept_and_cannot_be_blanked_later(self):
        c = self.api('hr')
        r = c.post('/api/hr/employees/', {'first_name': 'New', 'date_of_joining': '2026-01-01', 'employee_code': 'X1'}, content_type=self.json)
        self.assertEqual(r.json()['employee_code'], 'X1')
        self.assertEqual(c.patch(f"/api/hr/employees/{r.json()['id']}/", {'employee_code': ''}, content_type=self.json).status_code, 400)
