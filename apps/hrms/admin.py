from django.contrib import admin

from .models import (
    Asset, AttendanceCorrection, AttendanceRecord, Department, Employee, HRSettings, Holiday, LeaveRequest,
    LeaveType, OfficeLocation, Resignation,
)


@admin.register(Employee)
class EmployeeAdmin(admin.ModelAdmin):
    list_display = ('employee_code', 'first_name', 'last_name', 'tenant', 'designation', 'status')
    list_filter = ('tenant', 'status')
    search_fields = ('employee_code', 'first_name', 'last_name', 'work_email')
    raw_id_fields = ('user', 'reporting_manager')


@admin.register(AttendanceRecord)
class AttendanceRecordAdmin(admin.ModelAdmin):
    list_display = ('employee', 'date', 'punch_in', 'punch_out', 'source')
    list_filter = ('tenant', 'source')
    date_hierarchy = 'date'
    raw_id_fields = ('employee',)


@admin.register(LeaveRequest)
class LeaveRequestAdmin(admin.ModelAdmin):
    list_display = ('employee', 'leave_type', 'start_date', 'end_date', 'days', 'status')
    list_filter = ('tenant', 'status')
    raw_id_fields = ('employee',)


for m in (HRSettings, Department, OfficeLocation, Holiday, LeaveType, Resignation, Asset, AttendanceCorrection):
    admin.site.register(m)
