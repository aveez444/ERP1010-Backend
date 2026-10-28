"""
Payroll engine (India).

  build_breakup()     CTC → monthly components (Basic, HRA, …, balancing Special allowance) incl. employer PF / ESI
  calculate_run()     one payslip per employee: loss-of-pay from attendance, PF, ESI, PT, LWF, TDS projection, loans,
                      one-off inputs and approved expense claims
  approve_run()       locks attendance, records loan repayments, marks expense claims paid, notifies employees
  outputs             bank transfer file, PF ECR, ESI sheet, PT summary, salary register, accounting summary for Finance
  compute_settlement  full & final: leave encashment, gratuity, notice recovery, loans, unreturned assets
"""
import calendar
from collections import defaultdict
from datetime import date
from decimal import Decimal

from django.db import transaction
from django.db.models import Q, Sum
from django.utils import timezone

from . import attendance, statutory
from .common import D, D0, fy_label, fy_start_year, month_bounds, notify, r0, r2, settings_for, today, years_between
from .workcal import holidays_between, working_days


class PayrollError(Exception):
    pass


# ─────────────────────────────────────────────────────────────────────────────
# Salary structure → monthly breakup
# ─────────────────────────────────────────────────────────────────────────────

def _component(tenant, code):
    from .models import SalaryComponent
    return SalaryComponent.objects.filter(tenant=tenant, code=code).first()


def build_breakup(structure, ctc_annual, s, employee=None):
    """Returns (lines, gross_monthly, warnings). Lines: [{code, name, kind, monthly, annual, taxable, pf_wage, esi_wage,
    is_basic_da, prorate}] with employer contributions (PF / ESI / gratuity provision) included so the total = CTC."""
    ctc_m = D(ctc_annual) / 12
    lines = list(structure.lines.select_related('component').all())
    warnings = []
    pf_on = s.pf_enabled and (employee is None or employee.pf_applicable)
    esi_on = s.esi_enabled and (employee is None or employee.esi_applicable)

    def amount_for(line, basic):
        calc, val = line.calc, D(line.value)
        if calc == 'FIXED':
            return val
        if calc == 'PCT_CTC':
            return ctc_m * val / 100
        if calc == 'PCT_BASIC':
            return basic * val / 100
        return D0

    fixed = []          # earnings / reimbursements except the balancing one
    balance_line = None
    employer_fixed = []
    basic = D0
    for ln in lines:            # Basic first (others may be a % of it)
        c = ln.component
        if c.code == 'BASIC' or c.is_basic_da:
            if ln.calc in ('FIXED', 'PCT_CTC'):
                basic += amount_for(ln, D0)
    for ln in lines:
        c = ln.component
        if not c.is_active or ln.calc in ('STATUTORY', 'VARIABLE'):
            continue
        if ln.calc == 'BALANCE':
            balance_line = ln
            continue
        amt = amount_for(ln, basic)
        if c.kind == 'EMPLOYER':
            employer_fixed.append((c, amt))
        elif c.kind in ('EARNING', 'REIMBURSEMENT'):
            fixed.append((c, amt))
    fixed_total = sum((a for _, a in fixed), D0)
    employer_fixed_total = sum((a for _, a in employer_fixed), D0)
    basic_da = sum((a for c, a in fixed if c.is_basic_da or c.code == 'BASIC'), D0)
    pf_base_fixed = sum((a for c, a in fixed if c.pf_wage), D0)
    esi_fixed = sum((a for c, a in fixed if c.esi_wage), D0)

    # Gross = CTC − employer contributions, which depend on gross → a few rounds settle it.
    gross = ctc_m - employer_fixed_total
    pf_er = esi_er = grat = D0
    for _ in range(8):
        bal = max(gross - fixed_total, D0)
        bal_pf = bal if balance_line is not None and balance_line.component.pf_wage else D0
        bal_esi = bal if balance_line is not None and balance_line.component.esi_wage else D0
        wage = pf_base_fixed + bal_pf
        if s.apply_50pct_wage_rule:
            wage = max(wage, gross / 2) if wage < gross / 2 else wage
        pf_er = D0
        if pf_on:
            pf_wage = wage if s.pf_on_full_wage else min(wage, D(s.pf_wage_ceiling))
            pf_er = pf_wage * D(s.pf_employer_rate) / 100
        esi_er = D0
        esi_wage = esi_fixed + bal_esi
        if esi_on and esi_wage <= D(s.esi_wage_limit):
            esi_er = esi_wage * D(s.esi_employer_rate) / 100
        grat = D0
        if s.gratuity_in_ctc:
            g_wage = max(basic_da, gross / 2) if s.apply_50pct_wage_rule else basic_da
            grat = g_wage * Decimal('0.0481')
        new_gross = ctc_m - employer_fixed_total - pf_er - esi_er - grat
        if abs(new_gross - gross) < Decimal('0.01'):
            gross = new_gross
            break
        gross = new_gross

    bal = gross - fixed_total
    if bal < 0:
        warnings.append('The fixed parts of this structure add up to more than the CTC — the balancing allowance is set to zero.')
        bal = D0
        gross = fixed_total
    if s.apply_50pct_wage_rule and gross > 0 and basic_da < gross / 2:
        warnings.append(f'Basic + DA is {basic_da / gross * 100:.0f}% of gross pay. Under the labour codes (21 Nov 2025) '
                        'allowances above 50% are treated as wages for PF and gratuity — this breakup already allows for it.')

    out = []

    def add(c, monthly, kind=None):
        m = r0(monthly)
        out.append({'code': c.code, 'name': c.name, 'kind': kind or c.kind, 'monthly': m, 'annual': m * 12,
                    'taxable': c.taxable, 'pf_wage': c.pf_wage, 'esi_wage': c.esi_wage,
                    'is_basic_da': c.is_basic_da or c.code == 'BASIC', 'prorate': c.prorate})

    for c, a in fixed:
        add(c, a)
    if balance_line is not None:
        add(balance_line.component, bal)
    for c, a in employer_fixed:
        add(c, a)
    sysmap = {'PF_ER': pf_er, 'ESI_ER': esi_er, 'GRATUITY': grat}
    for code, amt in sysmap.items():
        if amt > 0:
            c = _component(structure.tenant, code)
            if c:
                add(c, amt, 'EMPLOYER')
    gross_m = sum((x['monthly'] for x in out if x['kind'] in ('EARNING', 'REIMBURSEMENT')), D0)
    # Rounding: keep the total exactly equal to CTC by nudging the balancing allowance.
    total = sum((x['monthly'] for x in out), D0)
    diff = r0(ctc_m) - total
    if balance_line is not None and diff and abs(diff) <= 5:
        for x in out:
            if x['code'] == balance_line.component.code:
                x['monthly'] += diff
                x['annual'] = x['monthly'] * 12
                gross_m += diff
                break
    for x in out:
        x['monthly'], x['annual'] = str(x['monthly']), str(x['annual'])
    return out, gross_m, warnings


def current_salary(employee, on=None):
    from .models import EmployeeSalary
    on = on or today()
    return EmployeeSalary.objects.filter(employee=employee, effective_from__lte=on).select_related('structure').order_by('-effective_from', '-id').first()


@transaction.atomic
def set_salary(employee, *, ctc_annual, structure, effective_from, reason='JOINING', by_user=None, note=''):
    from .models import EmploymentEvent, EmployeeSalary
    s = settings_for(employee.tenant)
    prev = current_salary(employee, effective_from)
    lines, gross, warns = build_breakup(structure, ctc_annual, s, employee)
    inc = None
    if prev and prev.ctc_annual:
        inc = r2((D(ctc_annual) - prev.ctc_annual) / prev.ctc_annual * 100)
    sal = EmployeeSalary.objects.create(
        tenant=employee.tenant, employee=employee, effective_from=effective_from, ctc_annual=D(ctc_annual),
        structure=structure, breakup=lines, gross_monthly=gross, reason=reason, increment_pct=inc, note=note,
        warnings=warns, created_by=by_user)
    if prev:
        EmploymentEvent.objects.create(tenant=employee.tenant, employee=employee, kind='INCREMENT', effective_date=effective_from,
                                       details={'from': str(prev.ctc_annual), 'to': str(sal.ctc_annual), 'pct': str(inc) if inc is not None else None,
                                                'reason': reason}, note=note, created_by=by_user)
    return sal


# ─────────────────────────────────────────────────────────────────────────────
# Monthly calculation
# ─────────────────────────────────────────────────────────────────────────────

def _days_in_period(s, employee, start, end, holidays):
    if s.lop_basis == 'FIXED_30':
        return D(30)
    if s.lop_basis == 'WORKING':
        return D(len(working_days(employee.tenant, s, start, end, employee, holidays)))
    return D((end - start).days + 1)


def eligible_employees(tenant, start, end):
    from .models import Employee
    return (Employee.objects.filter(tenant=tenant, date_of_joining__lte=end)
            .filter(Q(date_of_exit__isnull=True) | Q(date_of_exit__gte=start))
            .exclude(status='ONBOARDING')
            .select_related('department', 'designation', 'location', 'shift', 'grade'))


def _age(dob, on):
    if not dob:
        return 0
    return on.year - dob.year - ((on.month, on.day) < (dob.month, dob.day))


def _ytd(employee, fy, before_run):
    """Taxable pay, TDS, PF and PT already paid this financial year (approved / paid payslips before this month)."""
    from .models import Payslip
    fy_from = date(fy, 4, 1)
    taxable = tds = pf = pt = hra = basic = D0
    months = 0
    for p in Payslip.objects.filter(employee=employee, run__status__in=('APPROVED', 'PAID')).select_related('run'):
        pd = date(p.run.year, p.run.month, 1)
        if pd < fy_from or pd >= before_run:
            continue
        months += 1
        for e in p.earnings:
            if e.get('taxable'):
                taxable += D(e['amount'])
            if e.get('code') == 'HRA':
                hra += D(e['amount'])
            if e.get('is_basic_da'):
                basic += D(e['amount'])
        for d_ in p.deductions:
            code = d_.get('code')
            if code == 'TDS':
                tds += D(d_['amount'])
            elif code == 'PF_EE':
                pf += D(d_['amount'])
            elif code == 'PT':
                pt += D(d_['amount'])
    return {'taxable': taxable, 'tds': tds, 'pf': pf, 'pt': pt, 'hra': hra, 'basic': basic, 'months': months}


def _tds(employee, s, run, cur_taxable, cur_hra, cur_basic, cur_pf, cur_pt, salary_lines, declaration):
    fy = fy_start_year(date(run.year, run.month, 1))
    period = date(run.year, run.month, 1)
    month_index = (run.month - 4) % 12                     # April = 0
    last_month = 12
    if employee.date_of_exit and employee.date_of_exit <= date(fy + 1, 3, 31):
        exit_idx = (employee.date_of_exit.month - 4) % 12 + (12 if employee.date_of_exit.year > fy + 1 else 0)
        last_month = min(12, exit_idx + 1)
    remaining = max(1, last_month - month_index)            # incl. this month
    ytd = _ytd(employee, fy, period)
    fixed_taxable = sum((D(x['monthly']) for x in salary_lines if x['kind'] == 'EARNING' and x.get('taxable')), D0)
    fixed_hra = sum((D(x['monthly']) for x in salary_lines if x['code'] == 'HRA'), D0)
    fixed_basic = sum((D(x['monthly']) for x in salary_lines if x.get('is_basic_da')), D0)
    future = remaining - 1
    items = {k: D(v) for k, v in ((declaration.items if declaration else {}) or {}).items() if str(v).strip() not in ('', 'None')}
    regime = (declaration.regime if declaration else None) or employee.tax_regime or s.default_tax_regime
    gross_salary = ytd['taxable'] + cur_taxable + fixed_taxable * future + items.get('PREV_INCOME', D0)
    other = items.get('OTHER_INCOME', D0)
    rules = statutory.rules_for(regime, s.tax_slabs_override)
    ded = {'standard': min(D(rules['std_deduction']), gross_salary)}
    if regime == 'OLD':
        pf_year = ytd['pf'] + cur_pf + cur_pf * future
        pt_year = ytd['pt'] + cur_pt + cur_pt * future
        hra_year = ytd['hra'] + cur_hra + fixed_hra * future
        basic_year = ytd['basic'] + cur_basic + fixed_basic * future
        rent_year = items.get('RENT_MONTHLY', D0) * (ytd['months'] + remaining)
        ded['hra_exemption'] = D(round(statutory.hra_exemption(float(hra_year), float(basic_year), float(rent_year), items.get('METRO', D0) >= 1)))
        ded['professional_tax'] = min(pt_year, D(2500))
        ded['80C'] = min(items.get('80C', D0) + pf_year, D(statutory.CAPS_OLD['80C']))
        ded['80CCD1B'] = min(items.get('80CCD1B', D0), D(statutory.CAPS_OLD['80CCD1B']))
        senior = _age(employee.date_of_birth, date(fy + 1, 3, 31)) >= 60
        ded['80D'] = (min(items.get('80D_SELF', D0), D(statutory.CAPS_OLD['80D_SELF_SENIOR' if senior else '80D_SELF']))
                      + min(items.get('80D_PARENTS', D0), D(statutory.CAPS_OLD['80D_PARENTS'])))
        ded['24B'] = min(items.get('24B', D0), D(statutory.CAPS_OLD['24B']))
        ded['80E'] = items.get('80E', D0)
        ded['80G'] = items.get('80G', D0)
        ded['80TTA'] = min(items.get('80TTA', D0), D(statutory.CAPS_OLD['80TTA']))
    total_ded = sum(ded.values(), D0)
    taxable = max(gross_salary + other - total_ded, D0)
    taxable = D(int(round(float(taxable) / 10.0)) * 10)     # Sec 288A: nearest ₹10
    tax = statutory.income_tax(taxable, regime, _age(employee.date_of_birth, date(fy + 1, 3, 31)), s.tax_slabs_override)
    already = ytd['tds'] + items.get('PREV_TDS', D0)
    due = max(D(tax['total']) - already, D0)
    month_tds = r0(due / remaining)
    detail = {
        'fy': fy_label(fy), 'regime': regime, 'months_left_incl_this': remaining,
        'salary_paid_so_far': str(ytd['taxable']), 'this_month_taxable': str(cur_taxable),
        'projected_rest_of_year': str(fixed_taxable * future), 'previous_employer_income': str(items.get('PREV_INCOME', D0)),
        'other_income': str(other), 'deductions': {k: str(r0(v)) for k, v in ded.items()}, 'taxable_income': str(taxable),
        'tax': tax, 'tds_so_far': str(ytd['tds']), 'previous_employer_tds': str(items.get('PREV_TDS', D0)),
        'tax_still_due': str(due), 'this_month_tds': str(month_tds),
    }
    return month_tds, detail


def _line(code, name, amount, **extra):
    return {'code': code, 'name': name, 'amount': str(r0(amount)), **extra}


def calculate_payslip(run, employee, salary, att, inputs, s, claims, loans, declaration, holidays):
    start, end = month_bounds(run.year, run.month)
    days = _days_in_period(s, employee, start, end, holidays)
    lop_override = next((i.lop_days_override for i in inputs if i.lop_days_override is not None), None)
    if s.lop_basis == 'CALENDAR':
        lop = D(att['days']) - att['paid_days']
    elif s.lop_basis == 'FIXED_30':
        lop = att['lop_days'] + Decimal(att['not_employed_days']) * Decimal(30) / Decimal(att['days'])
    else:
        nj_working = 0
        if att['not_employed_days']:
            for d in working_days(employee.tenant, s, start, end, employee, holidays):
                if d < employee.date_of_joining or (employee.date_of_exit and d > employee.date_of_exit):
                    nj_working += 1
        lop = att['lop_days'] + nj_working
    if lop_override is not None:
        lop = D(lop_override)
    lop = min(max(r2(lop), D0), days)
    paid_days = days - lop
    factor = paid_days / days if days else D0

    earnings, deductions, employer = [], [], []
    lines = salary.breakup or []
    for x in lines:
        if x['kind'] not in ('EARNING', 'REIMBURSEMENT'):
            continue
        amt = D(x['monthly']) * (factor if x.get('prorate', True) else 1)
        earnings.append(_line(x['code'], x['name'], amt, taxable=x.get('taxable', True), pf_wage=x.get('pf_wage', False),
                              esi_wage=x.get('esi_wage', True), is_basic_da=x.get('is_basic_da', False), fixed=True,
                              kind=x['kind']))
    for i in inputs:
        if not i.component or not i.amount:
            continue
        c = i.component
        if c.kind in ('EARNING', 'REIMBURSEMENT'):
            earnings.append(_line(c.code, c.name, i.amount, taxable=c.taxable, pf_wage=c.pf_wage, esi_wage=c.esi_wage,
                                  is_basic_da=False, fixed=False, kind=c.kind, note=i.note))
        elif c.kind == 'DEDUCTION':
            deductions.append(_line(c.code, c.name, i.amount, note=i.note))
    claim_total = sum((c.approved_total for c in claims), D0)
    if claim_total:
        earnings.append(_line('REIMB', 'Expense reimbursement', claim_total, taxable=False, pf_wage=False, esi_wage=False,
                              is_basic_da=False, fixed=False, kind='REIMBURSEMENT',
                              note=', '.join(c.claim_no for c in claims)))

    stat_gross = sum((D(e['amount']) for e in earnings if e['kind'] == 'EARNING'), D0)
    fixed_gross = sum((D(e['amount']) for e in earnings if e['kind'] == 'EARNING' and e.get('fixed')), D0)
    basic_da = sum((D(e['amount']) for e in earnings if e.get('is_basic_da')), D0)
    pf_base = sum((D(e['amount']) for e in earnings if e.get('pf_wage')), D0)
    pf_wage = max(pf_base, fixed_gross / 2) if s.apply_50pct_wage_rule else pf_base
    esi_wage = sum((D(e['amount']) for e in earnings if e.get('esi_wage') and e['kind'] == 'EARNING'), D0)

    pf_detail = {}
    if s.pf_enabled and employee.pf_applicable and pf_wage > 0:
        epf_wage = pf_wage if s.pf_on_full_wage else min(pf_wage, D(s.pf_wage_ceiling))
        eps_wage = min(pf_wage, D(15000))
        ee = r0(epf_wage * D(s.pf_employee_rate) / 100)
        er = r0(epf_wage * D(s.pf_employer_rate) / 100)
        eps = r0(eps_wage * Decimal('8.33') / 100) if _age(employee.date_of_birth, end) < 58 else D0
        eps = min(eps, er)
        deductions.append(_line('PF_EE', 'Provident fund', ee))
        employer.append(_line('PF_ER', 'Employer PF', er))
        pf_detail = {'epf_wage': str(r0(epf_wage)), 'eps_wage': str(r0(eps_wage)), 'edli_wage': str(r0(eps_wage)),
                     'ee': str(ee), 'er_total': str(er), 'eps': str(eps), 'epf_er': str(er - eps)}
    fixed_esi_gross = sum((D(x['monthly']) for x in lines if x['kind'] == 'EARNING' and x.get('esi_wage', True)), D0)
    esi_detail = {}
    if s.esi_enabled and employee.esi_applicable and fixed_esi_gross <= D(s.esi_wage_limit) and esi_wage > 0:
        ee = statutory.ceil_rupee(esi_wage * D(s.esi_employee_rate) / 100)
        er = statutory.ceil_rupee(esi_wage * D(s.esi_employer_rate) / 100)
        deductions.append(_line('ESI_EE', 'ESI', ee))
        employer.append(_line('ESI_ER', 'Employer ESI', er))
        esi_detail = {'wage': str(r0(esi_wage)), 'ee': str(ee), 'er': str(er)}
    pt = D0
    if s.pt_enabled and employee.pt_applicable:
        state = (employee.location.state if employee.location_id and employee.location.state else s.pt_state) or 'NONE'
        pt = statutory.professional_tax(state, stat_gross, run.month, employee.gender, s.pt_slabs_override)
        if pt:
            deductions.append(_line('PT', 'Professional tax', pt, state=state))
    if s.lwf_enabled and run.month in (s.lwf_months or []):
        if s.lwf_employee:
            deductions.append(_line('LWF_EE', 'Labour welfare fund', s.lwf_employee))
        if s.lwf_employer:
            employer.append(_line('LWF_ER', 'Employer LWF', s.lwf_employer))
    tax_detail = {}
    if s.tds_enabled:
        cur_taxable = sum((D(e['amount']) for e in earnings if e.get('taxable') and e['kind'] == 'EARNING'), D0)
        cur_hra = sum((D(e['amount']) for e in earnings if e['code'] == 'HRA'), D0)
        cur_pf = sum((D(d_['amount']) for d_ in deductions if d_['code'] == 'PF_EE'), D0)
        tds, tax_detail = _tds(employee, s, run, cur_taxable, cur_hra, basic_da, cur_pf, pt, lines, declaration)
        if tds > 0:
            deductions.append(_line('TDS', 'Income tax (TDS)', tds))
    loan_lines = []
    for loan in loans:
        emi = min(loan.emi, loan.balance)
        if emi > 0:
            deductions.append(_line('LOAN', f'{loan.get_kind_display()} recovery', emi, loan_id=loan.id))
            loan_lines.append((loan, emi))
    for x in lines:
        if x['kind'] == 'EMPLOYER' and x['code'] not in ('PF_ER', 'ESI_ER'):
            employer.append(_line(x['code'], x['name'], D(x['monthly']) * factor))

    gross = sum((D(e['amount']) for e in earnings), D0)
    total_ded = sum((D(d_['amount']) for d_ in deductions), D0)
    snap = {
        'name': employee.full_name, 'code': employee.employee_code,
        'department': employee.department.name if employee.department_id else '',
        'designation': employee.designation.name if employee.designation_id else '',
        'location': employee.location.name if employee.location_id else '', 'doj': str(employee.date_of_joining),
        'pan': employee.pan, 'uan': employee.uan, 'esi_number': employee.esi_number, 'bank_name': employee.bank_name,
        'bank_account': employee.bank_account, 'bank_ifsc': employee.bank_ifsc, 'payment_mode': employee.payment_mode,
        'attendance': {k: (str(v) if isinstance(v, Decimal) else v) for k, v in att.items() if k != 'counts'},
        'attendance_counts': att.get('counts', {}), 'pf': pf_detail, 'esi': esi_detail, 'ctc_annual': str(salary.ctc_annual),
    }
    return {
        'days_in_period': days, 'paid_days': r2(paid_days), 'lop_days': lop, 'earnings': earnings, 'deductions': deductions,
        'employer': employer, 'gross': r0(gross), 'total_deductions': r0(total_ded), 'net_pay': r0(gross - total_ded),
        'ctc_monthly': r0(salary.ctc_annual / 12), 'pf_wage': r0(pf_wage), 'esi_wage': r0(esi_wage), 'tax_detail': tax_detail,
        'snapshot': snap,
    }


@transaction.atomic
def calculate_run(run, by_user):
    from .models import EmployeeSalary, ExpenseClaim, Loan, Payslip, TaxDeclaration
    if run.status in ('APPROVED', 'PAID'):
        raise PayrollError('This payroll is already approved. Re-open it first to change it.')
    s = settings_for(run.tenant)
    start, end = month_bounds(run.year, run.month)
    holds = {p.employee_id: (p.on_hold, p.hold_reason) for p in run.payslips.all()}
    run.payslips.all().delete()
    emps = list(eligible_employees(run.tenant, start, end))
    att = attendance.month_summary(run.tenant, emps, run.year, run.month)
    holidays = holidays_between(run.tenant, start, end)
    inputs = defaultdict(list)
    for i in run.inputs.select_related('component'):
        inputs[i.employee_id].append(i)
    claims = defaultdict(list)
    for c in ExpenseClaim.objects.filter(tenant=run.tenant, status='APPROVED', pay_via='PAYROLL', paid_in_run__isnull=True):
        claims[c.employee_id].append(c)
    loans = defaultdict(list)
    for ln in Loan.objects.filter(tenant=run.tenant, status='ACTIVE', balance__gt=0):
        if (ln.start_year, ln.start_month) <= (run.year, run.month):
            loans[ln.employee_id].append(ln)
    fy = fy_start_year(start)
    decls = {d.employee_id: d for d in TaxDeclaration.objects.filter(tenant=run.tenant, fy_start=fy)}
    warnings, made = [], []
    for emp in emps:
        sal = (EmployeeSalary.objects.filter(employee=emp, effective_from__lte=end).order_by('-effective_from', '-id').first())
        if not sal:
            warnings.append({'employee': emp.id, 'name': emp.full_name, 'message': 'No salary set — left out of this payroll.'})
            continue
        if sal.effective_from > start and EmployeeSalary.objects.filter(employee=emp, effective_from__lt=sal.effective_from).exists():
            warnings.append({'employee': emp.id, 'name': emp.full_name,
                             'message': f'Salary changed on {sal.effective_from:%d %b}; the new salary is used for the whole month. Add arrears / recovery as a one-off if needed.'})
        res = calculate_payslip(run, emp, sal, att[emp.id], inputs[emp.id], s, claims[emp.id], loans[emp.id], decls.get(emp.id), holidays)
        if D(res['net_pay']) < 0:
            warnings.append({'employee': emp.id, 'name': emp.full_name, 'message': 'Deductions are more than pay — net pay is negative.'})
        if not emp.bank_account and emp.payment_mode == 'BANK':
            warnings.append({'employee': emp.id, 'name': emp.full_name, 'message': 'No bank account — will not be in the bank file.'})
        if res['lop_days'] >= 5:
            warnings.append({'employee': emp.id, 'name': emp.full_name, 'message': f'{res["lop_days"].normalize():f} days loss of pay — check attendance.'})
        hold = holds.get(emp.id, (False, ''))
        made.append(Payslip(tenant=run.tenant, run=run, employee=emp, on_hold=hold[0], hold_reason=hold[1], **res))
    Payslip.objects.bulk_create(made)
    _totals(run)
    run.warnings = warnings
    run.status = 'CALCULATED'
    run.calculated_by, run.calculated_at = by_user, timezone.now()
    run.save()
    return run


def _totals(run):
    agg = run.payslips.aggregate(g=Sum('gross'), d=Sum('total_deductions'), n=Sum('net_pay'))
    run.employees = run.payslips.count()
    run.total_gross, run.total_deductions, run.total_net = agg['g'] or D0, agg['d'] or D0, agg['n'] or D0
    run.total_employer = sum((D(x['amount']) for p in run.payslips.all() for x in p.employer), D0)


@transaction.atomic
def approve_run(run, by_user):
    from .models import Attendance, ExpenseClaim, LoanRepayment
    if run.status != 'CALCULATED':
        raise PayrollError('Calculate the payroll first.')
    start, end = month_bounds(run.year, run.month)
    pay_date = end
    for p in run.payslips.select_related('employee'):
        for d_ in p.deductions:
            if d_.get('code') == 'LOAN' and d_.get('loan_id'):
                from .models import Loan
                loan = Loan.objects.select_for_update().get(id=d_['loan_id'])
                amt = D(d_['amount'])
                LoanRepayment.objects.create(loan=loan, payslip=p, date=pay_date, amount=amt, note=f'Salary {run.period_label}')
                loan.balance = max(loan.balance - amt, D0)
                if loan.balance == 0:
                    loan.status = 'CLOSED'
                loan.save(update_fields=['balance', 'status'])
        for e in p.earnings:
            if e.get('code') == 'REIMB':
                ExpenseClaim.objects.filter(tenant=run.tenant, employee=p.employee, status='APPROVED', pay_via='PAYROLL',
                                            paid_in_run__isnull=True).update(status='PAID', paid_in_run=run, paid_on=pay_date)
    Attendance.objects.filter(tenant=run.tenant, date__gte=start, date__lte=end,
                              employee_id__in=run.payslips.values('employee_id')).update(is_locked=True)
    run.status, run.approved_by, run.approved_at = 'APPROVED', by_user, timezone.now()
    run.save()
    users = [p.employee.user for p in run.payslips.select_related('employee__user') if p.employee.user_id and not p.on_hold]
    notify(run.tenant, users, f'Your payslip for {run.period_label} is ready', 'Open My pay → Payslips to see it.', 'me/payslips', 'payroll')
    return run


@transaction.atomic
def reopen_run(run, by_user):
    from .models import Attendance, ExpenseClaim, LoanRepayment
    if run.status != 'APPROVED':
        raise PayrollError('Only an approved (not yet paid) payroll can be re-opened.')
    for rep in LoanRepayment.objects.filter(payslip__run=run).select_related('loan'):
        loan = rep.loan
        loan.balance += rep.amount
        loan.status = 'ACTIVE'
        loan.save(update_fields=['balance', 'status'])
        rep.delete()
    ExpenseClaim.objects.filter(paid_in_run=run).update(status='APPROVED', paid_in_run=None, paid_on=None)
    start, end = month_bounds(run.year, run.month)
    Attendance.objects.filter(tenant=run.tenant, date__gte=start, date__lte=end).update(is_locked=False)
    run.status = 'CALCULATED'
    run.approved_by = None
    run.approved_at = None
    run.save()
    return run


def mark_paid(run, paid_on, reference, by_user):
    if run.status != 'APPROVED':
        raise PayrollError('Approve the payroll before marking it paid.')
    run.status, run.paid_on, run.payment_reference = 'PAID', paid_on, reference[:80]
    run.save()
    return run


# ─────────────────────────────────────────────────────────────────────────────
# Outputs
# ─────────────────────────────────────────────────────────────────────────────

def bank_rows(run):
    rows = []
    for p in run.payslips.select_related('employee').order_by('employee__employee_code'):
        sn = p.snapshot
        if p.on_hold or D(p.net_pay) <= 0 or sn.get('payment_mode', 'BANK') != 'BANK' or not sn.get('bank_account'):
            continue
        rows.append({'code': sn['code'], 'name': sn['name'], 'account': sn['bank_account'], 'ifsc': sn['bank_ifsc'],
                     'bank': sn['bank_name'], 'amount': str(p.net_pay), 'narration': f'SALARY {calendar.month_abbr[run.month].upper()} {run.year}'})
    return rows


def pf_ecr(run):
    """EPFO ECR 2.0 text: UAN#~#Name#~#Gross#~#EPF wages#~#EPS wages#~#EDLI wages#~#EE share#~#EPS#~#ER diff#~#NCP days#~#Refund."""
    lines = []
    for p in run.payslips.select_related('employee').order_by('employee__employee_code'):
        pf = p.snapshot.get('pf') or {}
        if not pf:
            continue
        lines.append('#~#'.join([
            p.snapshot.get('uan') or '', (p.snapshot.get('name') or '').upper(), str(int(D(p.gross))),
            str(int(D(pf['epf_wage']))), str(int(D(pf['eps_wage']))), str(int(D(pf['edli_wage']))),
            str(int(D(pf['ee']))), str(int(D(pf['eps']))), str(int(D(pf['epf_er']))), str(int(round(float(p.lop_days)))), '0']))
    return '\n'.join(lines)


def statutory_summary(run):
    pf_ee = pf_eps = pf_epf_er = edli = esi_ee = esi_er = pt = tds = lwf_ee = lwf_er = D0
    pf_count = esi_count = 0
    pt_states = defaultdict(lambda: {'employees': 0, 'amount': D0})
    for p in run.payslips.all():
        pf = p.snapshot.get('pf') or {}
        if pf:
            pf_count += 1
            pf_ee += D(pf['ee'])
            pf_eps += D(pf['eps'])
            pf_epf_er += D(pf['epf_er'])
            edli += D(pf['edli_wage'])
        esi = p.snapshot.get('esi') or {}
        if esi:
            esi_count += 1
            esi_ee += D(esi['ee'])
            esi_er += D(esi['er'])
        for d_ in p.deductions:
            if d_['code'] == 'PT':
                pt += D(d_['amount'])
                st = pt_states[d_.get('state', '')]
                st['employees'] += 1
                st['amount'] += D(d_['amount'])
            elif d_['code'] == 'TDS':
                tds += D(d_['amount'])
            elif d_['code'] == 'LWF_EE':
                lwf_ee += D(d_['amount'])
        for e in p.employer:
            if e['code'] == 'LWF_ER':
                lwf_er += D(e['amount'])
    admin = max(r0(edli * Decimal('0.005')), D(500) if pf_count else D0)
    edli_charge = r0(edli * Decimal('0.005'))
    return {
        'pf': {'employees': pf_count, 'employee_share': str(pf_ee), 'eps': str(pf_eps), 'epf_employer': str(pf_epf_er),
               'admin_charges': str(admin), 'edli': str(edli_charge),
               'total_challan': str(pf_ee + pf_eps + pf_epf_er + admin + edli_charge)},
        'esi': {'employees': esi_count, 'employee_share': str(esi_ee), 'employer_share': str(esi_er), 'total': str(esi_ee + esi_er)},
        'pt': {'total': str(pt), 'by_state': [{'state': k, 'state_name': statutory.STATE_NAMES.get(k, k), 'employees': v['employees'],
                                               'amount': str(v['amount'])} for k, v in pt_states.items()]},
        'tds': {'total': str(tds)}, 'lwf': {'employee': str(lwf_ee), 'employer': str(lwf_er)},
    }


def accounting_summary(run):
    """The journal Finance should post for this payroll (Dr expenses, Cr payables) — used by the ERP link later."""
    salary = reimb = er_pf = er_esi = er_other = D0
    pay = defaultdict(lambda: D0)
    for p in run.payslips.all():
        for e in p.earnings:
            if e.get('kind') == 'REIMBURSEMENT' or e['code'] == 'REIMB':
                reimb += D(e['amount'])
            else:
                salary += D(e['amount'])
        for e in p.employer:
            if e['code'] == 'PF_ER':
                er_pf += D(e['amount'])
            elif e['code'] == 'ESI_ER':
                er_esi += D(e['amount'])
            elif e['code'] == 'LWF_ER':
                er_other += D(e['amount'])
        for d_ in p.deductions:
            code = d_['code']
            key = {'PF_EE': 'PF payable', 'ESI_EE': 'ESI payable', 'PT': 'Professional tax payable', 'TDS': 'TDS payable (192)',
                   'LWF_EE': 'LWF payable', 'LOAN': 'Staff loans & advances'}.get(code, 'Other deductions payable')
            pay[key] += D(d_['amount'])
        pay['Salary payable'] += D(p.net_pay)
    pay['PF payable'] += er_pf
    pay['ESI payable'] += er_esi
    if er_other:
        pay['LWF payable'] += er_other
    debit = [('Salaries & wages', salary), ('Employer PF contribution', er_pf), ('Employer ESI contribution', er_esi),
             ('Employer LWF', er_other), ('Expense reimbursements', reimb)]
    dr = [{'ledger': k, 'amount': str(v)} for k, v in debit if v]
    cr = [{'ledger': k, 'amount': str(v)} for k, v in pay.items() if v]
    return {'debit': dr, 'credit': cr, 'total_debit': str(sum((v for _, v in debit), D0)), 'total_credit': str(sum(pay.values(), D0))}


# ─────────────────────────────────────────────────────────────────────────────
# Full & final settlement
# ─────────────────────────────────────────────────────────────────────────────

def compute_settlement(employee, lwd, separation=None):
    from . import leave
    from .models import Asset, ExpenseClaim, Loan
    s = settings_for(employee.tenant)
    sal = current_salary(employee, lwd)
    lines = []
    if not sal:
        return [{'label': 'No salary on record — enter amounts by hand', 'kind': 'EARNING', 'amount': '0', 'note': ''}]
    monthly = {x['code']: D(x['monthly']) for x in sal.breakup}
    basic_da = sum((D(x['monthly']) for x in sal.breakup if x.get('is_basic_da')), D0)
    gross = sum((D(x['monthly']) for x in sal.breakup if x['kind'] == 'EARNING'), D0)
    wage = max(basic_da, gross / 2) if s.apply_50pct_wage_rule else basic_da

    lines.append({'label': f'Salary up to {lwd:%d %b %Y}', 'kind': 'INFO', 'amount': '0',
                  'note': 'Paid through the regular payroll for that month.'})
    bal = leave.balances(employee, leave.leave_year(lwd, s))
    for b in bal['types']:
        if b['encashable'] and b['balance'] > 0:
            per_day = basic_da / 30
            lines.append({'label': f'Leave encashment — {b["name"]} ({b["balance"].normalize():f} days)', 'kind': 'EARNING',
                          'amount': str(r0(per_day * b['balance'])), 'note': 'Basic + DA ÷ 30 per day'})
    yrs = years_between(employee.date_of_joining, lwd)
    completed = int(yrs) + (1 if yrs - int(yrs) >= 0.5 else 0)
    min_years = 1 if employee.employment_type == 'FIXED_TERM' else s.gratuity_min_years
    if yrs >= min_years or (separation and separation.kind == 'DEATH'):
        grat = min(r0(wage * 15 * completed / 26), D(2000000))
        lines.append({'label': f'Gratuity ({completed} years)', 'kind': 'EARNING', 'amount': str(grat),
                      'note': '15 days × (last wages ÷ 26) × completed years; capped at ₹20 lakh'})
    else:
        lines.append({'label': 'Gratuity', 'kind': 'INFO', 'amount': '0',
                      'note': f'Not due — {yrs:.1f} years of service (needs {min_years}).'})
    if separation and not separation.notice_waived and separation.kind == 'RESIGNATION':
        served = (lwd - separation.submitted_on).days
        short = max(0, separation.notice_days - served)
        if short:
            lines.append({'label': f'Notice period shortfall ({short} days)', 'kind': 'DEDUCTION',
                          'amount': str(r0(gross / 30 * short)), 'note': 'Gross ÷ 30 per day not served (waive it on the exit if agreed)'})
    for loan in Loan.objects.filter(employee=employee, status='ACTIVE', balance__gt=0):
        lines.append({'label': f'{loan.get_kind_display()} still due', 'kind': 'DEDUCTION', 'amount': str(loan.balance), 'note': ''})
    pending = ExpenseClaim.objects.filter(employee=employee, status='APPROVED', paid_in_run__isnull=True).aggregate(t=Sum('approved_total'))['t']
    if pending:
        lines.append({'label': 'Approved expense claims not yet paid', 'kind': 'EARNING', 'amount': str(pending), 'note': ''})
    for a in Asset.objects.filter(assigned_to=employee, status='ASSIGNED'):
        lines.append({'label': f'Asset not returned: {a.name} ({a.asset_code})', 'kind': 'DEDUCTION', 'amount': str(a.cost),
                      'note': 'Remove this line once the asset is returned'})
    return lines


def settlement_totals(lines):
    earn = sum((D(x['amount']) for x in lines if x['kind'] == 'EARNING'), D0)
    ded = sum((D(x['amount']) for x in lines if x['kind'] == 'DEDUCTION'), D0)
    return earn, ded, earn - ded
