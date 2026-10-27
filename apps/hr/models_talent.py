"""Talent: recruitment (requisitions, candidates, interviews, offers), onboarding / exit checklists, separations,
learning (courses, enrolments), skills matrix and HR letter templates."""
from decimal import Decimal

from django.contrib.auth.models import User
from django.db import models

from core.mixins import TenantModelMixin

__all__ = ['JobRequisition', 'Candidate', 'Interview', 'Offer', 'ChecklistTask', 'Separation', 'Course', 'Enrollment',
           'Skill', 'EmployeeSkill', 'LetterTemplate', 'IssuedLetter']

D0 = Decimal('0')


class JobRequisition(TenantModelMixin):
    STATUSES = [('DRAFT', 'Draft'), ('PENDING', 'Waiting for approval'), ('OPEN', 'Open'), ('ON_HOLD', 'On hold'),
                ('FILLED', 'Filled'), ('CLOSED', 'Closed')]
    PRIORITY = [('LOW', 'Low'), ('MEDIUM', 'Medium'), ('HIGH', 'High'), ('URGENT', 'Urgent')]
    req_no = models.CharField(max_length=30)
    title = models.CharField(max_length=150)
    department = models.ForeignKey('Department', on_delete=models.SET_NULL, null=True, blank=True, related_name='+')
    designation = models.ForeignKey('Designation', on_delete=models.SET_NULL, null=True, blank=True, related_name='+')
    location = models.ForeignKey('WorkLocation', on_delete=models.SET_NULL, null=True, blank=True, related_name='+')
    hiring_manager = models.ForeignKey('Employee', on_delete=models.SET_NULL, null=True, blank=True, related_name='+')
    openings = models.PositiveSmallIntegerField(default=1)
    employment_type = models.CharField(max_length=12, default='PERMANENT')
    min_experience = models.DecimalField(max_digits=4, decimal_places=1, default=D0)
    max_experience = models.DecimalField(max_digits=4, decimal_places=1, default=D0)
    budget_min = models.DecimalField(max_digits=14, decimal_places=2, default=D0)
    budget_max = models.DecimalField(max_digits=14, decimal_places=2, default=D0)
    skills = models.JSONField(default=list, blank=True)
    description = models.TextField(blank=True)
    reason = models.CharField(max_length=20, default='NEW', help_text='NEW position or REPLACEMENT')
    priority = models.CharField(max_length=6, choices=PRIORITY, default='MEDIUM')
    target_date = models.DateField(null=True, blank=True)
    status = models.CharField(max_length=8, choices=STATUSES, default='OPEN')
    created_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name='+')
    approved_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name='+')
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-created_at']


class Candidate(TenantModelMixin):
    STAGES = [('APPLIED', 'Applied'), ('SCREENING', 'Screening'), ('INTERVIEW', 'Interviewing'), ('OFFERED', 'Offer made'),
              ('HIRED', 'Hired'), ('REJECTED', 'Rejected'), ('WITHDRAWN', 'Withdrew')]
    SOURCES = [('REFERRAL', 'Employee referral'), ('PORTAL', 'Job portal'), ('LINKEDIN', 'LinkedIn'), ('CAMPUS', 'Campus'),
               ('AGENCY', 'Agency'), ('WEBSITE', 'Company website'), ('WALK_IN', 'Walk-in'), ('OTHER', 'Other')]
    requisition = models.ForeignKey(JobRequisition, on_delete=models.SET_NULL, null=True, blank=True, related_name='candidates')
    name = models.CharField(max_length=120)
    email = models.EmailField(blank=True)
    phone = models.CharField(max_length=20, blank=True)
    current_company = models.CharField(max_length=120, blank=True)
    current_designation = models.CharField(max_length=120, blank=True)
    experience_years = models.DecimalField(max_digits=4, decimal_places=1, default=D0)
    current_ctc = models.DecimalField(max_digits=14, decimal_places=2, default=D0)
    expected_ctc = models.DecimalField(max_digits=14, decimal_places=2, default=D0)
    notice_days = models.PositiveSmallIntegerField(default=30)
    city = models.CharField(max_length=80, blank=True)
    source = models.CharField(max_length=10, choices=SOURCES, default='PORTAL')
    referred_by = models.ForeignKey('Employee', on_delete=models.SET_NULL, null=True, blank=True, related_name='referrals')
    resume = models.FileField(upload_to='hr/resumes/', null=True, blank=True)
    skills = models.JSONField(default=list, blank=True)
    stage = models.CharField(max_length=10, choices=STAGES, default='APPLIED')
    rating = models.PositiveSmallIntegerField(null=True, blank=True)
    notes = models.TextField(blank=True)
    rejection_reason = models.CharField(max_length=200, blank=True)
    employee = models.ForeignKey('Employee', on_delete=models.SET_NULL, null=True, blank=True, related_name='+')
    stage_changed_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-created_at']


class Interview(TenantModelMixin):
    MODES = [('IN_PERSON', 'In person'), ('VIDEO', 'Video call'), ('PHONE', 'Phone')]
    STATUSES = [('SCHEDULED', 'Scheduled'), ('DONE', 'Done'), ('CANCELLED', 'Cancelled'), ('NO_SHOW', 'Candidate did not come')]
    RECOMMEND = [('', '—'), ('STRONG_HIRE', 'Strong hire'), ('HIRE', 'Hire'), ('HOLD', 'Hold'), ('NO_HIRE', 'Do not hire')]
    candidate = models.ForeignKey(Candidate, on_delete=models.CASCADE, related_name='interviews')
    round_name = models.CharField(max_length=60, default='Technical')
    scheduled_at = models.DateTimeField()
    mode = models.CharField(max_length=10, choices=MODES, default='IN_PERSON')
    interviewer = models.ForeignKey('Employee', on_delete=models.SET_NULL, null=True, blank=True, related_name='interviews_taken')
    status = models.CharField(max_length=10, choices=STATUSES, default='SCHEDULED')
    score = models.PositiveSmallIntegerField(null=True, blank=True)
    recommendation = models.CharField(max_length=12, choices=RECOMMEND, blank=True)
    feedback = models.TextField(blank=True)

    class Meta:
        ordering = ['scheduled_at']


class Offer(TenantModelMixin):
    STATUSES = [('DRAFT', 'Draft'), ('SENT', 'Sent'), ('ACCEPTED', 'Accepted'), ('DECLINED', 'Declined'), ('WITHDRAWN', 'Withdrawn')]
    candidate = models.ForeignKey(Candidate, on_delete=models.CASCADE, related_name='offers')
    designation = models.ForeignKey('Designation', on_delete=models.SET_NULL, null=True, blank=True, related_name='+')
    department = models.ForeignKey('Department', on_delete=models.SET_NULL, null=True, blank=True, related_name='+')
    location = models.ForeignKey('WorkLocation', on_delete=models.SET_NULL, null=True, blank=True, related_name='+')
    ctc_annual = models.DecimalField(max_digits=14, decimal_places=2, default=D0)
    joining_date = models.DateField()
    status = models.CharField(max_length=10, choices=STATUSES, default='DRAFT')
    sent_at = models.DateTimeField(null=True, blank=True)
    responded_at = models.DateTimeField(null=True, blank=True)
    note = models.CharField(max_length=300, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-created_at']


class ChecklistTask(TenantModelMixin):
    KINDS = [('ONBOARDING', 'Joining'), ('OFFBOARDING', 'Exit')]
    OWNERS = [('HR', 'HR'), ('IT', 'IT'), ('ADMIN', 'Admin'), ('MANAGER', 'Manager'), ('FINANCE', 'Accounts'), ('EMPLOYEE', 'Employee')]
    kind = models.CharField(max_length=11, choices=KINDS)
    employee = models.ForeignKey('Employee', on_delete=models.CASCADE, related_name='checklist')
    title = models.CharField(max_length=200)
    owner = models.CharField(max_length=8, choices=OWNERS, default='HR')
    due_date = models.DateField(null=True, blank=True)
    done = models.BooleanField(default=False)
    done_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name='+')
    done_at = models.DateTimeField(null=True, blank=True)
    note = models.CharField(max_length=200, blank=True)
    order = models.PositiveSmallIntegerField(default=0)

    class Meta:
        ordering = ['kind', 'order', 'id']


class Separation(TenantModelMixin):
    KINDS = [('RESIGNATION', 'Resignation'), ('TERMINATION', 'Termination'), ('RETIREMENT', 'Retirement'),
             ('END_OF_CONTRACT', 'End of contract'), ('ABSCONDING', 'Absconding'), ('DEATH', 'Death')]
    REASONS = [('BETTER_OPPORTUNITY', 'Better opportunity'), ('COMPENSATION', 'Pay'), ('GROWTH', 'Career growth'),
               ('MANAGER', 'Manager / team'), ('RELOCATION', 'Relocation'), ('PERSONAL', 'Personal / family'),
               ('HEALTH', 'Health'), ('HIGHER_STUDIES', 'Higher studies'), ('PERFORMANCE', 'Performance'),
               ('CONDUCT', 'Conduct'), ('OTHER', 'Other')]
    STATUSES = [('SUBMITTED', 'Waiting for manager'), ('MANAGER_APPROVED', 'Waiting for HR'), ('APPROVED', 'Approved — serving notice'),
                ('WITHDRAWN', 'Withdrawn'), ('REJECTED', 'Not accepted'), ('COMPLETED', 'Exit completed')]
    employee = models.ForeignKey('Employee', on_delete=models.CASCADE, related_name='separations')
    kind = models.CharField(max_length=16, choices=KINDS, default='RESIGNATION')
    reason_category = models.CharField(max_length=18, choices=REASONS, default='BETTER_OPPORTUNITY')
    reason = models.TextField(blank=True)
    submitted_on = models.DateField()
    requested_lwd = models.DateField(null=True, blank=True)
    last_working_day = models.DateField(null=True, blank=True)
    notice_days = models.PositiveSmallIntegerField(default=30)
    notice_waived = models.BooleanField(default=False)
    status = models.CharField(max_length=17, choices=STATUSES, default='SUBMITTED')
    rehire_eligible = models.BooleanField(default=True)
    exit_interview = models.JSONField(default=dict, blank=True)
    manager_note = models.CharField(max_length=300, blank=True)
    hr_note = models.CharField(max_length=300, blank=True)
    approved_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name='+')
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-created_at']


class Course(TenantModelMixin):
    MODES = [('CLASSROOM', 'Classroom'), ('ONLINE', 'Online'), ('ON_JOB', 'On the job'), ('EXTERNAL', 'External / certification')]
    title = models.CharField(max_length=150)
    category = models.CharField(max_length=60, blank=True)
    provider = models.CharField(max_length=100, blank=True)
    mode = models.CharField(max_length=10, choices=MODES, default='ONLINE')
    duration_hours = models.DecimalField(max_digits=6, decimal_places=1, default=D0)
    url = models.URLField(blank=True)
    description = models.TextField(blank=True)
    skills = models.JSONField(default=list, blank=True)
    mandatory = models.BooleanField(default=False)
    cost = models.DecimalField(max_digits=12, decimal_places=2, default=D0)
    is_active = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['title']


class Enrollment(TenantModelMixin):
    STATUSES = [('ASSIGNED', 'Assigned'), ('IN_PROGRESS', 'In progress'), ('COMPLETED', 'Completed'), ('CANCELLED', 'Cancelled')]
    course = models.ForeignKey(Course, on_delete=models.CASCADE, related_name='enrollments')
    employee = models.ForeignKey('Employee', on_delete=models.CASCADE, related_name='enrollments')
    status = models.CharField(max_length=12, choices=STATUSES, default='ASSIGNED')
    progress = models.PositiveSmallIntegerField(default=0)
    due_date = models.DateField(null=True, blank=True)
    completed_on = models.DateField(null=True, blank=True)
    score = models.PositiveSmallIntegerField(null=True, blank=True)
    feedback_rating = models.PositiveSmallIntegerField(null=True, blank=True)
    certificate = models.FileField(upload_to='hr/certificates/', null=True, blank=True)
    assigned_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name='+')
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-created_at']
        constraints = [models.UniqueConstraint(fields=['course', 'employee'], name='hr_one_enrollment')]


class Skill(TenantModelMixin):
    name = models.CharField(max_length=80)
    category = models.CharField(max_length=60, blank=True)

    class Meta:
        ordering = ['category', 'name']
        constraints = [models.UniqueConstraint(fields=['tenant', 'name'], name='hr_unique_skill')]


class EmployeeSkill(TenantModelMixin):
    LEVELS = [(1, 'Beginner'), (2, 'Basic'), (3, 'Competent'), (4, 'Advanced'), (5, 'Expert')]
    employee = models.ForeignKey('Employee', on_delete=models.CASCADE, related_name='skills')
    skill = models.ForeignKey(Skill, on_delete=models.CASCADE, related_name='holders')
    level = models.PositiveSmallIntegerField(choices=LEVELS, default=3)
    target_level = models.PositiveSmallIntegerField(null=True, blank=True)
    verified_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name='+')
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=['employee', 'skill'], name='hr_one_skill_row')]


class LetterTemplate(TenantModelMixin):
    KINDS = [('OFFER', 'Offer letter'), ('APPOINTMENT', 'Appointment letter'), ('CONFIRMATION', 'Confirmation letter'),
             ('INCREMENT', 'Increment letter'), ('PROMOTION', 'Promotion letter'), ('TRANSFER', 'Transfer letter'),
             ('RELIEVING', 'Relieving letter'), ('EXPERIENCE', 'Experience certificate'), ('WARNING', 'Warning letter'),
             ('ADDRESS_PROOF', 'Address proof letter'), ('OTHER', 'Other')]
    name = models.CharField(max_length=100)
    kind = models.CharField(max_length=14, choices=KINDS)
    body = models.TextField(help_text='HTML with {{placeholders}}')
    is_active = models.BooleanField(default=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['kind', 'name']


class IssuedLetter(TenantModelMixin):
    template = models.ForeignKey(LetterTemplate, on_delete=models.SET_NULL, null=True, blank=True, related_name='+')
    employee = models.ForeignKey('Employee', on_delete=models.CASCADE, null=True, blank=True, related_name='letters')
    candidate = models.ForeignKey(Candidate, on_delete=models.CASCADE, null=True, blank=True, related_name='letters')
    title = models.CharField(max_length=150)
    html = models.TextField()
    ref_no = models.CharField(max_length=40, blank=True)
    issued_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name='+')
    issued_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-issued_at']
