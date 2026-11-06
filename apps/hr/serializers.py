"""Serializers. Every related-record field is limited to the caller's company (no cross-company references)."""
from rest_framework import serializers

from . import models as m


class TenantScoped(serializers.ModelSerializer):
    """Limits every related-record dropdown to the company of the request."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        req = self.context.get('request')
        tenant = getattr(req, 'tenant', None)
        if tenant is None:
            return
        for f in self.fields.values():
            target = getattr(f, 'child_relation', f)
            qs = getattr(target, 'queryset', None)
            if qs is not None and hasattr(qs.model, 'tenant_id'):
                target.queryset = qs.filter(tenant=tenant)


def mask(v, keep=4):
    v = v or ''
    return ('•' * max(0, len(v) - keep) + v[-keep:]) if v else ''


# ─── organisation ───

class DepartmentSer(TenantScoped):
    head_name = serializers.CharField(source='head.full_name', read_only=True, default='')
    parent_name = serializers.CharField(source='parent.name', read_only=True, default='')
    headcount = serializers.SerializerMethodField()

    class Meta:
        model = m.Department
        exclude = ('tenant',)

    def get_headcount(self, o):
        return o.employees.filter(status__in=('ACTIVE', 'ON_NOTICE')).count()


class DesignationSer(TenantScoped):
    department_name = serializers.CharField(source='department.name', read_only=True, default='')

    class Meta:
        model = m.Designation
        exclude = ('tenant',)


class GradeSer(TenantScoped):
    class Meta:
        model = m.Grade
        exclude = ('tenant',)


class LocationSer(TenantScoped):
    headcount = serializers.SerializerMethodField()

    class Meta:
        model = m.WorkLocation
        exclude = ('tenant',)

    def get_headcount(self, o):
        return o.employees.filter(status__in=('ACTIVE', 'ON_NOTICE')).count()


class ShiftSer(TenantScoped):
    class Meta:
        model = m.Shift
        exclude = ('tenant',)


class HolidaySer(TenantScoped):
    location_name = serializers.CharField(source='location.name', read_only=True, default='')

    class Meta:
        model = m.Holiday
        exclude = ('tenant',)


# ─── employees ───

class EmployeeListSer(serializers.ModelSerializer):
    full_name = serializers.CharField(read_only=True)
    department_name = serializers.CharField(source='department.name', read_only=True, default='')
    designation_name = serializers.CharField(source='designation.name', read_only=True, default='')
    location_name = serializers.CharField(source='location.name', read_only=True, default='')
    manager_name = serializers.CharField(source='reporting_manager.full_name', read_only=True, default='')
    status_label = serializers.CharField(source='get_status_display', read_only=True)
    work_mode_label = serializers.CharField(source='get_work_mode_display', read_only=True)
    punch_rule_label = serializers.CharField(source='get_punch_rule_display', read_only=True)
    photo_url = serializers.SerializerMethodField()
    has_login = serializers.SerializerMethodField()

    class Meta:
        model = m.Employee
        fields = ('id', 'employee_code', 'full_name', 'first_name', 'last_name', 'department', 'department_name', 'designation',
                  'designation_name', 'location', 'location_name', 'reporting_manager', 'manager_name', 'status', 'status_label',
                  'work_mode', 'work_mode_label', 'employment_type', 'date_of_joining', 'date_of_exit', 'work_email', 'phone',
                  'photo_url', 'gender', 'has_login', 'grade', 'punch_rule', 'punch_rule_label')

    def get_photo_url(self, o):
        return o.photo.url if o.photo else None

    def get_has_login(self, o):
        return bool(o.user_id)


SENSITIVE = ('pan', 'aadhaar', 'uan', 'pf_number', 'esi_number', 'bank_account', 'bank_ifsc')


class EmployeeSer(TenantScoped):
    full_name = serializers.CharField(read_only=True)
    department_name = serializers.CharField(source='department.name', read_only=True, default='')
    designation_name = serializers.CharField(source='designation.name', read_only=True, default='')
    grade_code = serializers.CharField(source='grade.code', read_only=True, default='')
    location_name = serializers.CharField(source='location.name', read_only=True, default='')
    manager_name = serializers.CharField(source='reporting_manager.full_name', read_only=True, default='')
    shift_name = serializers.CharField(source='shift.name', read_only=True, default='')
    status_label = serializers.CharField(source='get_status_display', read_only=True)
    punch_rule_label = serializers.CharField(source='get_punch_rule_display', read_only=True)
    username = serializers.CharField(source='user.username', read_only=True, default='')
    photo_url = serializers.SerializerMethodField()
    reportees = serializers.SerializerMethodField()

    class Meta:
        model = m.Employee
        exclude = ('tenant',)
        read_only_fields = ('user', 'photo', 'created_at', 'updated_at')
        extra_kwargs = {'employee_code': {'required': False, 'allow_blank': True}}   # empty = next number (people.create_employee)

    def get_photo_url(self, o):
        return o.photo.url if o.photo else None

    def get_reportees(self, o):
        return [{'id': r.id, 'name': r.full_name, 'designation': r.designation.name if r.designation_id else ''}
                for r in o.reportees.filter(status__in=('ACTIVE', 'ON_NOTICE', 'ONBOARDING')).select_related('designation')]

    def to_representation(self, o):
        data = super().to_representation(o)
        if not self.context.get('show_sensitive'):
            for f in SENSITIVE:
                data[f] = mask(data.get(f))
            data['sensitive_masked'] = True
        return data

    def validate(self, attrs):
        if self.instance and not attrs.get('employee_code', True):
            raise serializers.ValidationError({'employee_code': 'An existing employee must keep a code.'})
        mgr = attrs.get('reporting_manager')
        if mgr and self.instance and mgr.id == self.instance.id:
            raise serializers.ValidationError({'reporting_manager': 'Someone cannot report to themselves.'})
        pan = attrs.get('pan')
        if pan:
            attrs['pan'] = pan.upper().strip()
            import re
            if not re.fullmatch(r'[A-Z]{5}[0-9]{4}[A-Z]', attrs['pan']):
                raise serializers.ValidationError({'pan': 'PAN looks wrong — it should be like ABCDE1234F.'})
        ifsc = attrs.get('bank_ifsc')
        if ifsc:
            attrs['bank_ifsc'] = ifsc.upper().strip()
        aad = attrs.get('aadhaar')
        if aad:
            attrs['aadhaar'] = aad.replace(' ', '')
            if not (attrs['aadhaar'].isdigit() and len(attrs['aadhaar']) == 12):
                raise serializers.ValidationError({'aadhaar': 'Aadhaar has 12 digits.'})
        return attrs


class DocumentSer(TenantScoped):
    kind_label = serializers.CharField(source='get_kind_display', read_only=True)
    uploaded_by_name = serializers.SerializerMethodField()
    file_url = serializers.SerializerMethodField()

    class Meta:
        model = m.EmployeeDocument
        exclude = ('tenant',)
        read_only_fields = ('uploaded_by', 'employee')

    def get_uploaded_by_name(self, o):
        return (o.uploaded_by.get_full_name() or o.uploaded_by.username) if o.uploaded_by_id else ''

    def get_file_url(self, o):
        return o.file.url if o.file else None


class EventSer(serializers.ModelSerializer):
    kind_label = serializers.CharField(source='get_kind_display', read_only=True)
    by = serializers.SerializerMethodField()

    class Meta:
        model = m.EmploymentEvent
        exclude = ('tenant',)

    def get_by(self, o):
        return (o.created_by.get_full_name() or o.created_by.username) if o.created_by_id else ''


# ─── time & leave ───

class AttendanceSer(serializers.ModelSerializer):
    status_label = serializers.CharField(source='get_status_display', read_only=True)
    employee_name = serializers.CharField(source='employee.full_name', read_only=True)
    leave_name = serializers.CharField(source='leave_type.name', read_only=True, default='')

    class Meta:
        model = m.Attendance
        exclude = ('tenant',)


class PunchSer(serializers.ModelSerializer):
    location_name = serializers.CharField(source='location.name', read_only=True, default='')

    class Meta:
        model = m.AttendancePunch
        exclude = ('tenant', 'device')


class RegularisationSer(TenantScoped):
    employee_name = serializers.CharField(source='employee.full_name', read_only=True)
    status_label = serializers.CharField(source='get_status_display', read_only=True)
    reason_label = serializers.CharField(source='get_reason_kind_display', read_only=True)
    approver_name = serializers.SerializerMethodField()

    class Meta:
        model = m.Regularisation
        exclude = ('tenant',)
        read_only_fields = ('employee', 'status', 'approver', 'decided_at', 'decision_note')

    def get_approver_name(self, o):
        return (o.approver.get_full_name() or o.approver.username) if o.approver_id else ''


class LeaveTypeSer(TenantScoped):
    class Meta:
        model = m.LeaveType
        exclude = ('tenant',)


class LeaveRequestSer(TenantScoped):
    employee_name = serializers.CharField(source='employee.full_name', read_only=True)
    employee_code = serializers.CharField(source='employee.employee_code', read_only=True)
    leave_name = serializers.CharField(source='leave_type.name', read_only=True)
    leave_color = serializers.CharField(source='leave_type.color', read_only=True)
    status_label = serializers.CharField(source='get_status_display', read_only=True)
    approver_name = serializers.SerializerMethodField()
    handover_name = serializers.CharField(source='handover_to.full_name', read_only=True, default='')
    attachment_url = serializers.SerializerMethodField()

    class Meta:
        model = m.LeaveRequest
        exclude = ('tenant',)

    def get_approver_name(self, o):
        return (o.approver.get_full_name() or o.approver.username) if o.approver_id else ''

    def get_attachment_url(self, o):
        return o.attachment.url if o.attachment else None


class LeaveLedgerSer(serializers.ModelSerializer):
    leave_name = serializers.CharField(source='leave_type.name', read_only=True)
    kind_label = serializers.CharField(source='get_kind_display', read_only=True)

    class Meta:
        model = m.LeaveLedger
        exclude = ('tenant',)


# ─── payroll ───

class ComponentSer(TenantScoped):
    kind_label = serializers.CharField(source='get_kind_display', read_only=True)
    calc_label = serializers.CharField(source='get_calc_display', read_only=True)

    class Meta:
        model = m.SalaryComponent
        exclude = ('tenant',)


class StructureLineSer(serializers.ModelSerializer):
    component_code = serializers.CharField(source='component.code', read_only=True)
    component_name = serializers.CharField(source='component.name', read_only=True)

    class Meta:
        model = m.StructureLine
        fields = ('id', 'component', 'component_code', 'component_name', 'calc', 'value', 'order')


class StructureSer(TenantScoped):
    lines = StructureLineSer(many=True, read_only=True)

    class Meta:
        model = m.SalaryStructure
        exclude = ('tenant',)


class SalarySer(serializers.ModelSerializer):
    structure_name = serializers.CharField(source='structure.name', read_only=True)
    reason_label = serializers.CharField(source='get_reason_display', read_only=True)
    by = serializers.SerializerMethodField()

    class Meta:
        model = m.EmployeeSalary
        exclude = ('tenant',)

    def get_by(self, o):
        return (o.created_by.get_full_name() or o.created_by.username) if o.created_by_id else ''


class RunSer(serializers.ModelSerializer):
    status_label = serializers.CharField(source='get_status_display', read_only=True)
    period_label = serializers.CharField(read_only=True)
    calculated_by_name = serializers.SerializerMethodField()
    approved_by_name = serializers.SerializerMethodField()

    class Meta:
        model = m.PayrollRun
        exclude = ('tenant',)

    def get_calculated_by_name(self, o):
        return (o.calculated_by.get_full_name() or o.calculated_by.username) if o.calculated_by_id else ''

    def get_approved_by_name(self, o):
        return (o.approved_by.get_full_name() or o.approved_by.username) if o.approved_by_id else ''


class PayslipSer(serializers.ModelSerializer):
    employee_name = serializers.CharField(source='employee.full_name', read_only=True)
    employee_code = serializers.CharField(source='employee.employee_code', read_only=True)
    period_label = serializers.CharField(source='run.period_label', read_only=True)
    year = serializers.IntegerField(source='run.year', read_only=True)
    month = serializers.IntegerField(source='run.month', read_only=True)
    run_status = serializers.CharField(source='run.status', read_only=True)

    class Meta:
        model = m.Payslip
        exclude = ('tenant',)


class PayslipListSer(serializers.ModelSerializer):
    employee_name = serializers.CharField(source='employee.full_name', read_only=True)
    employee_code = serializers.CharField(source='employee.employee_code', read_only=True)
    department = serializers.SerializerMethodField()
    tds = serializers.SerializerMethodField()

    class Meta:
        model = m.Payslip
        fields = ('id', 'employee', 'employee_name', 'employee_code', 'department', 'paid_days', 'lop_days', 'gross',
                  'total_deductions', 'net_pay', 'on_hold', 'hold_reason', 'tds', 'days_in_period')

    def get_department(self, o):
        return (o.snapshot or {}).get('department', '')

    def get_tds(self, o):
        return next((d['amount'] for d in o.deductions if d.get('code') == 'TDS'), '0')


class InputSer(TenantScoped):
    employee_name = serializers.CharField(source='employee.full_name', read_only=True)
    component_name = serializers.CharField(source='component.name', read_only=True, default='')

    class Meta:
        model = m.PayrollInput
        exclude = ('tenant',)
        read_only_fields = ('run',)


class LoanSer(TenantScoped):
    employee_name = serializers.CharField(source='employee.full_name', read_only=True)
    status_label = serializers.CharField(source='get_status_display', read_only=True)
    kind_label = serializers.CharField(source='get_kind_display', read_only=True)
    repayments = serializers.SerializerMethodField()

    class Meta:
        model = m.Loan
        exclude = ('tenant',)
        read_only_fields = ('status', 'approved_by', 'balance')

    def get_repayments(self, o):
        return [{'date': str(r.date), 'amount': str(r.amount), 'note': r.note} for r in o.repayments.order_by('date')]


class ExpenseLineSer(serializers.ModelSerializer):
    category_label = serializers.CharField(source='get_category_display', read_only=True)
    receipt_url = serializers.SerializerMethodField()

    class Meta:
        model = m.ExpenseLine
        fields = '__all__'
        read_only_fields = ('claim', 'approved_amount', 'field_day', 'system_note')

    def get_receipt_url(self, o):
        return o.receipt.url if o.receipt else None


class ExpenseSer(TenantScoped):
    employee_name = serializers.CharField(source='employee.full_name', read_only=True)
    status_label = serializers.CharField(source='get_status_display', read_only=True)
    lines = ExpenseLineSer(many=True, read_only=True)

    class Meta:
        model = m.ExpenseClaim
        exclude = ('tenant',)
        read_only_fields = ('claim_no', 'employee', 'status', 'total', 'approved_total', 'manager_approver', 'hr_approver',
                            'submitted_at', 'decided_at', 'paid_in_run', 'paid_on', 'auto_month')


class DeclarationSer(serializers.ModelSerializer):
    employee_name = serializers.CharField(source='employee.full_name', read_only=True)

    class Meta:
        model = m.TaxDeclaration
        exclude = ('tenant',)
        read_only_fields = ('employee', 'status', 'verified_by')


class SettlementSer(serializers.ModelSerializer):
    employee_name = serializers.CharField(source='employee.full_name', read_only=True)
    status_label = serializers.CharField(source='get_status_display', read_only=True)

    class Meta:
        model = m.Settlement
        exclude = ('tenant',)
        read_only_fields = ('total_earnings', 'total_deductions', 'net_amount', 'status', 'approved_by')


# ─── performance ───

class CycleSer(TenantScoped):
    status_label = serializers.CharField(source='get_status_display', read_only=True)
    kind_label = serializers.CharField(source='get_kind_display', read_only=True)
    appraisals = serializers.SerializerMethodField()

    class Meta:
        model = m.ReviewCycle
        exclude = ('tenant',)

    def get_appraisals(self, o):
        from collections import Counter
        c = Counter(o.appraisals.values_list('status', flat=True))
        return {'total': sum(c.values()), **c}


class CheckInSer(serializers.ModelSerializer):
    by = serializers.SerializerMethodField()

    class Meta:
        model = m.GoalCheckIn
        exclude = ('tenant',)

    def get_by(self, o):
        return (o.created_by.get_full_name() or o.created_by.username) if o.created_by_id else 'System'


class GoalSer(TenantScoped):
    employee_name = serializers.CharField(source='employee.full_name', read_only=True, default='')
    department_name = serializers.CharField(source='department.name', read_only=True, default='')
    parent_title = serializers.CharField(source='parent.title', read_only=True, default='')
    cycle_name = serializers.CharField(source='cycle.name', read_only=True, default='')
    status_label = serializers.CharField(source='get_status_display', read_only=True)
    health_label = serializers.CharField(source='get_health_display', read_only=True)
    source_label = serializers.CharField(source='get_source_display', read_only=True)
    expected = serializers.SerializerMethodField()
    children_count = serializers.SerializerMethodField()

    class Meta:
        model = m.Goal
        exclude = ('tenant',)
        read_only_fields = ('status', 'progress', 'health', 'approved_by', 'created_by', 'last_checkin_at', 'manager_rating', 'manager_comment')

    def get_expected(self, o):
        from .performance import expected_pct
        return str(expected_pct(o))

    def get_children_count(self, o):
        return o.children.exclude(status='CANCELLED').count()

    def validate(self, attrs):
        start = attrs.get('start_date', getattr(self.instance, 'start_date', None))
        due = attrs.get('due_date', getattr(self.instance, 'due_date', None))
        if start and due and due < start:
            raise serializers.ValidationError({'due_date': 'The due date is before the start date.'})
        parent = attrs.get('parent')
        if parent and self.instance and parent.id == self.instance.id:
            raise serializers.ValidationError({'parent': 'A goal cannot support itself.'})
        return attrs


class CompetencySer(TenantScoped):
    class Meta:
        model = m.Competency
        exclude = ('tenant',)


class AppraisalSer(serializers.ModelSerializer):
    employee_name = serializers.CharField(source='employee.full_name', read_only=True)
    employee_code = serializers.CharField(source='employee.employee_code', read_only=True)
    designation = serializers.CharField(source='employee.designation.name', read_only=True, default='')
    department = serializers.CharField(source='employee.department.name', read_only=True, default='')
    reviewer_name = serializers.CharField(source='reviewer.full_name', read_only=True, default='')
    cycle_name = serializers.CharField(source='cycle.name', read_only=True)
    status_label = serializers.CharField(source='get_status_display', read_only=True)

    class Meta:
        model = m.Appraisal
        exclude = ('tenant',)


class FeedbackSer(TenantScoped):
    giver_name = serializers.CharField(source='giver.full_name', read_only=True)
    receiver_name = serializers.CharField(source='receiver.full_name', read_only=True)
    kind_label = serializers.CharField(source='get_kind_display', read_only=True)
    badge_label = serializers.CharField(source='get_badge_display', read_only=True)

    class Meta:
        model = m.Feedback
        exclude = ('tenant',)
        read_only_fields = ('giver', 'status', 'requested_by', 'submitted_at')


class OneOnOneSer(TenantScoped):
    manager_name = serializers.CharField(source='manager.full_name', read_only=True)
    employee_name = serializers.CharField(source='employee.full_name', read_only=True)

    class Meta:
        model = m.OneOnOne
        exclude = ('tenant',)

    def to_representation(self, o):
        data = super().to_representation(o)
        ctx = self.context.get('ctx')
        me = ctx.employee if ctx else None
        if not me or o.manager_id != me.id:
            data['private_notes'] = ''      # only the manager who wrote them
        return data


class PipSer(TenantScoped):
    employee_name = serializers.CharField(source='employee.full_name', read_only=True)
    reviewer_name = serializers.CharField(source='reviewer.full_name', read_only=True, default='')
    status_label = serializers.CharField(source='get_status_display', read_only=True)

    class Meta:
        model = m.ImprovementPlan
        exclude = ('tenant',)
        read_only_fields = ('created_by',)


# ─── field ───

class SiteSer(TenantScoped):
    assigned_name = serializers.CharField(source='assigned_to.full_name', read_only=True, default='')
    kind_label = serializers.CharField(source='get_kind_display', read_only=True)
    visits_count = serializers.SerializerMethodField()
    last_visit = serializers.SerializerMethodField()

    class Meta:
        model = m.FieldSite
        exclude = ('tenant',)
        read_only_fields = ('created_by',)

    def get_visits_count(self, o):
        return o.visits.filter(status='COMPLETED').count()

    def get_last_visit(self, o):
        v = o.visits.filter(status='COMPLETED').order_by('-check_in_at').first()
        return str(v.planned_date) if v else None


class VisitSer(TenantScoped):
    employee_name = serializers.CharField(source='employee.full_name', read_only=True)
    place = serializers.CharField(read_only=True)
    purpose_label = serializers.CharField(source='get_purpose_display', read_only=True)
    status_label = serializers.CharField(source='get_status_display', read_only=True)
    outcome_label = serializers.CharField(source='get_outcome_display', read_only=True)
    photo_url = serializers.SerializerMethodField()
    site_lat = serializers.DecimalField(source='site.latitude', read_only=True, max_digits=9, decimal_places=6, default=None)
    site_lng = serializers.DecimalField(source='site.longitude', read_only=True, max_digits=9, decimal_places=6, default=None)

    class Meta:
        model = m.FieldVisit
        exclude = ('tenant',)
        read_only_fields = ('visit_no', 'status', 'check_in_at', 'check_in_lat', 'check_in_lng', 'check_in_accuracy',
                            'check_in_distance_m', 'check_in_ok', 'check_out_at', 'check_out_lat', 'check_out_lng',
                            'check_out_distance_m', 'duration_min', 'flags', 'assigned_by', 'day')

    def get_photo_url(self, o):
        return o.photo.url if o.photo else None


class FieldDaySer(serializers.ModelSerializer):
    employee_name = serializers.CharField(source='employee.full_name', read_only=True)
    vehicle_label = serializers.CharField(source='get_vehicle_display', read_only=True)
    status_label = serializers.CharField(source='get_status_display', read_only=True)
    visits_done = serializers.SerializerMethodField()

    class Meta:
        model = m.FieldDay
        exclude = ('tenant', 'device')

    def get_visits_done(self, o):
        return o.visits.filter(status='COMPLETED').count()


# ─── talent ───

class RequisitionSer(TenantScoped):
    department_name = serializers.CharField(source='department.name', read_only=True, default='')
    designation_name = serializers.CharField(source='designation.name', read_only=True, default='')
    location_name = serializers.CharField(source='location.name', read_only=True, default='')
    manager_name = serializers.CharField(source='hiring_manager.full_name', read_only=True, default='')
    status_label = serializers.CharField(source='get_status_display', read_only=True)
    pipeline = serializers.SerializerMethodField()

    class Meta:
        model = m.JobRequisition
        exclude = ('tenant',)
        read_only_fields = ('req_no', 'created_by', 'approved_by')

    def get_pipeline(self, o):
        from collections import Counter
        return dict(Counter(o.candidates.values_list('stage', flat=True)))


class CandidateSer(TenantScoped):
    requisition_title = serializers.CharField(source='requisition.title', read_only=True, default='')
    stage_label = serializers.CharField(source='get_stage_display', read_only=True)
    source_label = serializers.CharField(source='get_source_display', read_only=True)
    referred_by_name = serializers.CharField(source='referred_by.full_name', read_only=True, default='')
    resume_url = serializers.SerializerMethodField()
    interviews = serializers.SerializerMethodField()

    class Meta:
        model = m.Candidate
        exclude = ('tenant',)
        read_only_fields = ('employee', 'stage_changed_at')

    def get_resume_url(self, o):
        return o.resume.url if o.resume else None

    def get_interviews(self, o):
        return [{'id': i.id, 'round': i.round_name, 'at': i.scheduled_at.isoformat(), 'status': i.status, 'score': i.score,
                 'recommendation': i.recommendation, 'interviewer': i.interviewer.full_name if i.interviewer_id else ''}
                for i in o.interviews.select_related('interviewer')]


class InterviewSer(TenantScoped):
    candidate_name = serializers.CharField(source='candidate.name', read_only=True)
    interviewer_name = serializers.CharField(source='interviewer.full_name', read_only=True, default='')
    status_label = serializers.CharField(source='get_status_display', read_only=True)

    class Meta:
        model = m.Interview
        exclude = ('tenant',)


class OfferSer(TenantScoped):
    candidate_name = serializers.CharField(source='candidate.name', read_only=True)
    designation_name = serializers.CharField(source='designation.name', read_only=True, default='')
    status_label = serializers.CharField(source='get_status_display', read_only=True)

    class Meta:
        model = m.Offer
        exclude = ('tenant',)
        read_only_fields = ('sent_at', 'responded_at')


class ChecklistSer(serializers.ModelSerializer):
    owner_label = serializers.CharField(source='get_owner_display', read_only=True)
    employee_name = serializers.CharField(source='employee.full_name', read_only=True)
    done_by_name = serializers.SerializerMethodField()

    class Meta:
        model = m.ChecklistTask
        exclude = ('tenant',)
        read_only_fields = ('done_by', 'done_at', 'employee', 'kind')

    def get_done_by_name(self, o):
        return (o.done_by.get_full_name() or o.done_by.username) if o.done_by_id else ''


class SeparationSer(TenantScoped):
    employee_name = serializers.CharField(source='employee.full_name', read_only=True)
    employee_code = serializers.CharField(source='employee.employee_code', read_only=True)
    designation = serializers.CharField(source='employee.designation.name', read_only=True, default='')
    kind_label = serializers.CharField(source='get_kind_display', read_only=True)
    reason_label = serializers.CharField(source='get_reason_category_display', read_only=True)
    status_label = serializers.CharField(source='get_status_display', read_only=True)
    checklist_done = serializers.SerializerMethodField()

    class Meta:
        model = m.Separation
        exclude = ('tenant',)
        read_only_fields = ('status', 'approved_by')

    def get_checklist_done(self, o):
        qs = m.ChecklistTask.objects.filter(employee=o.employee, kind='OFFBOARDING')
        return {'done': qs.filter(done=True).count(), 'total': qs.count()}


class CourseSer(TenantScoped):
    mode_label = serializers.CharField(source='get_mode_display', read_only=True)
    enrolled = serializers.SerializerMethodField()

    class Meta:
        model = m.Course
        exclude = ('tenant',)

    def get_enrolled(self, o):
        from collections import Counter
        return dict(Counter(o.enrollments.values_list('status', flat=True)))


class EnrollmentSer(TenantScoped):
    course_title = serializers.CharField(source='course.title', read_only=True)
    course_hours = serializers.DecimalField(source='course.duration_hours', read_only=True, max_digits=6, decimal_places=1)
    course_url = serializers.CharField(source='course.url', read_only=True)
    employee_name = serializers.CharField(source='employee.full_name', read_only=True)
    status_label = serializers.CharField(source='get_status_display', read_only=True)

    class Meta:
        model = m.Enrollment
        exclude = ('tenant',)
        read_only_fields = ('assigned_by',)


class SkillSer(TenantScoped):
    holders = serializers.SerializerMethodField()

    class Meta:
        model = m.Skill
        exclude = ('tenant',)

    def get_holders(self, o):
        return o.holders.count()


class EmployeeSkillSer(TenantScoped):
    skill_name = serializers.CharField(source='skill.name', read_only=True)
    skill_category = serializers.CharField(source='skill.category', read_only=True)
    employee_name = serializers.CharField(source='employee.full_name', read_only=True)

    class Meta:
        model = m.EmployeeSkill
        exclude = ('tenant',)
        read_only_fields = ('verified_by',)


class AssetSer(TenantScoped):
    assigned_name = serializers.CharField(source='assigned_to.full_name', read_only=True, default='')
    kind_label = serializers.CharField(source='get_kind_display', read_only=True)
    status_label = serializers.CharField(source='get_status_display', read_only=True)

    class Meta:
        model = m.Asset
        exclude = ('tenant',)
        read_only_fields = ('history', 'assigned_to', 'assigned_on', 'status')


class AnnouncementSer(TenantScoped):
    kind_label = serializers.CharField(source='get_kind_display', read_only=True)
    department_name = serializers.CharField(source='department.name', read_only=True, default='')
    by = serializers.SerializerMethodField()
    acks = serializers.SerializerMethodField()
    acked = serializers.SerializerMethodField()
    attachment_url = serializers.SerializerMethodField()

    class Meta:
        model = m.Announcement
        exclude = ('tenant',)
        read_only_fields = ('created_by',)

    def get_by(self, o):
        return (o.created_by.get_full_name() or o.created_by.username) if o.created_by_id else ''

    def get_acks(self, o):
        return o.acks.count()

    def get_acked(self, o):
        emp = self.context.get('employee')
        return bool(emp and o.acks.filter(employee=emp).exists())

    def get_attachment_url(self, o):
        return o.attachment.url if o.attachment else None


class LetterTemplateSer(TenantScoped):
    kind_label = serializers.CharField(source='get_kind_display', read_only=True)

    class Meta:
        model = m.LetterTemplate
        exclude = ('tenant',)


class IssuedLetterSer(serializers.ModelSerializer):
    employee_name = serializers.CharField(source='employee.full_name', read_only=True, default='')
    candidate_name = serializers.CharField(source='candidate.name', read_only=True, default='')
    by = serializers.SerializerMethodField()

    class Meta:
        model = m.IssuedLetter
        exclude = ('tenant',)

    def get_by(self, o):
        return (o.issued_by.get_full_name() or o.issued_by.username) if o.issued_by_id else ''


class SettingsSer(serializers.ModelSerializer):
    class Meta:
        model = m.HrSettings
        exclude = ('tenant',)
        read_only_fields = ('setup_done', 'is_demo', 'next_employee_number')
