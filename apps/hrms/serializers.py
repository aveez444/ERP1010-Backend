from django.contrib.auth.models import User
from rest_framework import serializers

from apps.accounts.models import TenantUser

from .access import ist_time
from .models import (
    Asset, AttendanceCorrection, AttendanceRecord, ChecklistItem, Department, Employee, HRAuditLog,
    HRSettings, Holiday, LeaveAdjustment, LeaveRequest, LeaveType, OfficeLocation, Resignation,
)


def _name(user):
    if not user:
        return ''
    return user.get_full_name() or user.username


class TenantScopedMixin:
    """Rejects foreign keys that point at another company's rows."""

    tenant_fk_fields = ()

    def validate(self, attrs):
        attrs = super().validate(attrs)
        tenant = self.context['request'].tenant
        for f in self.tenant_fk_fields:
            obj = attrs.get(f)
            if obj is not None and obj.tenant_id != tenant.pk:
                raise serializers.ValidationError({f: 'Not found.'})
        return attrs


class HRSettingsSerializer(serializers.ModelSerializer):
    class Meta:
        model = HRSettings
        exclude = ('id', 'tenant')

    def validate_work_days(self, v):
        if not isinstance(v, list) or not all(isinstance(d, int) and 0 <= d <= 6 for d in v):
            raise serializers.ValidationError('Use a list of weekday numbers 0 (Mon) to 6 (Sun).')
        return sorted(set(v))


class DepartmentSerializer(TenantScopedMixin, serializers.ModelSerializer):
    tenant_fk_fields = ('head',)
    head_name = serializers.CharField(source='head.full_name', read_only=True, default='')
    employee_count = serializers.IntegerField(read_only=True, default=0)

    class Meta:
        model = Department
        fields = ('id', 'name', 'head', 'head_name', 'employee_count')

    def validate_name(self, v):
        qs = Department.objects.filter(tenant=self.context['request'].tenant, name__iexact=v.strip())
        if self.instance:
            qs = qs.exclude(pk=self.instance.pk)
        if qs.exists():
            raise serializers.ValidationError('A department with this name already exists.')
        return v.strip()


class OfficeLocationSerializer(serializers.ModelSerializer):
    class Meta:
        model = OfficeLocation
        fields = ('id', 'name', 'address', 'latitude', 'longitude', 'radius_m')


class EmployeeDirectorySerializer(serializers.ModelSerializer):
    """What any colleague may see."""
    full_name = serializers.CharField(read_only=True)
    department_name = serializers.CharField(source='department.name', read_only=True, default='')
    office_name = serializers.CharField(source='office.name', read_only=True, default='')
    reporting_manager_name = serializers.CharField(source='reporting_manager.full_name', read_only=True, default='')

    class Meta:
        model = Employee
        fields = ('id', 'employee_code', 'full_name', 'first_name', 'last_name', 'designation', 'department',
                  'department_name', 'office', 'office_name', 'reporting_manager', 'reporting_manager_name',
                  'work_email', 'phone', 'work_mode', 'status')


class EmployeeSerializer(TenantScopedMixin, EmployeeDirectorySerializer):
    """Full record, for HR managers and the employee themself."""
    tenant_fk_fields = ('department', 'office', 'reporting_manager')
    username = serializers.CharField(source='user.username', read_only=True, default='')
    login_role = serializers.SerializerMethodField()
    login_active = serializers.SerializerMethodField()

    # Write-only helpers for creating / linking an ERP login together with the employee.
    link_user_id = serializers.IntegerField(write_only=True, required=False, allow_null=True)
    create_login = serializers.BooleanField(write_only=True, required=False, default=False)
    new_username = serializers.CharField(write_only=True, required=False, allow_blank=True)
    new_password = serializers.CharField(write_only=True, required=False, allow_blank=True)
    new_role = serializers.ChoiceField(choices=TenantUser.ROLE_CHOICES, write_only=True, required=False, default='employee')

    class Meta:
        model = Employee
        exclude = ('tenant', 'user')
        read_only_fields = ('status', 'date_of_exit', 'exit_reason', 'created_at', 'updated_at')
        extra_kwargs = {'employee_code': {'required': False, 'allow_blank': True}}

    def _tenant_user(self, obj):
        cache = self.context.setdefault('_tu_cache', {})
        if obj.user_id not in cache:
            cache[obj.user_id] = TenantUser.objects.filter(user_id=obj.user_id, tenant_id=obj.tenant_id).first() \
                if obj.user_id else None
        return cache[obj.user_id]

    def get_login_role(self, obj):
        tu = self._tenant_user(obj)
        return tu.role if tu else None

    def get_login_active(self, obj):
        tu = self._tenant_user(obj)
        return bool(tu and tu.is_active)

    def validate_employee_code(self, v):
        v = (v or '').strip()
        if not v:
            return v
        qs = Employee.objects.filter(tenant=self.context['request'].tenant, employee_code__iexact=v)
        if self.instance:
            qs = qs.exclude(pk=self.instance.pk)
        if qs.exists():
            raise serializers.ValidationError('This employee code is already used.')
        return v

    def validate(self, attrs):
        attrs = super().validate(attrs)
        rm = attrs.get('reporting_manager')
        if self.instance and rm and rm.pk == self.instance.pk:
            raise serializers.ValidationError({'reporting_manager': 'An employee cannot report to themself.'})
        if self.instance and rm:
            seen, cur = set(), rm
            while cur is not None and cur.pk not in seen:
                if cur.pk == self.instance.pk:
                    raise serializers.ValidationError({'reporting_manager': 'This would create a reporting loop.'})
                seen.add(cur.pk)
                cur = cur.reporting_manager
        if attrs.get('create_login'):
            uname = (attrs.get('new_username') or '').strip()
            if not uname or len(attrs.get('new_password') or '') < 8:
                raise serializers.ValidationError({'new_username': 'Username and a password of 8+ characters are needed.'})
            if User.objects.filter(username__iexact=uname).exists():
                raise serializers.ValidationError({'new_username': 'This username is already taken.'})
        return attrs


class EmployeeSelfUpdateSerializer(serializers.ModelSerializer):
    """Fields an employee may change on their own profile."""

    class Meta:
        model = Employee
        fields = ('phone', 'personal_email', 'address', 'blood_group', 'emergency_contact_name', 'emergency_contact_phone')


class ChecklistItemSerializer(serializers.ModelSerializer):
    done_by_name = serializers.SerializerMethodField()

    class Meta:
        model = ChecklistItem
        fields = ('id', 'employee', 'kind', 'title', 'sort_order', 'is_done', 'done_at', 'done_by_name')
        read_only_fields = ('employee', 'kind', 'done_at')

    def get_done_by_name(self, obj):
        return _name(obj.done_by)


class ResignationSerializer(serializers.ModelSerializer):
    employee_name = serializers.CharField(source='employee.full_name', read_only=True)
    employee_code = serializers.CharField(source='employee.employee_code', read_only=True)
    decided_by_name = serializers.SerializerMethodField()

    class Meta:
        model = Resignation
        fields = ('id', 'employee', 'employee_name', 'employee_code', 'reason', 'requested_last_day',
                  'approved_last_day', 'status', 'decided_by_name', 'decided_at', 'decision_note', 'created_at')
        read_only_fields = ('employee', 'approved_last_day', 'status', 'decided_at', 'decision_note')

    def get_decided_by_name(self, obj):
        return _name(obj.decided_by)


class AssetSerializer(TenantScopedMixin, serializers.ModelSerializer):
    tenant_fk_fields = ('assigned_to',)
    assigned_to_name = serializers.CharField(source='assigned_to.full_name', read_only=True, default='')

    class Meta:
        model = Asset
        exclude = ('tenant',)
        read_only_fields = ('status', 'assigned_on')


class HolidaySerializer(serializers.ModelSerializer):
    class Meta:
        model = Holiday
        fields = ('id', 'date', 'name', 'is_optional')


class LeaveTypeSerializer(serializers.ModelSerializer):
    class Meta:
        model = LeaveType
        exclude = ('tenant',)

    def validate_code(self, v):
        v = v.strip().upper()
        qs = LeaveType.objects.filter(tenant=self.context['request'].tenant, code=v)
        if self.instance:
            qs = qs.exclude(pk=self.instance.pk)
        if qs.exists():
            raise serializers.ValidationError('This code is already used.')
        return v


class LeaveRequestSerializer(TenantScopedMixin, serializers.ModelSerializer):
    tenant_fk_fields = ('leave_type',)
    employee_name = serializers.CharField(source='employee.full_name', read_only=True)
    employee_code = serializers.CharField(source='employee.employee_code', read_only=True)
    leave_type_name = serializers.CharField(source='leave_type.name', read_only=True)
    decided_by_name = serializers.SerializerMethodField()
    can_decide = serializers.SerializerMethodField()

    class Meta:
        model = LeaveRequest
        fields = ('id', 'employee', 'employee_name', 'employee_code', 'leave_type', 'leave_type_name',
                  'start_date', 'end_date', 'half_day', 'days', 'reason', 'status', 'decided_by_name',
                  'decided_at', 'decision_note', 'created_at', 'can_decide')
        read_only_fields = ('employee', 'days', 'status', 'decided_at', 'decision_note')

    def get_decided_by_name(self, obj):
        return _name(obj.decided_by)

    def get_can_decide(self, obj):
        ctx = self.context.get('hr')
        return bool(ctx and obj.status == 'PENDING' and ctx.can_approve_for(obj.employee))

    def validate(self, attrs):
        attrs = super().validate(attrs)
        s, e = attrs['start_date'], attrs['end_date']
        if e < s:
            raise serializers.ValidationError({'end_date': 'End date is before start date.'})
        if attrs.get('half_day'):
            if s != e:
                raise serializers.ValidationError({'half_day': 'Half day leave must be a single day.'})
            if not attrs['leave_type'].allow_half_day:
                raise serializers.ValidationError({'half_day': 'This leave type does not allow half days.'})
        return attrs


class LeaveAdjustmentSerializer(TenantScopedMixin, serializers.ModelSerializer):
    tenant_fk_fields = ('employee', 'leave_type')
    employee_name = serializers.CharField(source='employee.full_name', read_only=True)
    leave_type_name = serializers.CharField(source='leave_type.name', read_only=True)

    class Meta:
        model = LeaveAdjustment
        fields = ('id', 'employee', 'employee_name', 'leave_type', 'leave_type_name', 'year', 'days', 'note', 'created_at')


class AttendanceRecordSerializer(serializers.ModelSerializer):
    employee_name = serializers.CharField(source='employee.full_name', read_only=True)
    in_time = serializers.SerializerMethodField()
    out_time = serializers.SerializerMethodField()

    class Meta:
        model = AttendanceRecord
        fields = ('id', 'employee', 'employee_name', 'date', 'punch_in', 'punch_out', 'in_time', 'out_time',
                  'in_lat', 'in_lng', 'out_lat', 'out_lng', 'in_distance_m', 'source', 'note')

    def get_in_time(self, obj):
        return ist_time(obj.punch_in)

    def get_out_time(self, obj):
        return ist_time(obj.punch_out)


class AttendanceCorrectionSerializer(serializers.ModelSerializer):
    employee_name = serializers.CharField(source='employee.full_name', read_only=True)
    decided_by_name = serializers.SerializerMethodField()
    can_decide = serializers.SerializerMethodField()

    class Meta:
        model = AttendanceCorrection
        fields = ('id', 'employee', 'employee_name', 'date', 'punch_in', 'punch_out', 'reason', 'status',
                  'decided_by_name', 'decided_at', 'created_at', 'can_decide')
        read_only_fields = ('employee', 'status', 'decided_at')

    def get_decided_by_name(self, obj):
        return _name(obj.decided_by)

    def get_can_decide(self, obj):
        ctx = self.context.get('hr')
        return bool(ctx and obj.status == 'PENDING' and ctx.can_approve_for(obj.employee))

    def validate(self, attrs):
        from .access import today
        if attrs['date'] > today():
            raise serializers.ValidationError({'date': 'You cannot correct a future day.'})
        if attrs['punch_out'] <= attrs['punch_in']:
            raise serializers.ValidationError({'punch_out': 'Out time must be after in time.'})
        return attrs


class HRAuditLogSerializer(serializers.ModelSerializer):
    actor_name = serializers.SerializerMethodField()

    class Meta:
        model = HRAuditLog
        fields = ('id', 'actor_name', 'action', 'target', 'detail', 'created_at')

    def get_actor_name(self, obj):
        return _name(obj.actor)
