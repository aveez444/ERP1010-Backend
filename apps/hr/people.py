"""
Employee lifecycle: create (with an optional login), job changes (promotion / transfer / manager change) recorded in
job history, confirmation, org chart, onboarding & exit checklists, resignations and the exit itself.
"""
from datetime import timedelta

from django.contrib.auth.models import User
from django.contrib.auth.password_validation import validate_password
from django.core.exceptions import ValidationError
from django.db import transaction
from django.utils import timezone

from .common import audit, notify, settings_for, today


class PeopleError(Exception):
    pass


def check_new_password(password, user=None):
    """The ERP's own password rules (length, not too common, not all numbers, not like the username)."""
    try:
        validate_password(password or '', user)
    except ValidationError as exc:
        raise PeopleError(' '.join(exc.messages))


DEFAULT_ONBOARDING = [
    ('Collect signed offer & appointment letter', 'HR', -3), ('Collect ID, address, PAN and education documents', 'HR', 0),
    ('Create e-mail and system logins', 'IT', -1), ('Issue laptop / phone / SIM', 'IT', 0), ('Issue ID card & access card', 'ADMIN', 0),
    ('Open salary bank account details & PF / ESI nomination', 'HR', 3), ('Welcome meeting with the manager — first-week goals', 'MANAGER', 1),
    ('Assign mandatory training (safety, code of conduct, POSH)', 'HR', 3), ('Set probation goals', 'MANAGER', 14),
    ('30-day check-in with HR', 'HR', 30),
]
DEFAULT_OFFBOARDING = [
    ('Handover of work and files to the manager', 'MANAGER', -5), ('Return laptop, phone, SIM, tools and ID card', 'ADMIN', 0),
    ('Close e-mail and system logins', 'IT', 0), ('Clear advances, loans and expense claims', 'FINANCE', -2),
    ('Exit interview', 'HR', -3), ('Full & final settlement', 'HR', 30), ('Issue relieving & experience letters', 'HR', 1),
]


def next_employee_code(tenant):
    from .models import Employee
    s = settings_for(tenant)
    while True:
        code = f'{s.employee_code_prefix}{s.next_employee_number:04d}'
        s.next_employee_number += 1
        if not Employee.objects.filter(tenant=tenant, employee_code=code).exists():
            s.save(update_fields=['next_employee_number'])
            return code


@transaction.atomic
def create_login(employee, username, password, erp_role='employee'):
    from apps.accounts.models import TenantUser

    from .models import HrAccess
    if employee.user_id:
        raise PeopleError('This employee already has a login.')
    username = (username or '').strip()
    if not username:
        raise PeopleError('Enter a username.')
    if User.objects.filter(username__iexact=username).exists():
        raise PeopleError(f'The username "{username}" is taken. Try another.')
    check_new_password(password, User(username=username, first_name=employee.first_name, last_name=employee.last_name,
                                  email=employee.work_email or ''))
    u = User.objects.create_user(username=username, password=password, first_name=employee.first_name,
                                 last_name=employee.last_name, email=employee.work_email or '')
    TenantUser.objects.create(user=u, tenant=employee.tenant, role=erp_role)
    HrAccess.objects.update_or_create(tenant=employee.tenant, user=u, defaults={'role': 'EMPLOYEE'})
    employee.user = u
    employee.save(update_fields=['user'])
    return u


def link_login(employee, user):
    from apps.accounts.models import TenantUser

    from .models import Employee
    if not TenantUser.objects.filter(user=user, tenant=employee.tenant).exists():
        raise PeopleError('That login does not belong to this company.')
    other = Employee.objects.filter(user=user).exclude(id=employee.id).first()
    if other:
        raise PeopleError(f'That login is already linked to {other.full_name}.')
    employee.user = user
    employee.save(update_fields=['user'])


@transaction.atomic
def create_employee(tenant, data, by_user, *, login=None, salary=None, checklist=True):
    from .models import Employee, EmploymentEvent
    data = dict(data)
    if not data.get('employee_code'):
        data['employee_code'] = next_employee_code(tenant)
    elif Employee.objects.filter(tenant=tenant, employee_code=data['employee_code']).exists():
        raise PeopleError(f'Employee code {data["employee_code"]} is already used.')
    if not data.get('probation_end_date') and data.get('employment_type') == 'PROBATION' and data.get('date_of_joining'):
        data['probation_end_date'] = data['date_of_joining'] + timedelta(days=180)
    if data.get('date_of_joining') and data['date_of_joining'] > today() and not data.get('status'):
        data['status'] = 'ONBOARDING'
    if data.get('grade') and not data.get('notice_period_days'):
        data['notice_period_days'] = data['grade'].notice_days
    emp = Employee.objects.create(tenant=tenant, **data)
    EmploymentEvent.objects.create(tenant=tenant, employee=emp, kind='JOINED', effective_date=emp.date_of_joining,
                                   details={'designation': emp.designation.name if emp.designation_id else '',
                                            'department': emp.department.name if emp.department_id else ''},
                                   created_by=by_user)
    if login and login.get('username'):
        create_login(emp, login['username'], login.get('password'), login.get('erp_role', 'employee'))
    if salary and salary.get('ctc_annual'):
        from . import payroll
        from .models import SalaryStructure
        st = salary.get('structure') or SalaryStructure.objects.filter(tenant=tenant, is_default=True).first()
        if st:
            payroll.set_salary(emp, ctc_annual=salary['ctc_annual'], structure=st, effective_from=emp.date_of_joining,
                               reason='JOINING', by_user=by_user)
    if checklist:
        make_checklist(emp, 'ONBOARDING')
    audit(by_user, tenant, 'create', emp, f'Added employee {emp.employee_code} {emp.full_name}')
    return emp


def make_checklist(emp, kind, base_date=None):
    from .models import ChecklistTask
    s = settings_for(emp.tenant)
    if ChecklistTask.objects.filter(employee=emp, kind=kind).exists():
        return 0
    if kind == 'ONBOARDING':
        tasks = s.onboarding_tasks or [{'title': t, 'owner': o, 'offset': d} for t, o, d in DEFAULT_ONBOARDING]
        base = base_date or emp.date_of_joining
    else:
        tasks = s.offboarding_tasks or [{'title': t, 'owner': o, 'offset': d} for t, o, d in DEFAULT_OFFBOARDING]
        base = base_date or emp.date_of_exit or today()
    rows = [ChecklistTask(tenant=emp.tenant, kind=kind, employee=emp, title=t['title'], owner=t.get('owner', 'HR'),
                          due_date=base + timedelta(days=int(t.get('offset', 0))), order=i)
            for i, t in enumerate(tasks)]
    ChecklistTask.objects.bulk_create(rows)
    return len(rows)


JOB_FIELDS = ('department', 'designation', 'grade', 'location', 'reporting_manager', 'employment_type', 'work_mode', 'shift')


@transaction.atomic
def change_job(emp, changes, effective_date, by_user, kind=None, note=''):
    """Promotion / transfer / re-designation / manager change, saved in job history."""
    from .models import EmploymentEvent
    details = {}
    for f in JOB_FIELDS:
        if f in changes:
            old = getattr(emp, f)
            new = changes[f]
            if (getattr(old, 'pk', old)) != (getattr(new, 'pk', new)):
                details[f] = {'from': str(old) if old is not None else '', 'to': str(new) if new is not None else ''}
                setattr(emp, f, new)
    if 'reporting_manager' in changes and changes['reporting_manager'] is not None:
        m = changes['reporting_manager']
        seen = set()
        while m is not None:
            if m.id == emp.id:
                raise PeopleError('That would make a loop in the reporting line (someone reporting to their own team).')
            if m.id in seen:
                break
            seen.add(m.id)
            m = m.reporting_manager
    if not details:
        raise PeopleError('Nothing changed.')
    if not kind:
        if 'designation' in details or 'grade' in details:
            kind = 'PROMOTED'
        elif 'location' in details or 'department' in details:
            kind = 'TRANSFERRED'
        elif 'reporting_manager' in details:
            kind = 'MANAGER_CHANGE'
        else:
            kind = 'STATUS_CHANGE'
    emp.save()
    ev = EmploymentEvent.objects.create(tenant=emp.tenant, employee=emp, kind=kind, effective_date=effective_date,
                                        details=details, note=note, created_by=by_user)
    audit(by_user, emp.tenant, kind.lower(), emp, f'{ev.get_kind_display()}: {emp.full_name}', details)
    notify(emp.tenant, emp.user, f'Your job details were updated ({ev.get_kind_display().lower()})',
           ', '.join(f'{k.replace("_", " ")}: {v["to"]}' for k, v in details.items()), 'me/profile', 'job')
    return ev


def confirm(emp, d, by_user, note=''):
    from .models import EmploymentEvent
    emp.employment_type = 'PERMANENT'
    emp.confirmation_date = d
    emp.save(update_fields=['employment_type', 'confirmation_date'])
    EmploymentEvent.objects.create(tenant=emp.tenant, employee=emp, kind='CONFIRMED', effective_date=d, note=note, created_by=by_user)
    notify(emp.tenant, emp.user, 'Congratulations — your employment is confirmed', note, 'me/profile', 'job')


def activate_joiners(tenant):
    """People whose joining date has come move from 'Joining soon' to Active."""
    from .models import Employee
    return Employee.objects.filter(tenant=tenant, status='ONBOARDING', date_of_joining__lte=today()).update(status='ACTIVE')


def tidy_statuses(tenant):
    """Joiners whose day has come become Active; notice periods that ended 45+ days ago become Separated.
    Two small UPDATEs (usually touching nothing), so HR runs them on each "who am I" call instead of needing a scheduler."""
    from .models import Employee
    activate_joiners(tenant)
    Employee.objects.filter(tenant=tenant, status='ON_NOTICE', date_of_exit__lt=today() - timedelta(days=45)).update(status='SEPARATED')


def org_chart(tenant, root_id=None):
    from .models import Employee
    emps = list(Employee.objects.filter(tenant=tenant, status__in=('ACTIVE', 'ON_NOTICE', 'ONBOARDING'))
                .select_related('designation', 'department'))
    ids = {e.id for e in emps}
    nodes = {e.id: {'id': e.id, 'name': e.full_name, 'code': e.employee_code,
                    'designation': e.designation.name if e.designation_id else '',
                    'department': e.department.name if e.department_id else '',
                    'photo': e.photo.url if e.photo else None, 'work_mode': e.work_mode, 'status': e.status,
                    'manager': e.reporting_manager_id if e.reporting_manager_id in ids else None, 'children': []} for e in emps}
    roots = []
    for n in nodes.values():
        if n['manager']:
            nodes[n['manager']]['children'].append(n)
        else:
            roots.append(n)

    def count(n):
        n['team'] = sum(1 + count(c) for c in n['children'])
        n['children'].sort(key=lambda c: (-c.get('team', 0), c['name']))
        return n['team']
    for r in roots:
        count(r)
    roots.sort(key=lambda r: -r['team'])
    if root_id and root_id in nodes:
        return [nodes[root_id]]
    return roots


# ─────────────────────────────────────────────────────────────────────────────
# Separation
# ─────────────────────────────────────────────────────────────────────────────

@transaction.atomic
def resign(emp, data, by_user):
    from .access import approver_users
    from .models import Separation
    if Separation.objects.filter(employee=emp, status__in=('SUBMITTED', 'MANAGER_APPROVED', 'APPROVED')).exists():
        raise PeopleError('A resignation is already open for this employee.')
    notice = emp.notice_period_days or 30
    submitted = data.get('submitted_on') or today()
    sep = Separation.objects.create(
        tenant=emp.tenant, employee=emp, kind=data.get('kind', 'RESIGNATION'),
        reason_category=data.get('reason_category', 'OTHER'), reason=data.get('reason', ''), submitted_on=submitted,
        requested_lwd=data.get('requested_lwd'), last_working_day=submitted + timedelta(days=notice), notice_days=notice)
    notify(emp.tenant, approver_users(emp, 'employee.manage'), f'{emp.full_name} has resigned',
           f'Requested last day: {sep.requested_lwd or sep.last_working_day:%d %b %Y}. {sep.reason[:120]}', 'exits', 'exit')
    return sep


@transaction.atomic
def approve_separation(sep, by_user, *, last_working_day=None, notice_waived=None, note='', final=True):
    from .access import hr_admin_users
    from .models import EmploymentEvent
    emp = sep.employee
    if last_working_day:
        sep.last_working_day = last_working_day
    if notice_waived is not None:
        sep.notice_waived = bool(notice_waived)
    if not final and sep.status == 'SUBMITTED':
        sep.status = 'MANAGER_APPROVED'
        sep.manager_note = note[:300]
        sep.save()
        notify(emp.tenant, hr_admin_users(emp.tenant), f'Resignation of {emp.full_name} accepted by the manager',
               'HR approval needed.', 'exits', 'exit')
        return sep
    sep.status = 'APPROVED'
    sep.hr_note = note[:300]
    sep.approved_by = by_user
    sep.save()
    emp.status = 'ON_NOTICE'
    emp.date_of_exit = sep.last_working_day
    emp.save(update_fields=['status', 'date_of_exit'])
    EmploymentEvent.objects.create(tenant=emp.tenant, employee=emp, kind='RESIGNED', effective_date=sep.submitted_on,
                                   details={'last_working_day': str(sep.last_working_day), 'kind': sep.kind}, note=note, created_by=by_user)
    make_checklist(emp, 'OFFBOARDING', sep.last_working_day)
    notify(emp.tenant, emp.user, 'Your resignation is accepted', f'Last working day: {sep.last_working_day:%d %b %Y}.', 'me/profile', 'exit')
    return sep


@transaction.atomic
def complete_exit(sep, by_user, exit_interview=None, rehire_eligible=None, switch_off_login=True):
    from .models import EmploymentEvent
    emp = sep.employee
    if sep.status != 'APPROVED':
        raise PeopleError('Approve the separation first.')
    if exit_interview:
        sep.exit_interview = exit_interview
    if rehire_eligible is not None:
        sep.rehire_eligible = bool(rehire_eligible)
    sep.status = 'COMPLETED'
    sep.save()
    emp.status = 'SEPARATED'
    emp.date_of_exit = sep.last_working_day
    emp.exit_reason = sep.get_reason_category_display()
    emp.save(update_fields=['status', 'date_of_exit', 'exit_reason'])
    if emp.user_id and switch_off_login:
        emp.user.is_active = False
        emp.user.save(update_fields=['is_active'])
    EmploymentEvent.objects.create(tenant=emp.tenant, employee=emp, kind='SEPARATED', effective_date=sep.last_working_day,
                                   details={'reason': emp.exit_reason}, created_by=by_user)
    audit(by_user, emp.tenant, 'exit', emp, f'Exit completed for {emp.full_name}')
    return sep


# ─────────────────────────────────────────────────────────────────────────────
# Recruitment → employee
# ─────────────────────────────────────────────────────────────────────────────

@transaction.atomic
def hire_candidate(candidate, offer, by_user, extra=None):
    """Turns an accepted offer into an employee record (joining soon), with salary and joining checklist."""
    if candidate.employee_id:
        raise PeopleError('This candidate is already an employee.')
    first, _, last = candidate.name.strip().partition(' ')
    data = {'first_name': first, 'last_name': last, 'personal_email': candidate.email, 'phone': candidate.phone,
            'designation': offer.designation, 'department': offer.department, 'location': offer.location,
            'date_of_joining': offer.joining_date, 'employment_type': 'PROBATION', 'city': candidate.city}
    data.update(extra or {})
    req = candidate.requisition
    if req and req.hiring_manager_id and 'reporting_manager' not in data:
        data['reporting_manager'] = req.hiring_manager
    emp = create_employee(candidate.tenant, data, by_user, salary={'ctc_annual': offer.ctc_annual})
    candidate.employee = emp
    candidate.stage = 'HIRED'
    candidate.stage_changed_at = timezone.now()
    candidate.save(update_fields=['employee', 'stage', 'stage_changed_at'])
    if req:
        hired = req.candidates.filter(stage='HIRED').count()
        if hired >= req.openings:
            req.status = 'FILLED'
            req.save(update_fields=['status'])
    return emp
