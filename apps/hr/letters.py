"""HR letters: templates with {{placeholders}} rendered for an employee or candidate (printable HTML)."""
import re

from django.utils.html import escape

from .common import today

PLACEHOLDERS = [
    ('company_name', 'Company name'), ('company_address', 'Company address'), ('today', 'Today\'s date'),
    ('employee_name', 'Employee full name'), ('first_name', 'First name'), ('employee_code', 'Employee code'),
    ('designation', 'Designation'), ('department', 'Department'), ('location', 'Work location'),
    ('date_of_joining', 'Joining date'), ('confirmation_date', 'Confirmation date'), ('last_working_day', 'Last working day'),
    ('ctc_annual', 'Annual CTC (₹)'), ('ctc_words', 'Annual CTC in words'), ('gross_monthly', 'Monthly gross (₹)'),
    ('manager_name', 'Reporting manager'), ('notice_days', 'Notice period (days)'), ('probation_end', 'Probation end date'),
    ('increment_pct', 'Last increment %'), ('effective_date', 'Last salary change date'), ('address', 'Employee address'),
    ('ref_no', 'Letter reference number'), ('signatory', 'Signed by (your name)'),
]


def _fmt_date(d):
    return d.strftime('%d %B %Y') if d else '—'


def _inr(v):
    try:
        n = int(round(float(v)))
    except (TypeError, ValueError):
        return '—'
    s = str(n)
    if len(s) <= 3:
        return s
    head, tail = s[:-3], s[-3:]
    parts = []
    while len(head) > 2:
        parts.insert(0, head[-2:])
        head = head[:-2]
    if head:
        parts.insert(0, head)
    return ','.join(parts) + ',' + tail


ONES = ['', 'One', 'Two', 'Three', 'Four', 'Five', 'Six', 'Seven', 'Eight', 'Nine', 'Ten', 'Eleven', 'Twelve', 'Thirteen',
        'Fourteen', 'Fifteen', 'Sixteen', 'Seventeen', 'Eighteen', 'Nineteen']
TENS = ['', '', 'Twenty', 'Thirty', 'Forty', 'Fifty', 'Sixty', 'Seventy', 'Eighty', 'Ninety']


def _two(n):
    return ONES[n] if n < 20 else (TENS[n // 10] + (' ' + ONES[n % 10] if n % 10 else ''))


def _three(n):
    h, r = divmod(n, 100)
    return ((ONES[h] + ' Hundred' + (' ' if r else '')) if h else '') + (_two(r) if r else '')


def words_inr(v):
    try:
        n = int(round(float(v)))
    except (TypeError, ValueError):
        return ''
    if n == 0:
        return 'Zero Rupees'
    parts = []
    for div, name in ((10 ** 7, 'Crore'), (10 ** 5, 'Lakh'), (10 ** 3, 'Thousand')):
        q, n = divmod(n, div)
        if q:
            parts.append(f'{_three(q) if q < 1000 else words_inr(q).replace(" Rupees", "")} {name}')
    if n:
        parts.append(_three(n))
    return ' '.join(parts) + ' Rupees'


def context(tenant, employee=None, candidate=None, offer=None, extra=None):
    from . import payroll
    ctx = {'company_name': tenant.company_name, 'company_address': tenant.company_address or '', 'today': _fmt_date(today())}
    if employee is not None:
        sal = payroll.current_salary(employee)
        sep = employee.separations.exclude(status__in=('WITHDRAWN', 'REJECTED')).first()
        ctx.update({
            'employee_name': employee.full_name, 'first_name': employee.first_name, 'employee_code': employee.employee_code,
            'designation': employee.designation.name if employee.designation_id else '',
            'department': employee.department.name if employee.department_id else '',
            'location': employee.location.name if employee.location_id else '',
            'date_of_joining': _fmt_date(employee.date_of_joining), 'confirmation_date': _fmt_date(employee.confirmation_date),
            'last_working_day': _fmt_date(sep.last_working_day if sep else employee.date_of_exit),
            'ctc_annual': _inr(sal.ctc_annual) if sal else '—', 'ctc_words': words_inr(sal.ctc_annual) if sal else '',
            'gross_monthly': _inr(sal.gross_monthly) if sal else '—',
            'manager_name': employee.reporting_manager.full_name if employee.reporting_manager_id else '',
            'notice_days': str(employee.notice_period_days), 'probation_end': _fmt_date(employee.probation_end_date),
            'increment_pct': f'{sal.increment_pct}%' if sal and sal.increment_pct is not None else '—',
            'effective_date': _fmt_date(sal.effective_from) if sal else '—',
            'address': employee.current_address or '',
        })
    if candidate is not None:
        ctx.update({'employee_name': candidate.name, 'first_name': candidate.name.split(' ')[0], 'address': candidate.city})
    if offer is not None:
        ctx.update({'designation': offer.designation.name if offer.designation_id else '',
                    'department': offer.department.name if offer.department_id else '',
                    'location': offer.location.name if offer.location_id else '',
                    'date_of_joining': _fmt_date(offer.joining_date), 'ctc_annual': _inr(offer.ctc_annual),
                    'ctc_words': words_inr(offer.ctc_annual)})
    ctx.update(extra or {})
    return ctx


def render(body, ctx):
    return re.sub(r'\{\{\s*(\w+)\s*\}\}', lambda m: escape(str(ctx.get(m.group(1), m.group(0)))), body)


DEFAULT_TEMPLATES = [
    ('OFFER', 'Offer letter', '''<p>Ref: {{ref_no}}<br>Date: {{today}}</p>
<p>Dear {{employee_name}},</p>
<p>We are pleased to offer you the position of <b>{{designation}}</b> in our <b>{{department}}</b> team at {{location}},
with an annual cost to company of <b>₹{{ctc_annual}}</b> ({{ctc_words}}).</p>
<p>Your expected date of joining is <b>{{date_of_joining}}</b>. You will be on probation for six months from that date.
The detailed salary break-up and terms are in the annexure / appointment letter.</p>
<p>Please sign and return a copy of this letter to confirm that you accept the offer.</p>
<p>We look forward to welcoming you to {{company_name}}.</p>
<p>For {{company_name}}<br><br><br>{{signatory}}<br>Human Resources</p>'''),
    ('APPOINTMENT', 'Appointment letter', '''<p>Ref: {{ref_no}}<br>Date: {{today}}</p>
<p>Dear {{employee_name}},</p>
<p>Further to your acceptance of our offer, we are happy to appoint you as <b>{{designation}}</b> ({{department}}) with
effect from <b>{{date_of_joining}}</b>, employee code <b>{{employee_code}}</b>. You will report to {{manager_name}}.</p>
<ol><li>Your annual CTC is ₹{{ctc_annual}}; monthly gross ₹{{gross_monthly}}, paid by bank transfer.</li>
<li>You will be on probation until {{probation_end}}.</li>
<li>After confirmation, either side may end the employment with {{notice_days}} days' notice or pay in lieu.</li>
<li>You will follow the company's policies and keep company information confidential.</li></ol>
<p>For {{company_name}}<br><br><br>{{signatory}}<br>Human Resources</p>'''),
    ('CONFIRMATION', 'Confirmation letter', '''<p>Date: {{today}}</p><p>Dear {{employee_name}},</p>
<p>We are pleased to confirm your employment as <b>{{designation}}</b> with effect from <b>{{confirmation_date}}</b>.
Thank you for your contribution during probation.</p>
<p>For {{company_name}}<br><br><br>{{signatory}}<br>Human Resources</p>'''),
    ('INCREMENT', 'Increment letter', '''<p>Date: {{today}}</p><p>Dear {{employee_name}},</p>
<p>In recognition of your performance, your annual CTC is revised to <b>₹{{ctc_annual}}</b> ({{increment_pct}} increase)
with effect from <b>{{effective_date}}</b>.</p><p>We appreciate your efforts and look forward to your continued success.</p>
<p>For {{company_name}}<br><br><br>{{signatory}}<br>Human Resources</p>'''),
    ('RELIEVING', 'Relieving letter', '''<p>Date: {{today}}</p><p>Dear {{employee_name}},</p>
<p>This is to confirm that you have been relieved from your duties as {{designation}} at the close of working hours on
<b>{{last_working_day}}</b>, after completing the exit formalities.</p><p>We wish you the very best for the future.</p>
<p>For {{company_name}}<br><br><br>{{signatory}}<br>Human Resources</p>'''),
    ('EXPERIENCE', 'Experience certificate', '''<p>Date: {{today}}</p><h3 style="text-align:center">TO WHOMSOEVER IT MAY CONCERN</h3>
<p>This is to certify that <b>{{employee_name}}</b> (employee code {{employee_code}}) worked with {{company_name}} from
<b>{{date_of_joining}}</b> to <b>{{last_working_day}}</b>. At the time of leaving, the designation was {{designation}} in the
{{department}} department.</p><p>During this period we found the work and conduct to be good. We wish them every success.</p>
<p>For {{company_name}}<br><br><br>{{signatory}}<br>Human Resources</p>'''),
    ('ADDRESS_PROOF', 'Address proof letter', '''<p>Date: {{today}}</p><h3 style="text-align:center">TO WHOMSOEVER IT MAY CONCERN</h3>
<p>This is to certify that {{employee_name}} is working with {{company_name}} as {{designation}} since {{date_of_joining}}.
As per our records, the current residential address is: {{address}}.</p>
<p>This letter is issued on the employee's request.</p><p>For {{company_name}}<br><br><br>{{signatory}}<br>Human Resources</p>'''),
]
