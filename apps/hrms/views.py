"""People, HR settings and master lists (departments, offices, holidays, leave types, assets)."""
from django.contrib.auth.models import User
from django.db import transaction
from django.db.models import Count, Q
from django.utils import timezone
from rest_framework.decorators import action
from rest_framework.exceptions import PermissionDenied, ValidationError
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView
from rest_framework.viewsets import ReadOnlyModelViewSet

from apps.accounts.models import TenantUser
from core.viewsets import TenantModelViewSet

from . import services
from .access import HRPagination, IsHRManager, IsTenantMember, ManagerWritesOnly, hr_context, today
from .models import (
    Asset, ChecklistItem, Department, Employee, HRAuditLog, Holiday, LeaveAdjustment, LeaveType,
    OfficeLocation, PUNCH_RULES, Resignation,
)
from .serializers import (
    AssetSerializer, ChecklistItemSerializer, DepartmentSerializer, EmployeeDirectorySerializer,
    EmployeeSerializer, HRAuditLogSerializer, HRSettingsSerializer, HolidaySerializer, LeaveAdjustmentSerializer,
    LeaveTypeSerializer, OfficeLocationSerializer, ResignationSerializer,
)

MANAGER_ONLY = [IsAuthenticated, IsHRManager]
LOGIN_FIELDS = ('link_user_id', 'create_login', 'new_username', 'new_password', 'new_role')


class HRModelViewSet(TenantModelViewSet):
    """Tenant-scoped, role-aware base for every HR list. Reads: any company member. Writes: HR managers."""
    permission_classes = [IsAuthenticated, IsTenantMember, ManagerWritesOnly]
    pagination_class = HRPagination
    audit_name = ''

    @property
    def hr(self):
        return hr_context(self.request)

    def get_serializer_context(self):
        ctx = super().get_serializer_context()
        ctx['hr'] = hr_context(self.request)
        return ctx

    def perform_create(self, serializer):
        obj = serializer.save(tenant=self.request.tenant)
        if self.audit_name:
            services.audit(self.request, f'{self.audit_name} added', obj)

    def perform_update(self, serializer):
        obj = serializer.save()
        if self.audit_name:
            services.audit(self.request, f'{self.audit_name} changed', obj, ', '.join(serializer.validated_data))

    def perform_destroy(self, instance):
        if self.audit_name:
            services.audit(self.request, f'{self.audit_name} deleted', instance)
        instance.delete()


# ── settings ────────────────────────────────────────────────────────────────

class HRSettingsView(APIView):
    permission_classes = [IsAuthenticated, IsTenantMember, ManagerWritesOnly]

    def get(self, request):
        data = HRSettingsSerializer(services.hr_settings(request.tenant)).data
        data['punch_rules'] = [{'value': v, 'label': l} for v, l in PUNCH_RULES]
        return Response(data)

    def patch(self, request):
        obj = services.hr_settings(request.tenant)
        ser = HRSettingsSerializer(obj, data=request.data, partial=True)
        ser.is_valid(raise_exception=True)
        ser.save()
        services.audit(request, 'HR settings changed', 'Settings', ', '.join(ser.validated_data))
        return self.get(request)


class HRRolesView(APIView):
    """Who has which HR role: ERP managers are HR managers; reporting managers approve for their team."""
    permission_classes = MANAGER_ONLY

    def get(self, request):
        managers = TenantUser.objects.filter(tenant=request.tenant, role='manager', is_active=True).select_related('user')
        approvers = (Employee.objects.filter(tenant=request.tenant, reportees__isnull=False).exclude(status='EXITED')
                     .annotate(team=Count('reportees', filter=~Q(reportees__status='EXITED'))).distinct())
        return Response({
            'hr_managers': [{'user_id': m.user_id, 'name': m.user.get_full_name() or m.user.username,
                             'username': m.user.username} for m in managers],
            'reporting_managers': [{'id': e.pk, 'name': e.full_name, 'designation': e.designation,
                                    'team_size': e.team} for e in approvers],
        })


class AuditLogViewSet(ReadOnlyModelViewSet):
    permission_classes = MANAGER_ONLY
    serializer_class = HRAuditLogSerializer
    pagination_class = HRPagination

    def get_queryset(self):
        qs = HRAuditLog.objects.filter(tenant=self.request.tenant).select_related('actor')
        q = self.request.query_params.get('q')
        if q:
            qs = qs.filter(Q(action__icontains=q) | Q(target__icontains=q))
        return qs[:500] if 'page' not in self.request.query_params else qs


# ── master lists ────────────────────────────────────────────────────────────

class DepartmentViewSet(HRModelViewSet):
    queryset = Department.objects.select_related('head')
    serializer_class = DepartmentSerializer
    audit_name = 'Department'

    def get_queryset(self):
        return super().get_queryset().annotate(
            employee_count=Count('employees', filter=~Q(employees__status='EXITED')))


class OfficeLocationViewSet(HRModelViewSet):
    queryset = OfficeLocation.objects.all()
    serializer_class = OfficeLocationSerializer
    audit_name = 'Office'


class HolidayViewSet(HRModelViewSet):
    queryset = Holiday.objects.all()
    serializer_class = HolidaySerializer
    audit_name = 'Holiday'

    def get_queryset(self):
        qs = super().get_queryset()
        year = self.request.query_params.get('year')
        return qs.filter(date__year=year) if year else qs


class LeaveTypeViewSet(HRModelViewSet):
    queryset = LeaveType.objects.all()
    serializer_class = LeaveTypeSerializer
    audit_name = 'Leave type'

    def get_queryset(self):
        services.hr_settings(self.request.tenant)   # first visit creates CL / SL / EL
        qs = super().get_queryset()
        return qs if self.request.query_params.get('all') else qs.filter(is_active=True)

    def perform_destroy(self, instance):
        if instance.requests.exists():
            instance.is_active = False
            instance.save(update_fields=['is_active'])
            services.audit(self.request, 'Leave type switched off', instance)
        else:
            super().perform_destroy(instance)


class LeaveAdjustmentViewSet(HRModelViewSet):
    permission_classes = MANAGER_ONLY
    queryset = LeaveAdjustment.objects.select_related('employee', 'leave_type')
    serializer_class = LeaveAdjustmentSerializer
    http_method_names = ['get', 'post', 'delete']
    audit_name = 'Leave adjustment'

    def get_queryset(self):
        qs = super().get_queryset()
        emp = self.request.query_params.get('employee')
        return qs.filter(employee_id=emp) if emp else qs

    def perform_create(self, serializer):
        obj = serializer.save(tenant=self.request.tenant, created_by=self.request.user)
        services.audit(self.request, 'Leave adjusted', obj.employee, f'{obj.days:+} {obj.leave_type.code} ({obj.year}) {obj.note}')

    @action(detail=False, methods=['post'])
    def carry_forward(self, request):
        year = int(request.data.get('year') or today().year)
        n = services.carry_forward(request.tenant, year, request.user)
        services.audit(request, 'Leave carried forward', f'{year - 1} -> {year}', f'{n} balances')
        return Response({'created': n})


# ── people ──────────────────────────────────────────────────────────────────

class EmployeeViewSet(HRModelViewSet):
    queryset = Employee.objects.select_related('department', 'office', 'reporting_manager', 'user')
    audit_name = 'Employee'

    def get_serializer_class(self):
        return EmployeeSerializer if self.hr.is_manager else EmployeeDirectorySerializer

    def get_queryset(self):
        qs = super().get_queryset()
        p = self.request.query_params
        st = p.get('status')
        if st and st != 'ALL':
            qs = qs.filter(status=st)
        elif not st and self.action == 'list':
            qs = qs.exclude(status='EXITED')
        for key in ('department', 'office', 'reporting_manager', 'work_mode'):
            if p.get(key):
                qs = qs.filter(**{key: p[key]})
        q = p.get('q')
        if q:
            qs = qs.filter(Q(first_name__icontains=q) | Q(last_name__icontains=q) | Q(employee_code__icontains=q)
                           | Q(designation__icontains=q) | Q(work_email__icontains=q) | Q(phone__icontains=q))
        return qs

    def retrieve(self, request, *args, **kwargs):
        obj = self.get_object()
        if self.hr.is_manager or (self.hr.employee and obj.pk == self.hr.employee.pk):
            return Response(EmployeeSerializer(obj, context=self.get_serializer_context()).data)
        return Response(EmployeeDirectorySerializer(obj).data)

    @transaction.atomic
    def perform_create(self, serializer):
        d = serializer.validated_data
        user = self._login_for(d)
        for k in LOGIN_FIELDS:
            d.pop(k, None)
        if not d.get('employee_code'):
            d['employee_code'] = services.next_employee_code(self.request.tenant)
        if 'punch_rule' not in self.request.data:
            d['punch_rule'] = services.hr_settings(self.request.tenant).default_punch_rule
        emp = serializer.save(tenant=self.request.tenant, user=user)
        services.add_checklist(emp, 'ONBOARDING')
        services.audit(self.request, 'Employee added', emp)

    def perform_update(self, serializer):
        for k in LOGIN_FIELDS:
            serializer.validated_data.pop(k, None)
        super().perform_update(serializer)

    def perform_destroy(self, instance):
        if instance.attendance.exists() or instance.leave_requests.exists():
            raise ValidationError('This employee has attendance or leave history. Mark them as exited instead.')
        services.audit(self.request, 'Employee deleted', instance)
        instance.delete()

    def _login_for(self, d):
        """Links an existing ERP login, or creates a new one, for a new / existing employee."""
        tenant = self.request.tenant
        if d.get('link_user_id'):
            tu = TenantUser.objects.filter(tenant=tenant, user_id=d['link_user_id']).select_related('user').first()
            if not tu:
                raise ValidationError({'link_user_id': 'This login is not part of the company.'})
            if Employee.objects.filter(user=tu.user).exists():
                raise ValidationError({'link_user_id': 'This login is already linked to an employee.'})
            return tu.user
        if d.get('create_login'):
            user = User.objects.create_user(
                username=d['new_username'].strip(), password=d['new_password'], email=d.get('work_email', ''),
                first_name=d.get('first_name', ''), last_name=d.get('last_name', ''))
            TenantUser.objects.create(user=user, tenant=tenant, role=d.get('new_role') or 'employee')
            return user
        return None

    @action(detail=False, methods=['get'], permission_classes=MANAGER_ONLY)
    def erp_logins(self, request):
        """ERP logins of this company and the employee each is linked to."""
        linked = dict(Employee.objects.filter(tenant=request.tenant, user__isnull=False).values_list('user_id', 'id'))
        rows = TenantUser.objects.filter(tenant=request.tenant).select_related('user').order_by('user__username')
        return Response([{
            'user_id': tu.user_id, 'username': tu.user.username, 'name': tu.user.get_full_name(),
            'email': tu.user.email, 'role': tu.role, 'is_active': tu.is_active, 'employee_id': linked.get(tu.user_id),
        } for tu in rows])

    @action(detail=False, methods=['post'], permission_classes=MANAGER_ONLY)
    @transaction.atomic
    def import_logins(self, request):
        """Creates an employee record for every active ERP login that has none yet."""
        tenant = request.tenant
        settings = services.hr_settings(tenant)
        linked = set(Employee.objects.filter(user__isnull=False).values_list('user_id', flat=True))
        created = 0
        for tu in TenantUser.objects.filter(tenant=tenant, is_active=True).select_related('user'):
            if tu.user_id in linked:
                continue
            u = tu.user
            emp = Employee.objects.create(
                tenant=tenant, user=u, employee_code=services.next_employee_code(tenant),
                first_name=u.first_name or u.username, last_name=u.last_name, work_email=u.email,
                date_of_joining=(u.date_joined.date() if u.date_joined else today()),
                punch_rule=settings.default_punch_rule)
            services.add_checklist(emp, 'ONBOARDING')
            created += 1
        if created:
            services.audit(request, 'Employees created from ERP logins', f'{created} employees')
        return Response({'created': created})

    @action(detail=True, methods=['post'], permission_classes=MANAGER_ONLY)
    @transaction.atomic
    def login(self, request, pk=None):
        """Give an employee an ERP login: {link_user_id} or {create_login: true, new_username, new_password, new_role}."""
        emp = self.get_object()
        if emp.user_id:
            raise ValidationError('This employee already has a login.')
        ser = EmployeeSerializer(emp, data=request.data, partial=True, context=self.get_serializer_context())
        ser.is_valid(raise_exception=True)
        data = dict(ser.validated_data, work_email=emp.work_email, first_name=emp.first_name, last_name=emp.last_name)
        user = self._login_for(data)
        if not user:
            raise ValidationError('Choose a login to link or create a new one.')
        emp.user = user
        emp.save(update_fields=['user', 'updated_at'])
        services.audit(request, 'ERP login linked', emp, user.username)
        return Response(EmployeeSerializer(emp, context=self.get_serializer_context()).data)

    @action(detail=True, methods=['get', 'post'], permission_classes=MANAGER_ONLY)
    def checklist(self, request, pk=None):
        emp = self.get_object()
        if request.method == 'POST':
            kind = request.data.get('kind')
            title = (request.data.get('title') or '').strip()
            if kind not in ('ONBOARDING', 'EXIT') or not title:
                raise ValidationError('Give a kind (ONBOARDING / EXIT) and a title.')
            ChecklistItem.objects.create(tenant=emp.tenant, employee=emp, kind=kind, title=title,
                                         sort_order=emp.checklist.filter(kind=kind).count())
        return Response(ChecklistItemSerializer(emp.checklist.select_related('done_by'), many=True).data)

    @action(detail=True, methods=['get'], permission_classes=MANAGER_ONLY)
    def overview(self, request, pk=None):
        """Everything on the employee profile page in one call."""
        emp = self.get_object()
        first, last = services.month_bounds(request.query_params.get('month'))
        book = services.DayBook(request.tenant, [emp], first, last)
        return Response({
            'employee': EmployeeSerializer(emp, context=self.get_serializer_context()).data,
            'month': first.strftime('%Y-%m'),
            'attendance_summary': book.summary(emp),
            'leave_balances': services.balances(emp),
            'recent_leave': list(emp.leave_requests.select_related('leave_type').values(
                'id', 'leave_type__name', 'start_date', 'end_date', 'days', 'status')[:10]),
            'assets': AssetSerializer(emp.assets.all(), many=True).data,
            'checklist': ChecklistItemSerializer(emp.checklist.select_related('done_by'), many=True).data,
            'resignations': ResignationSerializer(emp.resignations.all(), many=True).data,
            'reportees': EmployeeDirectorySerializer(
                emp.reportees.exclude(status='EXITED').select_related('department', 'office'), many=True).data,
        })

    @action(detail=True, methods=['post'], permission_classes=MANAGER_ONLY)
    @transaction.atomic
    def mark_exited(self, request, pk=None):
        emp = self.get_object()
        emp.status = 'EXITED'
        emp.date_of_exit = request.data.get('date_of_exit') or emp.date_of_exit or today()
        emp.exit_reason = (request.data.get('exit_reason') or emp.exit_reason or '')[:255]
        emp.save(update_fields=['status', 'date_of_exit', 'exit_reason', 'updated_at'])
        services.add_checklist(emp, 'EXIT')
        if request.data.get('disable_login', True) and emp.user_id:
            TenantUser.objects.filter(user_id=emp.user_id, tenant=emp.tenant).update(is_active=False)
        Asset.objects.filter(assigned_to=emp).update(assigned_to=None, assigned_on=None, status='AVAILABLE')
        services.audit(request, 'Employee exited', emp, str(emp.date_of_exit))
        return Response(EmployeeSerializer(emp, context=self.get_serializer_context()).data)

    @action(detail=True, methods=['post'], permission_classes=MANAGER_ONLY)
    def rejoin(self, request, pk=None):
        emp = self.get_object()
        emp.status, emp.date_of_exit, emp.exit_reason = 'ACTIVE', None, ''
        emp.save(update_fields=['status', 'date_of_exit', 'exit_reason', 'updated_at'])
        if emp.user_id:
            TenantUser.objects.filter(user_id=emp.user_id, tenant=emp.tenant).update(is_active=True)
        services.audit(request, 'Employee made active again', emp)
        return Response(EmployeeSerializer(emp, context=self.get_serializer_context()).data)

    @action(detail=False, methods=['post'], permission_classes=MANAGER_ONLY)
    def set_punch_rule(self, request):
        """Bulk: {ids: [..], punch_rule: OFFICE|ANYWHERE|NONE}."""
        rule = request.data.get('punch_rule')
        ids = request.data.get('ids') or []
        if rule not in dict(PUNCH_RULES) or not isinstance(ids, list):
            raise ValidationError('Choose employees and a punch rule.')
        n = Employee.objects.filter(tenant=request.tenant, pk__in=ids).update(punch_rule=rule)
        services.audit(request, 'Punch rule changed', f'{n} employees', rule)
        return Response({'updated': n})


class ChecklistItemViewSet(HRModelViewSet):
    permission_classes = MANAGER_ONLY
    queryset = ChecklistItem.objects.select_related('done_by')
    serializer_class = ChecklistItemSerializer
    http_method_names = ['patch', 'delete']

    def perform_update(self, serializer):
        done = serializer.validated_data.get('is_done')
        if done is True and not serializer.instance.is_done:
            serializer.save(done_at=timezone.now(), done_by=self.request.user)
        elif done is False:
            serializer.save(done_at=None, done_by=None)
        else:
            serializer.save()


class ResignationViewSet(HRModelViewSet):
    """Employees resign for themselves; HR managers accept or reject."""
    permission_classes = [IsAuthenticated, IsTenantMember]
    queryset = Resignation.objects.select_related('employee', 'decided_by')
    serializer_class = ResignationSerializer
    http_method_names = ['get', 'post']

    def get_queryset(self):
        qs = super().get_queryset()
        if not self.hr.is_manager or self.request.query_params.get('mine'):
            qs = qs.filter(employee=self.hr.employee) if self.hr.employee else qs.none()
        st = self.request.query_params.get('status')
        return qs.filter(status=st) if st else qs

    def perform_create(self, serializer):
        emp = self.hr.employee
        if not emp:
            raise ValidationError('Your HR profile is not set up yet. Please ask HR.')
        if emp.resignations.filter(status__in=('PENDING', 'APPROVED')).exists() or emp.status != 'ACTIVE':
            raise ValidationError('You already have a resignation in progress.')
        obj = serializer.save(tenant=self.request.tenant, employee=emp)
        services.audit(self.request, 'Resignation submitted', emp, str(obj.requested_last_day))

    def _pending(self):
        obj = self.get_object()
        if obj.status != 'PENDING':
            raise ValidationError('This resignation is already decided.')
        return obj

    @action(detail=True, methods=['post'], permission_classes=MANAGER_ONLY)
    @transaction.atomic
    def approve(self, request, pk=None):
        obj = self._pending()
        obj.status = 'APPROVED'
        obj.approved_last_day = request.data.get('last_day') or obj.requested_last_day
        obj.decision_note = (request.data.get('note') or '')[:255]
        obj.decided_by, obj.decided_at = request.user, timezone.now()
        obj.save()
        emp = obj.employee
        emp.status, emp.date_of_exit, emp.exit_reason = 'ON_NOTICE', obj.approved_last_day, 'Resigned'
        emp.save(update_fields=['status', 'date_of_exit', 'exit_reason', 'updated_at'])
        services.add_checklist(emp, 'EXIT')
        emp.checklist.filter(kind='EXIT', sort_order=0).update(is_done=True, done_at=timezone.now(), done_by=request.user)
        services.audit(request, 'Resignation accepted', emp, str(obj.approved_last_day))
        return Response(self.get_serializer(obj).data)

    @action(detail=True, methods=['post'], permission_classes=MANAGER_ONLY)
    def reject(self, request, pk=None):
        obj = self._pending()
        obj.status, obj.decision_note = 'REJECTED', (request.data.get('note') or '')[:255]
        obj.decided_by, obj.decided_at = request.user, timezone.now()
        obj.save()
        services.audit(request, 'Resignation rejected', obj.employee)
        return Response(self.get_serializer(obj).data)

    @action(detail=True, methods=['post'])
    def withdraw(self, request, pk=None):
        obj = self._pending()
        if not self.hr.employee or obj.employee_id != self.hr.employee.pk:
            raise PermissionDenied('Only the employee can withdraw their resignation.')
        obj.status = 'CANCELLED'
        obj.save(update_fields=['status'])
        services.audit(request, 'Resignation withdrawn', obj.employee)
        return Response(self.get_serializer(obj).data)


class AssetViewSet(HRModelViewSet):
    queryset = Asset.objects.select_related('assigned_to')
    serializer_class = AssetSerializer
    audit_name = 'Asset'

    def get_queryset(self):
        qs = super().get_queryset()
        if not self.hr.is_manager or self.request.query_params.get('mine'):
            return qs.filter(assigned_to=self.hr.employee) if self.hr.employee else qs.none()
        p = self.request.query_params
        if p.get('status'):
            qs = qs.filter(status=p['status'])
        if p.get('employee'):
            qs = qs.filter(assigned_to_id=p['employee'])
        if p.get('q'):
            qs = qs.filter(Q(name__icontains=p['q']) | Q(asset_tag__icontains=p['q']) | Q(serial_number__icontains=p['q']))
        return qs

    def perform_create(self, serializer):
        assigned = serializer.validated_data.get('assigned_to')
        obj = serializer.save(tenant=self.request.tenant, status='ASSIGNED' if assigned else 'AVAILABLE',
                              assigned_on=today() if assigned else None)
        services.audit(self.request, 'Asset added', obj)

    def perform_update(self, serializer):
        inst = serializer.instance
        extra = {}
        if 'assigned_to' in serializer.validated_data:
            new = serializer.validated_data['assigned_to']
            if new and new.pk != inst.assigned_to_id:
                extra = {'status': 'ASSIGNED', 'assigned_on': today()}
            elif not new and inst.status == 'ASSIGNED':
                extra = {'status': 'AVAILABLE', 'assigned_on': None}
        obj = serializer.save(**extra)
        services.audit(self.request, 'Asset changed', obj, obj.assigned_to.full_name if obj.assigned_to else 'returned')

    @action(detail=True, methods=['post'], permission_classes=MANAGER_ONLY)
    def retire(self, request, pk=None):
        obj = self.get_object()
        obj.status, obj.assigned_to, obj.assigned_on = 'RETIRED', None, None
        obj.save()
        services.audit(request, 'Asset retired', obj)
        return Response(self.get_serializer(obj).data)
