"""Performance: review cycles, goals / OKRs with check-ins, competencies, appraisals, 360° feedback & kudos,
1:1 meetings and improvement plans."""
from decimal import Decimal

from django.contrib.auth.models import User
from django.db import models

from core.mixins import TenantModelMixin

__all__ = ['ReviewCycle', 'Goal', 'GoalCheckIn', 'Competency', 'Appraisal', 'Feedback', 'OneOnOne', 'ImprovementPlan']

D0 = Decimal('0')


class ReviewCycle(TenantModelMixin):
    KINDS = [('ANNUAL', 'Annual'), ('HALF_YEARLY', 'Half-yearly'), ('QUARTERLY', 'Quarterly'), ('PROBATION', 'Probation')]
    STATUSES = [('PLANNING', 'Planning'), ('GOAL_SETTING', 'Goal setting'), ('IN_PROGRESS', 'In progress'),
                ('SELF_REVIEW', 'Self review'), ('MANAGER_REVIEW', 'Manager review'), ('CALIBRATION', 'Calibration'),
                ('CLOSED', 'Closed')]
    name = models.CharField(max_length=100)
    kind = models.CharField(max_length=12, choices=KINDS, default='ANNUAL')
    start_date = models.DateField()
    end_date = models.DateField()
    status = models.CharField(max_length=15, choices=STATUSES, default='PLANNING')
    rating_scale = models.PositiveSmallIntegerField(default=5)
    goal_weight = models.PositiveSmallIntegerField(default=70, help_text='% of the final score from goals')
    competency_weight = models.PositiveSmallIntegerField(default=30)
    self_review_due = models.DateField(null=True, blank=True)
    manager_review_due = models.DateField(null=True, blank=True)
    include_360 = models.BooleanField(default=True)
    bell_curve = models.JSONField(default=dict, blank=True, help_text='Guideline share per rating, e.g. {"5": 10, "4": 20}')
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-start_date']

    def __str__(self):
        return self.name


class Goal(TenantModelMixin):
    KINDS = [('OBJECTIVE', 'Objective (OKR)'), ('KEY_RESULT', 'Key result'), ('KRA', 'KRA / KPI'), ('DEVELOPMENT', 'Development goal')]
    CATEGORIES = [('BUSINESS', 'Business / sales'), ('CUSTOMER', 'Customer'), ('PROCESS', 'Process / quality'),
                  ('PEOPLE', 'People'), ('LEARNING', 'Learning')]
    METRICS = [('NUMBER', 'Number'), ('CURRENCY', 'Amount (₹)'), ('PERCENT', 'Percentage'), ('MILESTONE', 'Milestone (0–100%)'),
               ('BOOLEAN', 'Done / not done')]
    DIRECTIONS = [('UP', 'Higher is better'), ('DOWN', 'Lower is better')]
    STATUSES = [('DRAFT', 'Draft'), ('PENDING', 'Waiting for manager approval'), ('ACTIVE', 'Active'),
                ('COMPLETED', 'Completed'), ('CANCELLED', 'Cancelled')]
    SOURCES = [('MANUAL', 'Updated by hand'), ('FIELD_VISITS', 'Completed field visits (automatic)'),
               ('FIELD_ORDERS', 'Order value booked on visits (automatic)'),
               ('FIELD_COLLECTIONS', 'Payments collected on visits (automatic)'),
               ('ATTENDANCE', 'Attendance % (automatic)'), ('TRAINING', 'Courses completed (automatic)'),
               ('ROLLUP', 'Average of linked goals (automatic)'),
               ('ERP_SALES', 'ERP: sales booked (after ERP link)'), ('ERP_ENQUIRIES', 'ERP: enquiries (after ERP link)')]
    HEALTH = [('ON_TRACK', 'On track'), ('AT_RISK', 'At risk'), ('OFF_TRACK', 'Off track'), ('DONE', 'Done'), ('NOT_STARTED', 'Not started')]

    cycle = models.ForeignKey(ReviewCycle, on_delete=models.SET_NULL, null=True, blank=True, related_name='goals')
    employee = models.ForeignKey('Employee', on_delete=models.CASCADE, null=True, blank=True, related_name='goals',
                                 help_text='Empty = a company / department goal')
    department = models.ForeignKey('Department', on_delete=models.SET_NULL, null=True, blank=True, related_name='goals')
    parent = models.ForeignKey('self', on_delete=models.SET_NULL, null=True, blank=True, related_name='children',
                               help_text='The bigger goal this one supports (cascading)')
    title = models.CharField(max_length=200)
    description = models.TextField(blank=True)
    kind = models.CharField(max_length=12, choices=KINDS, default='KRA')
    category = models.CharField(max_length=10, choices=CATEGORIES, default='BUSINESS')
    metric = models.CharField(max_length=10, choices=METRICS, default='NUMBER')
    direction = models.CharField(max_length=4, choices=DIRECTIONS, default='UP')
    unit = models.CharField(max_length=20, blank=True)
    start_value = models.DecimalField(max_digits=16, decimal_places=2, default=D0)
    target_value = models.DecimalField(max_digits=16, decimal_places=2, default=Decimal('100'))
    current_value = models.DecimalField(max_digits=16, decimal_places=2, default=D0)
    weight = models.DecimalField(max_digits=5, decimal_places=2, default=Decimal('20'))
    start_date = models.DateField()
    due_date = models.DateField()
    source = models.CharField(max_length=18, choices=SOURCES, default='MANUAL')
    source_filter = models.JSONField(default=dict, blank=True, help_text='e.g. {"purpose": "COMMISSIONING"}')
    status = models.CharField(max_length=10, choices=STATUSES, default='ACTIVE')
    progress = models.DecimalField(max_digits=6, decimal_places=2, default=D0, help_text='% of target achieved')
    health = models.CharField(max_length=12, choices=HEALTH, default='NOT_STARTED')
    is_private = models.BooleanField(default=False)
    self_rating = models.DecimalField(max_digits=3, decimal_places=1, null=True, blank=True)
    manager_rating = models.DecimalField(max_digits=3, decimal_places=1, null=True, blank=True)
    manager_comment = models.TextField(blank=True)
    approved_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name='+')
    created_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name='+')
    last_checkin_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['due_date', 'id']
        indexes = [models.Index(fields=['tenant', 'employee']), models.Index(fields=['tenant', 'cycle'])]

    def __str__(self):
        return self.title


class GoalCheckIn(TenantModelMixin):
    CONFIDENCE = [('ON_TRACK', 'On track'), ('AT_RISK', 'At risk'), ('OFF_TRACK', 'Off track')]
    goal = models.ForeignKey(Goal, on_delete=models.CASCADE, related_name='checkins')
    value = models.DecimalField(max_digits=16, decimal_places=2)
    progress = models.DecimalField(max_digits=6, decimal_places=2, default=D0)
    confidence = models.CharField(max_length=10, choices=CONFIDENCE, default='ON_TRACK')
    comment = models.TextField(blank=True)
    is_auto = models.BooleanField(default=False)
    created_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name='+')
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-created_at']


class Competency(TenantModelMixin):
    CATEGORIES = [('CORE', 'Core value'), ('LEADERSHIP', 'Leadership'), ('FUNCTIONAL', 'Functional / technical')]
    name = models.CharField(max_length=80)
    description = models.TextField(blank=True)
    category = models.CharField(max_length=10, choices=CATEGORIES, default='CORE')
    is_active = models.BooleanField(default=True)
    order = models.PositiveSmallIntegerField(default=0)

    class Meta:
        ordering = ['order', 'name']


class Appraisal(TenantModelMixin):
    STATUSES = [('NOT_STARTED', 'Not started'), ('SELF_REVIEW', 'Employee is reviewing'), ('MANAGER_REVIEW', 'Manager is reviewing'),
                ('CALIBRATION', 'In calibration'), ('SHARED', 'Shared with employee'), ('ACKNOWLEDGED', 'Acknowledged')]
    POTENTIAL = [('LOW', 'Low'), ('MEDIUM', 'Medium'), ('HIGH', 'High')]
    cycle = models.ForeignKey(ReviewCycle, on_delete=models.CASCADE, related_name='appraisals')
    employee = models.ForeignKey('Employee', on_delete=models.CASCADE, related_name='appraisals')
    reviewer = models.ForeignKey('Employee', on_delete=models.SET_NULL, null=True, blank=True, related_name='appraisals_to_review')
    status = models.CharField(max_length=15, choices=STATUSES, default='NOT_STARTED')
    goal_score = models.DecimalField(max_digits=6, decimal_places=2, default=D0, help_text='Weighted goal achievement %')
    goal_rating = models.DecimalField(max_digits=3, decimal_places=1, null=True, blank=True)
    competency_ratings = models.JSONField(default=dict, blank=True, help_text='{competency_id: {self, manager, comment}}')
    competency_rating = models.DecimalField(max_digits=3, decimal_places=1, null=True, blank=True)
    self_summary = models.TextField(blank=True)
    self_rating = models.DecimalField(max_digits=3, decimal_places=1, null=True, blank=True)
    manager_summary = models.TextField(blank=True)
    manager_rating = models.DecimalField(max_digits=3, decimal_places=1, null=True, blank=True)
    overall_score = models.DecimalField(max_digits=4, decimal_places=2, null=True, blank=True)
    final_rating = models.DecimalField(max_digits=3, decimal_places=1, null=True, blank=True)
    calibration_note = models.CharField(max_length=300, blank=True)
    potential = models.CharField(max_length=6, choices=POTENTIAL, blank=True)
    strengths = models.TextField(blank=True)
    improvements = models.TextField(blank=True)
    promotion_recommended = models.BooleanField(default=False)
    increment_pct = models.DecimalField(max_digits=5, decimal_places=2, null=True, blank=True)
    increment_applied = models.BooleanField(default=False)
    employee_comment = models.TextField(blank=True)
    self_submitted_at = models.DateTimeField(null=True, blank=True)
    manager_submitted_at = models.DateTimeField(null=True, blank=True)
    shared_at = models.DateTimeField(null=True, blank=True)
    acknowledged_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=['cycle', 'employee'], name='hr_one_appraisal_per_cycle')]


class Feedback(TenantModelMixin):
    KINDS = [('KUDOS', 'Kudos / appreciation'), ('FEEDBACK', 'Feedback'), ('REVIEW_360', '360° review')]
    BADGES = [('', 'No badge'), ('TEAM_PLAYER', 'Team player'), ('CUSTOMER_HERO', 'Customer hero'), ('PROBLEM_SOLVER', 'Problem solver'),
              ('GO_GETTER', 'Go-getter'), ('MENTOR', 'Mentor'), ('INNOVATOR', 'Innovator'), ('SAFETY_STAR', 'Safety star')]
    STATUSES = [('REQUESTED', 'Requested'), ('SUBMITTED', 'Given'), ('DECLINED', 'Declined')]
    RELATIONS = [('', '—'), ('MANAGER', 'Manager'), ('PEER', 'Peer'), ('REPORTEE', 'Reportee'), ('CUSTOMER', 'Customer / external'), ('OTHER', 'Other')]
    kind = models.CharField(max_length=10, choices=KINDS, default='KUDOS')
    giver = models.ForeignKey('Employee', on_delete=models.CASCADE, related_name='feedback_given')
    receiver = models.ForeignKey('Employee', on_delete=models.CASCADE, related_name='feedback_received')
    cycle = models.ForeignKey(ReviewCycle, on_delete=models.SET_NULL, null=True, blank=True, related_name='feedback')
    relation = models.CharField(max_length=9, choices=RELATIONS, blank=True)
    badge = models.CharField(max_length=15, choices=BADGES, blank=True)
    message = models.TextField(blank=True)
    ratings = models.JSONField(default=dict, blank=True, help_text='360°: {competency_id: rating}')
    is_private = models.BooleanField(default=False, help_text='Only the receiver\'s manager and HR can read it')
    status = models.CharField(max_length=10, choices=STATUSES, default='SUBMITTED')
    requested_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name='+')
    created_at = models.DateTimeField(auto_now_add=True)
    submitted_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ['-created_at']


class OneOnOne(TenantModelMixin):
    manager = models.ForeignKey('Employee', on_delete=models.CASCADE, related_name='one_on_ones_held')
    employee = models.ForeignKey('Employee', on_delete=models.CASCADE, related_name='one_on_ones')
    date = models.DateField()
    agenda = models.TextField(blank=True)
    notes = models.TextField(blank=True)
    private_notes = models.TextField(blank=True, help_text='Only the manager sees these')
    action_items = models.JSONField(default=list, blank=True, help_text='[{text, owner, done}]')
    mood = models.PositiveSmallIntegerField(null=True, blank=True, help_text='1 (low) – 5 (great), from the employee')
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-date']


class ImprovementPlan(TenantModelMixin):
    STATUSES = [('ACTIVE', 'Active'), ('PASSED', 'Completed successfully'), ('EXTENDED', 'Extended'), ('FAILED', 'Not met')]
    employee = models.ForeignKey('Employee', on_delete=models.CASCADE, related_name='improvement_plans')
    reviewer = models.ForeignKey('Employee', on_delete=models.SET_NULL, null=True, blank=True, related_name='+')
    start_date = models.DateField()
    end_date = models.DateField()
    reason = models.TextField()
    objectives = models.JSONField(default=list, blank=True, help_text='[{text, measure, done}]')
    status = models.CharField(max_length=8, choices=STATUSES, default='ACTIVE')
    outcome_note = models.TextField(blank=True)
    created_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name='+')
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-start_date']
