"""One-click HR setup for a company: sensible Indian defaults that HR can change afterwards."""
from datetime import date, time
from decimal import Decimal

from django.db import transaction

from .common import settings_for, today
from .letters import DEFAULT_TEMPLATES

DEPARTMENTS = [('Management', 'MGT'), ('Sales & Marketing', 'SAL'), ('Service & Commissioning', 'SRV'), ('Engineering', 'ENG'),
               ('Production', 'PRD'), ('Purchase', 'PUR'), ('Stores & Logistics', 'STR'), ('Quality', 'QC'),
               ('Finance & Accounts', 'FIN'), ('HR & Admin', 'HR'), ('IT', 'IT')]

DESIGNATIONS = [('Managing Director', 1), ('General Manager', 2), ('Head of Department', 3), ('Manager', 4),
                ('Assistant Manager', 5), ('Senior Engineer', 6), ('Sales Executive', 6), ('Service Engineer', 6),
                ('Engineer', 7), ('Executive', 7), ('Technician', 8), ('Trainee', 9)]

GRADES = [('G1', 'Leadership', 3000000, 9000000, 90), ('G2', 'Senior management', 1800000, 3500000, 90),
          ('G3', 'Middle management', 1000000, 2000000, 60), ('G4', 'Senior staff', 600000, 1200000, 60),
          ('G5', 'Staff', 360000, 700000, 30), ('G6', 'Junior staff / trainees', 180000, 400000, 30)]

# code, name, kind, calc, value, taxable, pf_wage, esi_wage, is_basic_da, prorate, system, order
COMPONENTS = [
    ('BASIC', 'Basic salary', 'EARNING', 'PCT_CTC', 50, True, True, True, True, True, True, 1),
    ('DA', 'Dearness allowance', 'EARNING', 'FIXED', 0, True, True, True, True, True, False, 2),
    ('HRA', 'House rent allowance', 'EARNING', 'PCT_BASIC', 40, True, False, True, False, True, True, 3),
    ('CONV', 'Conveyance allowance', 'EARNING', 'FIXED', 1600, True, False, True, False, True, False, 4),
    ('LTA', 'Leave travel allowance', 'EARNING', 'FIXED', 0, True, False, True, False, True, False, 5),
    ('SPECIAL', 'Special allowance', 'EARNING', 'BALANCE', 0, True, False, True, False, True, True, 9),
    ('INCENTIVE', 'Sales incentive', 'EARNING', 'VARIABLE', 0, True, False, True, False, False, True, 20),
    ('OT', 'Overtime', 'EARNING', 'VARIABLE', 0, True, False, True, False, False, True, 21),
    ('BONUS', 'Bonus', 'EARNING', 'VARIABLE', 0, True, False, False, False, False, True, 22),
    ('ARREARS', 'Arrears', 'EARNING', 'VARIABLE', 0, True, False, True, False, False, True, 23),
    ('REIMB', 'Expense reimbursement', 'REIMBURSEMENT', 'VARIABLE', 0, False, False, False, False, False, True, 30),
    ('PF_EE', 'Provident fund', 'DEDUCTION', 'STATUTORY', 0, False, False, False, False, False, True, 40),
    ('ESI_EE', 'ESI', 'DEDUCTION', 'STATUTORY', 0, False, False, False, False, False, True, 41),
    ('PT', 'Professional tax', 'DEDUCTION', 'STATUTORY', 0, False, False, False, False, False, True, 42),
    ('TDS', 'Income tax (TDS)', 'DEDUCTION', 'STATUTORY', 0, False, False, False, False, False, True, 43),
    ('LWF_EE', 'Labour welfare fund', 'DEDUCTION', 'STATUTORY', 0, False, False, False, False, False, True, 44),
    ('LOAN', 'Loan / advance recovery', 'DEDUCTION', 'STATUTORY', 0, False, False, False, False, False, True, 45),
    ('OTHER_DED', 'Other deduction', 'DEDUCTION', 'VARIABLE', 0, False, False, False, False, False, True, 46),
    ('PF_ER', 'Employer PF', 'EMPLOYER', 'STATUTORY', 0, False, False, False, False, False, True, 60),
    ('ESI_ER', 'Employer ESI', 'EMPLOYER', 'STATUTORY', 0, False, False, False, False, False, True, 61),
    ('GRATUITY', 'Gratuity provision', 'EMPLOYER', 'STATUTORY', 0, False, False, False, False, False, True, 62),
    ('LWF_ER', 'Employer LWF', 'EMPLOYER', 'STATUTORY', 0, False, False, False, False, False, True, 63),
]

STRUCTURES = [
    ('Standard (Basic 50%)', 'Basic 50% of CTC, HRA 40% of Basic, rest Special allowance', True,
     [('BASIC', 'PCT_CTC', 50), ('HRA', 'PCT_BASIC', 40), ('SPECIAL', 'BALANCE', 0)]),
    ('Field staff (with conveyance)', 'Adds a fixed conveyance allowance for sales / service engineers', False,
     [('BASIC', 'PCT_CTC', 50), ('HRA', 'PCT_BASIC', 40), ('CONV', 'FIXED', 1600), ('SPECIAL', 'BALANCE', 0)]),
]

# name, code, paid, quota, accrual, carry, encash, half, unlimited, doc_after, gender, after_days, sandwich, color, notice
LEAVE_TYPES = [
    ('Casual leave', 'CL', True, 8, 'UPFRONT', 0, False, True, False, 0, 'ALL', 0, False, '#1565C0', 0),
    ('Sick leave', 'SL', True, 7, 'UPFRONT', 0, False, True, False, 2, 'ALL', 0, False, '#C2185B', 0),
    ('Earned / privilege leave', 'EL', True, 18, 'MONTHLY', 45, True, True, False, 0, 'ALL', 0, False, '#2E9E4A', 7),
    ('Comp-off', 'CO', True, 0, 'NONE', 0, False, True, False, 0, 'ALL', 0, False, '#0097A7', 0),
    ('Maternity leave', 'ML', True, 182, 'UPFRONT', 0, False, False, False, 0, 'F', 80, True, '#B455D6', 0),
    ('Paternity leave', 'PTL', True, 5, 'UPFRONT', 0, False, False, False, 0, 'M', 0, False, '#E8710A', 0),
    ('Bereavement leave', 'BL', True, 3, 'UPFRONT', 0, False, False, False, 0, 'ALL', 0, False, '#6B7280', 0),
    ('Loss of pay', 'LOP', False, 0, 'NONE', 0, False, True, True, 0, 'ALL', 0, False, '#9CA3AF', 0),
]

COMPETENCIES = [
    ('Customer focus', 'Understands and delivers what customers need; follows up without being asked.', 'CORE'),
    ('Ownership & accountability', 'Takes responsibility for results, keeps commitments, raises problems early.', 'CORE'),
    ('Teamwork', 'Shares information, helps colleagues, works well across departments.', 'CORE'),
    ('Problem solving', 'Finds the root cause and practical solutions; learns from mistakes.', 'CORE'),
    ('Communication', 'Clear and timely updates, written and spoken, to customers and colleagues.', 'CORE'),
    ('Safety & quality', 'Follows safety rules on site and in the plant; work is right first time.', 'FUNCTIONAL'),
    ('Technical / product knowledge', 'Knows our products and processes well enough to guide others.', 'FUNCTIONAL'),
    ('People leadership', 'Sets clear goals, coaches the team, gives honest feedback (for people managers).', 'LEADERSHIP'),
]

FIXED_HOLIDAYS = [((1, 26), 'Republic Day'), ((5, 1), 'Maharashtra Day / May Day'), ((8, 15), 'Independence Day'),
                  ((10, 2), 'Gandhi Jayanti'), ((12, 25), 'Christmas')]
FESTIVALS = {
    2026: [((1, 14), 'Makar Sankranti', True), ((3, 4), 'Holi', False), ((3, 21), 'Eid-ul-Fitr (moon dependent)', True),
           ((4, 3), 'Good Friday', False), ((9, 14), 'Ganesh Chaturthi', False), ((10, 20), 'Dussehra', False),
           ((11, 9), 'Diwali (Balipratipada)', False), ((11, 10), 'Bhai Dooj', True)],
}

SKILLS = [('Instrumentation & calibration', 'Technical'), ('Commissioning', 'Technical'), ('PLC / SCADA', 'Technical'),
          ('Process analysers', 'Technical'), ('AutoCAD', 'Technical'), ('Negotiation', 'Sales'), ('Key account management', 'Sales'),
          ('Tally / accounts', 'Finance'), ('MS Excel', 'General'), ('Customer presentation', 'Sales'),
          ('Site safety (work permit)', 'Safety'), ('Team leadership', 'Leadership')]

COURSES = [('Site safety & work permit basics', 'Safety', 'Internal', 'CLASSROOM', 4, True),
           ('Code of conduct & POSH awareness', 'Compliance', 'Internal', 'ONLINE', 1.5, True),
           ('Consultative selling', 'Sales', 'External', 'ONLINE', 8, False),
           ('Commissioning checklist & documentation', 'Technical', 'Internal', 'ON_JOB', 6, False),
           ('Advanced Excel for reports', 'General', 'Online course', 'ONLINE', 10, False)]


def holidays_for_year(tenant, year):
    from .models import Holiday
    if Holiday.objects.filter(tenant=tenant, date__year=year).exists():
        return 0
    rows = [Holiday(tenant=tenant, date=date(year, m, d), name=n) for (m, d), n in FIXED_HOLIDAYS]
    for (m, d), n, optional in FESTIVALS.get(year, []):
        rows.append(Holiday(tenant=tenant, date=date(year, m, d), name=n, is_optional=optional))
    Holiday.objects.bulk_create(rows)
    return len(rows)


@transaction.atomic
def run_setup(tenant, *, departments=True):
    from .models import (Competency, Course, Department, Designation, Grade, LeaveType, LetterTemplate, SalaryComponent,
                         SalaryStructure, Shift, Skill, StructureLine)
    from .people import DEFAULT_OFFBOARDING, DEFAULT_ONBOARDING
    s = settings_for(tenant)
    if not s.onboarding_tasks:
        s.onboarding_tasks = [{'title': t, 'owner': o, 'offset': d} for t, o, d in DEFAULT_ONBOARDING]
    if not s.offboarding_tasks:
        s.offboarding_tasks = [{'title': t, 'owner': o, 'offset': d} for t, o, d in DEFAULT_OFFBOARDING]
    if not s.increment_matrix:
        s.increment_matrix = {'5': 15, '4': 10, '3': 6, '2': 2, '1': 0}
    if departments and not Department.objects.filter(tenant=tenant).exists():
        for name, code in DEPARTMENTS:
            Department.objects.create(tenant=tenant, name=name, code=code)
    if not Designation.objects.filter(tenant=tenant).exists():
        for name, level in DESIGNATIONS:
            Designation.objects.create(tenant=tenant, name=name, level=level)
    if not Grade.objects.filter(tenant=tenant).exists():
        for i, (code, name, lo, hi, notice) in enumerate(GRADES):
            Grade.objects.create(tenant=tenant, code=code, name=name, min_ctc=lo, max_ctc=hi, notice_days=notice, order=i)
    if not Shift.objects.filter(tenant=tenant).exists():
        Shift.objects.create(tenant=tenant, name='General shift', code='GEN', start_time=time(9, 30), end_time=time(18, 30),
                             grace_minutes=15, break_minutes=60, is_default=True, color='#1565C0')
        Shift.objects.create(tenant=tenant, name='Plant — first shift', code='S1', start_time=time(7, 0), end_time=time(15, 30),
                             grace_minutes=10, break_minutes=30, color='#2E9E4A')
        Shift.objects.create(tenant=tenant, name='Plant — second shift', code='S2', start_time=time(15, 0), end_time=time(23, 30),
                             grace_minutes=10, break_minutes=30, color='#E8710A')
    comps = {}
    for code, name, kind, calc, value, taxable, pfw, esiw, basic, prorate, system, order in COMPONENTS:
        c, _ = SalaryComponent.objects.get_or_create(tenant=tenant, code=code, defaults={
            'name': name, 'kind': kind, 'calc': calc, 'value': Decimal(str(value)), 'taxable': taxable, 'pf_wage': pfw,
            'esi_wage': esiw, 'is_basic_da': basic, 'prorate': prorate, 'is_system': system, 'order': order})
        comps[code] = c
    if not SalaryStructure.objects.filter(tenant=tenant).exists():
        for name, desc, default, lines in STRUCTURES:
            st = SalaryStructure.objects.create(tenant=tenant, name=name, description=desc, is_default=default)
            for i, (code, calc, value) in enumerate(lines):
                StructureLine.objects.create(structure=st, component=comps[code], calc=calc, value=Decimal(str(value)), order=i)
    for i, (name, code, paid, quota, accrual, carry, encash, half, unlimited, doc, gender, after, sandwich, color, notice) in enumerate(LEAVE_TYPES):
        LeaveType.objects.get_or_create(tenant=tenant, code=code, defaults={
            'name': name, 'is_paid': paid, 'annual_quota': Decimal(str(quota)), 'accrual': accrual,
            'carry_forward_max': Decimal(str(carry)), 'encashable': encash, 'allow_half_day': half, 'unlimited': unlimited,
            'document_after_days': doc, 'applicable_gender': gender, 'applicable_after_days': after, 'sandwich': sandwich,
            'color': color, 'order': i, 'min_notice_days': notice})
    if not Competency.objects.filter(tenant=tenant).exists():
        for i, (name, desc, cat) in enumerate(COMPETENCIES):
            Competency.objects.create(tenant=tenant, name=name, description=desc, category=cat, order=i)
    if not LetterTemplate.objects.filter(tenant=tenant).exists():
        for kind, name, body in DEFAULT_TEMPLATES:
            LetterTemplate.objects.create(tenant=tenant, kind=kind, name=name, body=body)
    if not Skill.objects.filter(tenant=tenant).exists():
        for name, cat in SKILLS:
            Skill.objects.create(tenant=tenant, name=name, category=cat)
    if not Course.objects.filter(tenant=tenant).exists():
        for title, cat, provider, mode, hours, mandatory in COURSES:
            Course.objects.create(tenant=tenant, title=title, category=cat, provider=provider, mode=mode,
                                  duration_hours=Decimal(str(hours)), mandatory=mandatory)
    y = today().year
    holidays_for_year(tenant, y)
    holidays_for_year(tenant, y + 1)
    s.setup_done = True
    s.save()
    return s
