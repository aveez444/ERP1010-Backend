"""Field force: client sites (with geofence), duty days, visits (sales, commissioning, service …) and live GPS pings.

Merge note: `FieldSite.erp_customer_ref` / `FieldVisit.erp_ref` keep the ERP customer / enquiry / service-ticket id once
HR moves into the ERP, the same way Finance keeps `ErpPartyLink`.
"""
from decimal import Decimal

from django.contrib.auth.models import User
from django.db import models

from core.mixins import TenantModelMixin

__all__ = ['FieldSite', 'FieldDay', 'FieldVisit', 'LocationPing']

D0 = Decimal('0')

PURPOSES = [('SALES_VISIT', 'Sales visit'), ('DEMO', 'Product demo / presentation'), ('COMMISSIONING', 'Commissioning'),
            ('INSTALLATION', 'Installation'), ('SERVICE', 'Service / breakdown'), ('AMC', 'AMC / calibration'),
            ('COLLECTION', 'Payment collection'), ('DELIVERY', 'Delivery'), ('SURVEY', 'Site survey'),
            ('MEETING', 'Meeting'), ('OTHER', 'Other')]


class FieldSite(TenantModelMixin):
    KINDS = [('CUSTOMER', 'Customer'), ('PROSPECT', 'Prospect / lead'), ('PROJECT', 'Project / commissioning site'),
             ('VENDOR', 'Vendor'), ('OFFICE', 'Own office'), ('OTHER', 'Other')]
    name = models.CharField(max_length=150)
    kind = models.CharField(max_length=10, choices=KINDS, default='CUSTOMER')
    contact_person = models.CharField(max_length=100, blank=True)
    contact_phone = models.CharField(max_length=20, blank=True)
    address = models.TextField(blank=True)
    city = models.CharField(max_length=80, blank=True)
    state = models.CharField(max_length=4, blank=True)
    latitude = models.DecimalField(max_digits=9, decimal_places=6, null=True, blank=True)
    longitude = models.DecimalField(max_digits=9, decimal_places=6, null=True, blank=True)
    radius_m = models.PositiveIntegerField(default=300)
    location_verified = models.BooleanField(default=False, help_text='False when the position was learnt from a first check-in')
    assigned_to = models.ForeignKey('Employee', on_delete=models.SET_NULL, null=True, blank=True, related_name='field_sites')
    erp_customer_ref = models.CharField(max_length=60, blank=True)
    notes = models.TextField(blank=True)
    is_active = models.BooleanField(default=True)
    created_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name='+')
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['name']

    def __str__(self):
        return self.name


class FieldDay(TenantModelMixin):
    """'Start my day' … 'End my day'. Location is only collected between these two moments (with consent)."""
    VEHICLES = [('TWO_WHEELER', 'Own two-wheeler'), ('FOUR_WHEELER', 'Own car'), ('COMPANY', 'Company vehicle'),
                ('PUBLIC', 'Public transport / cab')]
    STATUSES = [('ACTIVE', 'On duty'), ('ENDED', 'Ended'), ('AUTO_CLOSED', 'Closed by the system')]
    employee = models.ForeignKey('Employee', on_delete=models.CASCADE, related_name='field_days')
    date = models.DateField()
    status = models.CharField(max_length=12, choices=STATUSES, default='ACTIVE')
    started_at = models.DateTimeField()
    ended_at = models.DateTimeField(null=True, blank=True)
    start_lat = models.DecimalField(max_digits=9, decimal_places=6, null=True, blank=True)
    start_lng = models.DecimalField(max_digits=9, decimal_places=6, null=True, blank=True)
    end_lat = models.DecimalField(max_digits=9, decimal_places=6, null=True, blank=True)
    end_lng = models.DecimalField(max_digits=9, decimal_places=6, null=True, blank=True)
    vehicle = models.CharField(max_length=12, choices=VEHICLES, default='TWO_WHEELER')
    distance_km = models.DecimalField(max_digits=8, decimal_places=2, default=D0)
    odometer_start = models.PositiveIntegerField(null=True, blank=True)
    odometer_end = models.PositiveIntegerField(null=True, blank=True)
    allowance = models.DecimalField(max_digits=10, decimal_places=2, default=D0)
    consent_at = models.DateTimeField(null=True, blank=True)
    device = models.CharField(max_length=200, blank=True)
    summary = models.CharField(max_length=300, blank=True)

    class Meta:
        ordering = ['-date', '-started_at']
        indexes = [models.Index(fields=['tenant', 'date']), models.Index(fields=['employee', 'date'])]


class FieldVisit(TenantModelMixin):
    STATUSES = [('PLANNED', 'Planned'), ('IN_PROGRESS', 'At the site now'), ('COMPLETED', 'Completed'),
                ('MISSED', 'Missed'), ('CANCELLED', 'Cancelled')]
    OUTCOMES = [('', '—'), ('INTERESTED', 'Interested — follow up'), ('QUOTE_REQUESTED', 'Quotation requested'),
                ('ORDER_RECEIVED', 'Order received'), ('PAYMENT_COLLECTED', 'Payment collected'),
                ('NOT_INTERESTED', 'Not interested'), ('WORK_DONE', 'Work completed'), ('WORK_PENDING', 'Work pending — revisit'),
                ('CUSTOMER_UNAVAILABLE', 'Customer not available'), ('OTHER', 'Other')]
    visit_no = models.CharField(max_length=30)
    employee = models.ForeignKey('Employee', on_delete=models.CASCADE, related_name='field_visits')
    day = models.ForeignKey(FieldDay, on_delete=models.SET_NULL, null=True, blank=True, related_name='visits')
    site = models.ForeignKey(FieldSite, on_delete=models.SET_NULL, null=True, blank=True, related_name='visits')
    site_name = models.CharField(max_length=150, blank=True, help_text='Used when the place is not in the site list')
    purpose = models.CharField(max_length=14, choices=PURPOSES, default='SALES_VISIT')
    status = models.CharField(max_length=12, choices=STATUSES, default='PLANNED')
    planned_date = models.DateField()
    planned_time = models.TimeField(null=True, blank=True)
    objective = models.CharField(max_length=300, blank=True)
    check_in_at = models.DateTimeField(null=True, blank=True)
    check_in_lat = models.DecimalField(max_digits=9, decimal_places=6, null=True, blank=True)
    check_in_lng = models.DecimalField(max_digits=9, decimal_places=6, null=True, blank=True)
    check_in_accuracy = models.PositiveIntegerField(null=True, blank=True)
    check_in_distance_m = models.PositiveIntegerField(null=True, blank=True)
    check_in_ok = models.BooleanField(null=True, help_text='Inside the site geofence')
    check_out_at = models.DateTimeField(null=True, blank=True)
    check_out_lat = models.DecimalField(max_digits=9, decimal_places=6, null=True, blank=True)
    check_out_lng = models.DecimalField(max_digits=9, decimal_places=6, null=True, blank=True)
    check_out_distance_m = models.PositiveIntegerField(null=True, blank=True)
    duration_min = models.PositiveIntegerField(default=0)
    outcome = models.CharField(max_length=20, choices=OUTCOMES, blank=True)
    order_value = models.DecimalField(max_digits=14, decimal_places=2, default=D0)
    collection_amount = models.DecimalField(max_digits=14, decimal_places=2, default=D0)
    contact_met = models.CharField(max_length=100, blank=True)
    notes = models.TextField(blank=True)
    next_action = models.CharField(max_length=200, blank=True)
    next_action_date = models.DateField(null=True, blank=True)
    photo = models.ImageField(upload_to='hr/visits/', null=True, blank=True)
    flags = models.JSONField(default=list, blank=True, help_text='Checks that failed, e.g. outside geofence')
    assigned_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name='+')
    erp_ref = models.CharField(max_length=60, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-planned_date', 'planned_time', '-created_at']
        indexes = [models.Index(fields=['tenant', 'planned_date']), models.Index(fields=['employee', 'status'])]

    @property
    def place(self):
        return self.site.name if self.site_id else self.site_name


class LocationPing(TenantModelMixin):
    employee = models.ForeignKey('Employee', on_delete=models.CASCADE, related_name='pings')
    day = models.ForeignKey(FieldDay, on_delete=models.CASCADE, null=True, blank=True, related_name='pings')
    visit = models.ForeignKey(FieldVisit, on_delete=models.SET_NULL, null=True, blank=True, related_name='pings')
    at = models.DateTimeField(help_text='Time on the phone when the position was taken')
    received_at = models.DateTimeField(auto_now_add=True)
    latitude = models.DecimalField(max_digits=9, decimal_places=6)
    longitude = models.DecimalField(max_digits=9, decimal_places=6)
    accuracy_m = models.PositiveIntegerField(null=True, blank=True)
    speed_mps = models.DecimalField(max_digits=6, decimal_places=2, null=True, blank=True)
    heading = models.PositiveSmallIntegerField(null=True, blank=True)
    battery_pct = models.PositiveSmallIntegerField(null=True, blank=True)
    is_mock = models.BooleanField(default=False)
    flagged = models.BooleanField(default=False)
    flag_reason = models.CharField(max_length=120, blank=True)

    class Meta:
        ordering = ['at']
        indexes = [models.Index(fields=['employee', 'at']), models.Index(fields=['tenant', 'at'])]
        constraints = [models.UniqueConstraint(fields=['employee', 'at'], name='hr_one_ping_per_instant')]
