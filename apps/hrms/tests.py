from datetime import date, time, timedelta
from unittest import mock

from django.contrib.auth.models import User
from django.test import TestCase
from rest_framework.test import APIClient

from apps.accounts.models import TenantUser
from apps.tenants.models import Tenant

from . import services
from .models import AttendanceRecord, Employee, LeaveType, OfficeLocation

MONDAY = date(2026, 10, 5)


def make_user(tenant, username, role):
    u = User.objects.create_user(username=username, password='pass12345', first_name=username.title())
    TenantUser.objects.create(user=u, tenant=tenant, role=role)
    return u


class HRTestBase(TestCase):
    def setUp(self):
        self.tenant = Tenant.objects.create(company_name='Acme', subdomain='acme')
        self.other_tenant = Tenant.objects.create(company_name='Other', subdomain='other')
        self.boss_user = make_user(self.tenant, 'boss', 'manager')
        self.lead_user = make_user(self.tenant, 'lead', 'employee')
        self.staff_user = make_user(self.tenant, 'staff', 'employee')
        self.lead = Employee.objects.create(tenant=self.tenant, user=self.lead_user, employee_code='E1',
                                            first_name='Lead', date_of_joining=date(2024, 1, 1))
        self.staff = Employee.objects.create(tenant=self.tenant, user=self.staff_user, employee_code='E2',
                                             first_name='Staff', date_of_joining=date(2024, 1, 1),
                                             reporting_manager=self.lead)
        services.hr_settings(self.tenant)

    def client_for(self, user, tenant=None):
        c = APIClient()
        c.force_authenticate(user)
        c.credentials(HTTP_X_TENANT_ID=str((tenant or self.tenant).id))
        return c


class AccessTests(HRTestBase):
    def test_employee_cannot_create_employee_or_see_salary(self):
        c = self.client_for(self.staff_user)
        r = c.post('/api/hrms/employees/', {'first_name': 'X', 'date_of_joining': '2026-01-01'}, format='json')
        self.assertEqual(r.status_code, 403)
        r = c.get(f'/api/hrms/employees/{self.lead.pk}/')
        self.assertEqual(r.status_code, 200)
        self.assertNotIn('ctc_annual', r.data)

    def test_manager_creates_employee_with_login_and_checklist(self):
        c = self.client_for(self.boss_user)
        r = c.post('/api/hrms/employees/', {
            'first_name': 'New', 'employee_code': '', 'date_of_joining': '2026-10-01', 'create_login': True,
            'new_username': 'newbie', 'new_password': 'longpassword1'}, format='json')
        self.assertEqual(r.status_code, 201, r.data)
        emp = Employee.objects.get(pk=r.data['id'])
        self.assertTrue(emp.employee_code.startswith('EMP-'))
        self.assertEqual(TenantUser.objects.get(user=emp.user).role, 'employee')
        self.assertTrue(emp.checklist.filter(kind='ONBOARDING').exists())

    def test_import_logins_links_manager(self):
        r = self.client_for(self.boss_user).post('/api/hrms/employees/import_logins/')
        self.assertEqual(r.data['created'], 1)
        self.assertTrue(Employee.objects.filter(user=self.boss_user).exists())

    def test_other_company_is_invisible(self):
        foreign = make_user(self.other_tenant, 'foreign', 'manager')
        r = self.client_for(foreign, self.other_tenant).get('/api/hrms/employees/')
        self.assertEqual(r.data, [])
        r = self.client_for(foreign, self.tenant).get('/api/hrms/employees/')
        self.assertEqual(r.status_code, 403)

    def test_reporting_loop_rejected(self):
        r = self.client_for(self.boss_user).patch(f'/api/hrms/employees/{self.lead.pk}/',
                                                  {'reporting_manager': self.staff.pk}, format='json')
        self.assertEqual(r.status_code, 400)


class PunchTests(HRTestBase):
    def test_office_rule_checks_distance(self):
        office = OfficeLocation.objects.create(tenant=self.tenant, name='HQ', latitude='19.076000',
                                               longitude='72.877700', radius_m=200)
        self.staff.office, self.staff.punch_rule = office, 'OFFICE'
        self.staff.save()
        c = self.client_for(self.staff_user)
        far = c.post('/api/hrms/me/punch/', {'lat': 19.2, 'lng': 72.9}, format='json')
        self.assertEqual(far.status_code, 400)
        near = c.post('/api/hrms/me/punch/', {'lat': 19.0761, 'lng': 72.8778}, format='json')
        self.assertEqual(near.status_code, 200, near.data)
        out = c.post('/api/hrms/me/punch/', {'lat': 19.0761, 'lng': 72.8778}, format='json')
        self.assertTrue(out.data['message'].startswith('Punched out'))
        again = c.post('/api/hrms/me/punch/', {}, format='json')
        self.assertEqual(again.status_code, 400)

    def test_no_punch_rule_counts_present(self):
        self.staff.punch_rule = 'NONE'
        self.staff.save()
        book = services.DayBook(self.tenant, [self.staff], MONDAY, MONDAY)
        with mock.patch.object(book, 'today', MONDAY + timedelta(days=1)):
            self.assertEqual(book.status(self.staff, MONDAY), 'PRESENT')


class DayStatusTests(HRTestBase):
    def test_statuses(self):
        AttendanceRecord.objects.create(tenant=self.tenant, employee=self.staff, date=MONDAY,
                                        punch_in=services.combine_ist(MONDAY, time(9, 0)),
                                        punch_out=services.combine_ist(MONDAY, time(18, 0)))
        tue = MONDAY + timedelta(days=1)
        AttendanceRecord.objects.create(tenant=self.tenant, employee=self.staff, date=tue,
                                        punch_in=services.combine_ist(tue, time(10, 30)),
                                        punch_out=services.combine_ist(tue, time(15, 0)))
        book = services.DayBook(self.tenant, [self.staff], MONDAY, MONDAY + timedelta(days=6))
        book.today = MONDAY + timedelta(days=10)
        self.assertEqual(book.status(self.staff, MONDAY), 'PRESENT')
        self.assertEqual(book.status(self.staff, tue), 'HALF_DAY')
        self.assertTrue(book.is_late(book.records[(self.staff.pk, tue)]))
        self.assertEqual(book.status(self.staff, MONDAY + timedelta(days=2)), 'ABSENT')
        self.assertEqual(book.status(self.staff, MONDAY + timedelta(days=6)), 'WEEKLY_OFF')


class LeaveTests(HRTestBase):
    def test_apply_balance_and_team_lead_approval(self):
        cl = LeaveType.objects.get(tenant=self.tenant, code='CL')
        c = self.client_for(self.staff_user)
        start = date(services.today().year, 12, 7)
        while start.weekday() != 0:
            start += timedelta(days=1)
        r = c.post('/api/hrms/leave-requests/', {'leave_type': cl.pk, 'start_date': start,
                                                 'end_date': start + timedelta(days=1)}, format='json')
        self.assertEqual(r.status_code, 201, r.data)
        self.assertEqual(float(r.data['days']), 2.0)

        clash = c.post('/api/hrms/leave-requests/', {'leave_type': cl.pk, 'start_date': start,
                                                     'end_date': start}, format='json')
        self.assertEqual(clash.status_code, 400)
        too_many = c.post('/api/hrms/leave-requests/', {'leave_type': cl.pk, 'start_date': start + timedelta(days=7),
                                                        'end_date': start + timedelta(days=20)}, format='json')
        self.assertEqual(too_many.status_code, 400)

        self_approve = c.post(f"/api/hrms/leave-requests/{r.data['id']}/approve/")
        self.assertEqual(self_approve.status_code, 403)
        lead = self.client_for(self.lead_user)
        waiting = lead.get('/api/hrms/leave-requests/?to_decide=1')
        self.assertEqual(len(waiting.data), 1)
        ok = lead.post(f"/api/hrms/leave-requests/{r.data['id']}/approve/")
        self.assertEqual(ok.data['status'], 'APPROVED')
        bal = {b['code']: b for b in services.balances(self.staff)}
        self.assertEqual(bal['CL']['used'], 2.0)

    def test_prorated_entitlement(self):
        el = LeaveType.objects.get(tenant=self.tenant, code='EL')   # 12 / year
        self.staff.date_of_joining = date(2026, 7, 10)
        self.assertEqual(services.entitlement(self.staff, el, 2026), 6)


class CorrectionAndReportTests(HRTestBase):
    def test_correction_creates_record_when_approved(self):
        c = self.client_for(self.staff_user)
        r = c.post('/api/hrms/corrections/', {'date': MONDAY, 'punch_in': '09:00', 'punch_out': '18:00',
                                              'reason': 'Forgot'}, format='json')
        self.assertEqual(r.status_code, 201, r.data)
        self.client_for(self.lead_user).post(f"/api/hrms/corrections/{r.data['id']}/approve/")
        rec = AttendanceRecord.objects.get(employee=self.staff, date=MONDAY)
        self.assertEqual(rec.source, 'CORRECTION')

    def test_register_and_excel(self):
        c = self.client_for(self.boss_user)
        r = c.get('/api/hrms/register/?month=2026-10')
        self.assertEqual(len(r.data['rows']), 2)
        x = c.get('/api/hrms/register/?month=2026-10&export=xlsx')
        self.assertEqual(x.status_code, 200)
        self.assertIn('spreadsheetml', x['Content-Type'])
        lead_view = self.client_for(self.lead_user).get('/api/hrms/register/?month=2026-10')
        self.assertEqual(len(lead_view.data['rows']), 2)       # self + reportee
        staff_view = self.client_for(self.staff_user).get('/api/hrms/register/?month=2026-10')
        self.assertEqual(len(staff_view.data['rows']), 1)

    def test_dashboards(self):
        r = self.client_for(self.boss_user).get('/api/hrms/command-centre/')
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.data['headcount'], 2)
        self.assertEqual(self.client_for(self.staff_user).get('/api/hrms/command-centre/').status_code, 403)
        home = self.client_for(self.lead_user).get('/api/hrms/me/home/')
        self.assertEqual(len(home.data['team_today']), 1)
        unlinked = self.client_for(self.boss_user).get('/api/hrms/me/home/')
        self.assertFalse(unlinked.data['linked'])

    def test_resignation_flow(self):
        c = self.client_for(self.staff_user)
        r = c.post('/api/hrms/resignations/', {'reason': 'Moving', 'requested_last_day': '2026-12-31'}, format='json')
        self.assertEqual(r.status_code, 201, r.data)
        self.client_for(self.boss_user).post(f"/api/hrms/resignations/{r.data['id']}/approve/")
        self.staff.refresh_from_db()
        self.assertEqual(self.staff.status, 'ON_NOTICE')
        self.assertTrue(self.staff.checklist.filter(kind='EXIT', is_done=True).exists())
