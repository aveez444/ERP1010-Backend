"""Excel downloads: employee list, attendance muster, leave balances, salary register, ESI contribution sheet."""
import io

from django.http import HttpResponse
from openpyxl import Workbook
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter

from .common import D, month_bounds, settings_for

HEAD = PatternFill('solid', fgColor='122C41')
HEAD_FONT = Font(color='FFFFFF', bold=True)


def _book(title, headers, rows, widths=None, money_cols=()):
    wb = Workbook()
    ws = wb.active
    ws.title = title[:31]
    ws.append(headers)
    for c in range(1, len(headers) + 1):
        cell = ws.cell(row=1, column=c)
        cell.fill, cell.font = HEAD, HEAD_FONT
        cell.alignment = Alignment(vertical='center', wrap_text=True)
    for r in rows:
        ws.append(r)
    for i, h in enumerate(headers, 1):
        ws.column_dimensions[get_column_letter(i)].width = (widths or {}).get(i, max(12, min(40, len(str(h)) + 4)))
    for col in money_cols:
        for row in ws.iter_rows(min_row=2, min_col=col, max_col=col):
            for cell in row:
                cell.number_format = '#,##,##0.00'
    ws.freeze_panes = 'B2'
    return wb


def _response(wb, filename):
    buf = io.BytesIO()
    wb.save(buf)
    resp = HttpResponse(buf.getvalue(), content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')
    resp['Content-Disposition'] = f'attachment; filename="{filename}"'
    return resp


def employees_xlsx(qs, sensitive):
    headers = ['Code', 'Name', 'Department', 'Designation', 'Grade', 'Location', 'Manager', 'Type', 'Work mode', 'Status',
               'Joined', 'Left', 'Gender', 'Date of birth', 'Work e-mail', 'Phone']
    if sensitive:
        headers += ['PAN', 'UAN', 'ESI number', 'Bank', 'Account', 'IFSC']
    rows = []
    for e in qs:
        r = [e.employee_code, e.full_name, e.department.name if e.department_id else '', e.designation.name if e.designation_id else '',
             e.grade.code if e.grade_id else '', e.location.name if e.location_id else '',
             e.reporting_manager.full_name if e.reporting_manager_id else '', e.get_employment_type_display(), e.get_work_mode_display(),
             e.get_status_display(), e.date_of_joining, e.date_of_exit, e.get_gender_display() if e.gender else '', e.date_of_birth,
             e.work_email, e.phone]
        if sensitive:
            r += [e.pan, e.uan, e.esi_number, e.bank_name, e.bank_account, e.bank_ifsc]
        rows.append(r)
    return _response(_book('Employees', headers, rows, {2: 26, 3: 22, 4: 22}), 'employees.xlsx')


def attendance_xlsx(ctx, year, month):
    from . import attendance
    from .models import Attendance, Employee
    from django.db.models import Q
    start, end = month_bounds(year, month)
    emps = Employee.objects.filter(tenant=ctx.tenant, date_of_joining__lte=end).filter(
        Q(date_of_exit__isnull=True) | Q(date_of_exit__gte=start)).exclude(status='ONBOARDING').select_related('department', 'shift')
    emps = list(ctx.scope(emps, 'attendance.view_all', 'id').order_by('first_name'))
    summary = attendance.month_summary(ctx.tenant, emps, year, month)
    cells = {}
    for a in Attendance.objects.filter(employee__in=emps, date__gte=start, date__lte=end):
        cells[(a.employee_id, a.date.day)] = a.status
    days = (end - start).days + 1
    headers = ['Code', 'Name', 'Department'] + [str(d) for d in range(1, days + 1)] + ['Present', 'Half', 'Leave', 'Absent', 'Late', 'Paid days', 'LOP days']
    rows = []
    for e in emps:
        s = summary[e.id]
        rows.append([e.employee_code, e.full_name, e.department.name if e.department_id else '']
                    + [cells.get((e.id, d), '') for d in range(1, days + 1)]
                    + [s['present'], s['half'], s['leave'], s['absent'], s['late'], float(s['paid_days']), float(s['lop_days'])])
    widths = {2: 24, 3: 18}
    widths.update({i: 4.5 for i in range(4, 4 + days)})
    return _response(_book(f'Attendance {year}-{month:02d}', headers, rows, widths), f'attendance-{year}-{month:02d}.xlsx')


def leave_xlsx(ctx):
    from . import leave
    from .models import Employee, LeaveType
    types = list(LeaveType.objects.filter(tenant=ctx.tenant, is_active=True, unlimited=False))
    emps = Employee.objects.filter(tenant=ctx.tenant, status__in=('ACTIVE', 'ON_NOTICE')).select_related('department')
    emps = ctx.scope(emps, 'leave.view_all', 'id')
    headers = ['Code', 'Name', 'Department']
    for t in types:
        headers += [f'{t.code} credited', f'{t.code} taken', f'{t.code} balance']
    rows = []
    for e in emps:
        b = {x['leave_type']: x for x in leave.balances(e)['types']}
        r = [e.employee_code, e.full_name, e.department.name if e.department_id else '']
        for t in types:
            x = b.get(t.id)
            r += [float(x['credited']), float(x['taken']), float(x['balance'])] if x else ['', '', '']
        rows.append(r)
    return _response(_book('Leave balances', headers, rows, {2: 24, 3: 18}), 'leave-balances.xlsx')


def salary_register_xlsx(run):
    slips = list(run.payslips.select_related('employee').order_by('employee__employee_code'))
    earn_codes, ded_codes, emp_codes = [], [], []
    names = {}
    for p in slips:
        for lst, codes in ((p.earnings, earn_codes), (p.deductions, ded_codes), (p.employer, emp_codes)):
            for x in lst:
                if x['code'] not in codes:
                    codes.append(x['code'])
                names[x['code']] = x['name']
    headers = (['Code', 'Name', 'Department', 'Designation', 'Days', 'Paid days', 'LOP']
               + [names[c] for c in earn_codes] + ['GROSS'] + [names[c] for c in ded_codes] + ['DEDUCTIONS', 'NET PAY']
               + [names[c] for c in emp_codes] + ['CTC / month', 'On hold'])
    rows = []
    for p in slips:
        e = {x['code']: D(x['amount']) for x in p.earnings}
        d = {x['code']: D(x['amount']) for x in p.deductions}
        r = {x['code']: D(x['amount']) for x in p.employer}
        sn = p.snapshot or {}
        rows.append([sn.get('code'), sn.get('name'), sn.get('department'), sn.get('designation'), float(p.days_in_period),
                     float(p.paid_days), float(p.lop_days)] + [float(e.get(c, 0)) for c in earn_codes] + [float(p.gross)]
                    + [float(d.get(c, 0)) for c in ded_codes] + [float(p.total_deductions), float(p.net_pay)]
                    + [float(r.get(c, 0)) for c in emp_codes] + [float(p.ctc_monthly), 'Yes' if p.on_hold else ''])
    n = len(headers)
    total = ['', 'TOTAL', '', '', '', '', ''] + [sum(row[i] for row in rows if isinstance(row[i], (int, float))) for i in range(7, n - 1)] + ['']
    rows.append(total)
    wb = _book(f'Salary {run.year}-{run.month:02d}', headers, rows, {2: 24, 3: 18, 4: 18}, money_cols=range(8, n))
    ws = wb.active
    for c in range(1, n + 1):
        ws.cell(row=len(rows) + 1, column=c).font = Font(bold=True)
    return _response(wb, f'salary-register-{run.year}-{run.month:02d}.xlsx')


def esi_xlsx(run):
    headers = ['IP number', 'IP name', 'No. of days paid', 'Total monthly wages', 'Reason code (0 if worked)', 'Last working day']
    rows = []
    for p in run.payslips.select_related('employee').order_by('employee__employee_code'):
        esi = (p.snapshot or {}).get('esi')
        if not esi:
            continue
        lwd = p.employee.date_of_exit if p.employee.date_of_exit and p.employee.date_of_exit.month == run.month and p.employee.date_of_exit.year == run.year else ''
        rows.append([p.snapshot.get('esi_number', ''), p.snapshot.get('name', ''), float(p.paid_days), float(D(esi['wage'])),
                     2 if lwd else 0, lwd])
    return _response(_book('ESI contribution', headers, rows, {2: 26}), f'ESI-{run.year}-{run.month:02d}.xlsx')
