from django.contrib import admin

from . import models as m


@admin.register(m.Employee)
class EmployeeAdmin(admin.ModelAdmin):
    list_display = ('employee_code', 'full_name', 'department', 'designation', 'status', 'work_mode', 'tenant')
    list_filter = ('tenant', 'status', 'work_mode', 'department')
    search_fields = ('employee_code', 'first_name', 'last_name', 'work_email')


@admin.register(m.PayrollRun)
class PayrollRunAdmin(admin.ModelAdmin):
    list_display = ('tenant', 'year', 'month', 'status', 'employees', 'total_net')
    list_filter = ('tenant', 'status')


@admin.register(m.HrAuditLog)
class AuditAdmin(admin.ModelAdmin):
    list_display = ('at', 'tenant', 'user', 'action', 'summary')
    list_filter = ('tenant', 'action')
    search_fields = ('summary',)


for model in (m.HrSettings, m.Department, m.Designation, m.Grade, m.WorkLocation, m.Shift, m.Holiday, m.LeaveType,
              m.LeaveRequest, m.Attendance, m.SalaryComponent, m.SalaryStructure, m.EmployeeSalary, m.Payslip, m.Goal,
              m.ReviewCycle, m.Appraisal, m.FieldSite, m.FieldVisit, m.FieldDay, m.HrAccess, m.ExpenseClaim,
              m.JobRequisition, m.Candidate, m.Separation, m.Course, m.Asset):
    admin.site.register(model)
