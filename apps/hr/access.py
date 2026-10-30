"""
Who may do what in HR.

Every HR request builds an HrContext:
  * membership check — the login must belong to the company in X-Tenant-ID (fixes the ERP's open X-Tenant-ID issue for HR)
  * role — HrAccess row (HR_ADMIN, HR_EXEC, PAYROLL, LEADERSHIP, EMPLOYEE). Everybody starts as EMPLOYEE (self-service),
    except the first ERP manager to open HR in a company that has no HR Administrator yet — that person becomes one and
    gives the other roles in HR settings → Users & roles. Salaries and bank details are never opened up by default.
  * capabilities — fixed per role (ROLE_CAPS)
  * line manager — anyone with reportees automatically sees and approves for their team (direct and indirect).
"""
from rest_framework.exceptions import PermissionDenied

CAPABILITIES = {
    'employee.view_all': 'See every employee',
    'employee.manage': 'Add and change employees',
    'employee.sensitive': 'See salary, bank and ID numbers',
    'org.manage': 'Change departments, designations, grades, locations',
    'attendance.view_all': 'See everyone\'s attendance',
    'attendance.manage': 'Correct attendance and shifts',
    'leave.view_all': 'See everyone\'s leave',
    'leave.approve_all': 'Approve leave for anyone',
    'leave.manage': 'Leave types, holidays and balance adjustments',
    'payroll.view': 'See payroll',
    'payroll.run': 'Prepare payroll',
    'payroll.approve': 'Approve payroll and final settlements',
    'expense.approve_all': 'Final approval of expense claims',
    'performance.view_all': 'See everyone\'s goals and reviews',
    'performance.manage': 'Run review cycles and calibration',
    'field.view_all': 'See the whole field team live',
    'field.manage': 'Manage client sites and visit plans for anyone',
    'recruit.view': 'See recruitment',
    'recruit.manage': 'Manage jobs, candidates and offers',
    'learning.manage': 'Manage courses and skills',
    'assets.manage': 'Manage company assets',
    'letters.manage': 'Issue HR letters',
    'announce.manage': 'Post announcements',
    'reports.view': 'HR reports and analytics',
    'settings.manage': 'HR settings',
    'access.manage': 'Give HR roles to users',
}

ALL = set(CAPABILITIES)

ROLE_CAPS = {
    'HR_ADMIN': ALL,
    'HR_EXEC': ALL - {'payroll.approve', 'settings.manage', 'access.manage'},
    'PAYROLL': {'employee.view_all', 'employee.sensitive', 'attendance.view_all', 'attendance.manage', 'leave.view_all',
                'payroll.view', 'payroll.run', 'payroll.approve', 'expense.approve_all', 'reports.view', 'letters.manage'},
    'LEADERSHIP': {'employee.view_all', 'attendance.view_all', 'leave.view_all', 'leave.approve_all', 'payroll.view',
                   'expense.approve_all', 'performance.view_all', 'performance.manage', 'field.view_all', 'recruit.view',
                   'reports.view'},
    'EMPLOYEE': set(),
}

ROLE_LABELS = {
    'HR_ADMIN': 'HR Administrator', 'HR_EXEC': 'HR Executive', 'PAYROLL': 'Payroll Administrator',
    'LEADERSHIP': 'Leadership', 'EMPLOYEE': 'Employee',
}


class HrContext:
    def __init__(self, request):
        from apps.accounts.models import TenantUser

        from .models import Employee, HrAccess
        self.request = request
        self.tenant = request.tenant
        self.user = request.user
        tu = TenantUser.objects.filter(user=self.user, tenant=self.tenant, is_active=True).first()
        if not tu:
            raise PermissionDenied('You do not belong to this company.')
        self.erp_role = tu.role
        access = HrAccess.objects.filter(tenant=self.tenant, user=self.user).first()
        if not access:
            access, _ = HrAccess.objects.get_or_create(tenant=self.tenant, user=self.user,
                                                       defaults={'role': default_role(self.tenant, tu)})
        self.role = access.role
        self.caps = set(ROLE_CAPS.get(self.role, set()))
        self.employee = Employee.objects.filter(tenant=self.tenant, user=self.user).select_related(
            'department', 'designation', 'location', 'reporting_manager').first()
        self._team = None
        self._direct = None

    # ── capabilities ──
    def can(self, cap):
        return cap in self.caps

    def require(self, cap, message=None):
        if not self.can(cap):
            raise PermissionDenied(message or f'You need the "{CAPABILITIES.get(cap, cap)}" permission for this.')

    def require_any(self, *caps):
        if not any(self.can(c) for c in caps):
            raise PermissionDenied('You do not have permission for this.')

    # ── team ──
    @property
    def team_ids(self):
        """IDs of everyone below me in the reporting line (direct and indirect)."""
        if self._team is None:
            from .models import Employee
            self._team = set()
            if self.employee:
                frontier = {self.employee.id}
                rows = list(Employee.objects.filter(tenant=self.tenant, reporting_manager__isnull=False)
                            .values_list('id', 'reporting_manager_id'))
                children = {}
                for eid, mid in rows:
                    children.setdefault(mid, []).append(eid)
                while frontier:
                    nxt = set()
                    for m in frontier:
                        for c in children.get(m, []):
                            if c not in self._team and c != self.employee.id:
                                self._team.add(c)
                                nxt.add(c)
                    frontier = nxt
        return self._team

    @property
    def direct_ids(self):
        if self._direct is None:
            from .models import Employee
            self._direct = set(Employee.objects.filter(tenant=self.tenant, reporting_manager=self.employee)
                               .values_list('id', flat=True)) if self.employee else set()
        return self._direct

    @property
    def is_line_manager(self):
        return bool(self.team_ids)

    def visible_ids(self, cap):
        """None = everyone; otherwise the set of employee IDs this user may see for that area."""
        if self.can(cap):
            return None
        ids = set(self.team_ids)
        if self.employee:
            ids.add(self.employee.id)
        return ids

    def scope(self, qs, cap, field='employee_id'):
        ids = self.visible_ids(cap)
        return qs if ids is None else qs.filter(**{f'{field}__in': ids})

    def can_see(self, employee_id, cap):
        ids = self.visible_ids(cap)
        return ids is None or employee_id in ids

    def is_self(self, employee_id):
        return bool(self.employee and self.employee.id == employee_id)

    def can_approve_for(self, employee, cap_all):
        """Managers approve for their team, HR / leadership with cap_all for anyone — never for themselves."""
        if self.is_self(employee.id):
            return False
        return self.can(cap_all) or employee.id in self.team_ids

    def require_employee(self):
        if not self.employee:
            raise PermissionDenied('Your login is not linked to an employee record yet. Ask HR to link it (People → employee → Login).')
        return self.employee

    def as_dict(self):
        return {
            'role': self.role,
            'role_label': ROLE_LABELS.get(self.role, self.role),
            'erp_role': self.erp_role,
            'capabilities': sorted(self.caps),
            'is_line_manager': self.is_line_manager,
            'team_size': len(self.team_ids),
            'direct_reports': len(self.direct_ids),
        }


def default_role(tenant, tenant_user):
    """HR role for a login that has none yet: HR_ADMIN only for an ERP manager while the company has no HR admin."""
    from .models import HrAccess
    if tenant_user.role == 'manager' and not HrAccess.objects.filter(tenant=tenant, role='HR_ADMIN').exists():
        return 'HR_ADMIN'
    return 'EMPLOYEE'


def may_manage_login(ctx, user):
    """
    Can this HR user reset the password of / switch off this ERP login? Only for a login of this company alone, never
    their own (they use My profile), never an admin account, and an ERP manager's login only by another ERP manager —
    so HR rights can never be turned into a takeover of a higher login or of another company's login.
    """
    from apps.accounts.models import TenantUser
    if user is None or user.pk == ctx.user.pk or user.is_superuser or user.is_staff:
        return False
    memberships = list(TenantUser.objects.filter(user=user).values_list('tenant_id', 'role'))
    if [t for t, _ in memberships] != [ctx.tenant.pk]:
        return False
    return memberships[0][1] != 'manager' or ctx.erp_role == 'manager'


def ctx_for(request):
    ctx = getattr(request, '_hr_ctx', None)
    if ctx is None:
        ctx = HrContext(request)
        request._hr_ctx = ctx
    return ctx


def hr_admin_users(tenant, cap='employee.manage'):
    """Logins whose role has the given capability — used to notify HR."""
    from django.contrib.auth.models import User

    from .models import HrAccess
    roles = [r for r, caps in ROLE_CAPS.items() if cap in caps]
    return list(User.objects.filter(hr_access__tenant=tenant, hr_access__role__in=roles, is_active=True))


def approver_users(employee, cap_all):
    """Reporting manager's login, or HR when there is no manager with a login."""
    mgr = employee.reporting_manager
    if mgr and mgr.user_id and mgr.user.is_active:
        return [mgr.user]
    return hr_admin_users(employee.tenant, cap_all)
