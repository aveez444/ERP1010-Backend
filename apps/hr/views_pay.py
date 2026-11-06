"""Payroll, loans, expenses, tax declarations and full & final settlement API."""
import csv
import io
from datetime import date

from django.db import transaction
from django.db.models import Q, Sum
from django.http import HttpResponse
from rest_framework.decorators import action
from rest_framework.exceptions import PermissionDenied

from . import payroll, statutory
from . import models as m
from . import serializers as S
from .access import hr_admin_users
from .common import D, D0, audit, fy_label, fy_start_year, notify, parse_date, r0, settings_for, today
from .viewbase import HrCrud, HrView, bad, get_employee, ok, target_employee, year_month


class ComponentViewSet(HrCrud):
    serializer_class = S.ComponentSer
    view_cap = 'payroll.view'
    edit_cap = 'payroll.run'

    def perform_destroy(self, instance):
        if instance.is_system:
            raise PermissionDenied('System components cannot be deleted. Switch it off instead.')
        super().perform_destroy(instance)


class StructureViewSet(HrCrud):
    serializer_class = S.StructureSer
    edit_cap = 'payroll.run'

    def _lines(self, st, lines):
        if lines is None:
            return
        st.lines.all().delete()
        for i, ln in enumerate(lines):
            c = m.SalaryComponent.objects.filter(tenant=st.tenant, id=ln.get('component')).first()
            if c:
                m.StructureLine.objects.create(structure=st, component=c, calc=ln.get('calc') or c.calc, value=D(ln.get('value')), order=i)
        if st.lines.filter(calc='BALANCE').count() > 1:
            raise PermissionDenied('Only one component can be the balancing figure.')

    @transaction.atomic
    def perform_create(self, serializer):
        super().perform_create(serializer)
        self._lines(serializer.instance, self.request.data.get('lines'))
        if serializer.instance.is_default:
            m.SalaryStructure.objects.filter(tenant=self.request.tenant).exclude(id=serializer.instance.id).update(is_default=False)

    @transaction.atomic
    def perform_update(self, serializer):
        super().perform_update(serializer)
        self._lines(serializer.instance, self.request.data.get('lines'))
        if serializer.instance.is_default:
            m.SalaryStructure.objects.filter(tenant=self.request.tenant).exclude(id=serializer.instance.id).update(is_default=False)


class RunViewSet(HrCrud):
    serializer_class = S.RunSer
    view_cap = 'payroll.view'
    http_method_names = ['get', 'post', 'delete']

    def create(self, request, *args, **kwargs):
        self.ctx.require('payroll.run')
        y, mo = year_month(request.data, today())
        run, created = m.PayrollRun.objects.get_or_create(tenant=request.tenant, year=y, month=mo)
        if created:
            audit(self.ctx, request.tenant, 'payroll', run, f'Started payroll for {run.period_label}')
        return ok(S.RunSer(run).data, 201 if created else 200)

    def destroy(self, request, *args, **kwargs):
        self.ctx.require('payroll.run')
        run = self.get_object()
        if run.status in ('APPROVED', 'PAID'):
            return bad('Approved payrolls cannot be deleted.')
        return super().destroy(request, *args, **kwargs)

    def retrieve(self, request, *args, **kwargs):
        run = self.get_object()
        slips = run.payslips.select_related('employee')
        data = S.RunSer(run).data
        data['payslips'] = S.PayslipListSer(slips, many=True).data
        data['statutory'] = payroll.statutory_summary(run) if slips else None
        data['accounting'] = payroll.accounting_summary(run) if slips else None
        data['inputs'] = S.InputSer(run.inputs.select_related('employee', 'component'), many=True).data
        prev = m.PayrollRun.objects.filter(tenant=request.tenant, status__in=('APPROVED', 'PAID')).filter(
            Q(year__lt=run.year) | Q(year=run.year, month__lt=run.month)).order_by('-year', '-month').first()
        data['previous'] = {'period': prev.period_label, 'gross': str(prev.total_gross), 'net': str(prev.total_net),
                            'employees': prev.employees} if prev else None
        if prev and slips:
            prev_net = {p.employee_id: p.net_pay for p in prev.payslips.all()}
            var = []
            for p in slips:
                old = prev_net.get(p.employee_id)
                if old is None:
                    var.append({'employee': p.employee_id, 'name': p.employee.full_name, 'note': 'New in payroll this month', 'diff': str(p.net_pay)})
                elif old and abs(p.net_pay - old) / old > D('0.15'):
                    var.append({'employee': p.employee_id, 'name': p.employee.full_name, 'diff': str(p.net_pay - old),
                                'note': f'Net pay changed by {(p.net_pay - old) / old * 100:+.0f}% from last month'})
            data['variances'] = var
        return ok(data)

    @action(detail=True, methods=['post'])
    def calculate(self, request, pk=None):
        self.ctx.require('payroll.run')
        run = payroll.calculate_run(self.get_object(), request.user)
        audit(self.ctx, request.tenant, 'payroll', run, f'Calculated payroll {run.period_label}: {run.employees} people, net ₹{run.total_net}')
        return self.retrieve(request, pk=pk)

    @action(detail=True, methods=['post'])
    def approve(self, request, pk=None):
        self.ctx.require('payroll.approve')
        run = payroll.approve_run(self.get_object(), request.user)
        audit(self.ctx, request.tenant, 'payroll', run, f'Approved payroll {run.period_label}')
        return self.retrieve(request, pk=pk)

    @action(detail=True, methods=['post'])
    def reopen(self, request, pk=None):
        self.ctx.require('payroll.approve')
        run = payroll.reopen_run(self.get_object(), request.user)
        audit(self.ctx, request.tenant, 'payroll', run, f'Re-opened payroll {run.period_label}')
        return self.retrieve(request, pk=pk)

    @action(detail=True, methods=['post'])
    def paid(self, request, pk=None):
        self.ctx.require('payroll.approve')
        run = payroll.mark_paid(self.get_object(), parse_date(request.data.get('paid_on'), today()), request.data.get('reference', ''), request.user)
        audit(self.ctx, request.tenant, 'payroll', run, f'Payroll {run.period_label} marked paid')
        return self.retrieve(request, pk=pk)

    @action(detail=True, methods=['post'])
    def hold(self, request, pk=None):
        self.ctx.require('payroll.run')
        run = self.get_object()
        if run.status in ('APPROVED', 'PAID'):
            return bad('Re-open the payroll to change holds.')
        p = run.payslips.filter(employee_id=request.data.get('employee')).first()
        if not p:
            return bad('Not in this payroll.')
        p.on_hold = bool(request.data.get('hold'))
        p.hold_reason = (request.data.get('reason') or '')[:200]
        p.save(update_fields=['on_hold', 'hold_reason'])
        return ok()

    @action(detail=True, methods=['get', 'post', 'delete'])
    def inputs(self, request, pk=None):
        run = self.get_object()
        if request.method == 'GET':
            return ok(S.InputSer(run.inputs.select_related('employee', 'component'), many=True).data)
        self.ctx.require('payroll.run')
        if run.status in ('APPROVED', 'PAID'):
            return bad('Re-open the payroll to change one-off amounts.')
        if request.method == 'DELETE':
            run.inputs.filter(id=request.query_params.get('id')).delete()
            return ok()
        emp = get_employee(self.ctx, request.data.get('employee'))
        comp = m.SalaryComponent.objects.filter(tenant=request.tenant, id=request.data.get('component')).first()
        lop = request.data.get('lop_days_override')
        if not comp and lop in (None, ''):
            return bad('Choose a component (or enter loss-of-pay days).')
        inp = m.PayrollInput.objects.create(tenant=request.tenant, run=run, employee=emp, component=comp,
                                            amount=D(request.data.get('amount')), note=request.data.get('note', ''),
                                            lop_days_override=D(lop) if lop not in (None, '') else None)
        return ok(S.InputSer(inp).data, 201)

    @action(detail=True, methods=['get'], url_path='bank-file')
    def bank_file(self, request, pk=None):
        self.ctx.require('payroll.view')
        run = self.get_object()
        buf = io.StringIO()
        w = csv.writer(buf)
        w.writerow(['Employee code', 'Name', 'Bank', 'Account number', 'IFSC', 'Amount', 'Narration'])
        rows = payroll.bank_rows(run)
        for r in rows:
            w.writerow([r['code'], r['name'], r['bank'], r['account'], r['ifsc'], r['amount'], r['narration']])
        w.writerow([])
        w.writerow(['', 'TOTAL', '', '', '', str(sum((D(r['amount']) for r in rows), D0)), f'{len(rows)} transfers'])
        resp = HttpResponse(buf.getvalue(), content_type='text/csv')
        resp['Content-Disposition'] = f'attachment; filename="salary-bank-{run.year}-{run.month:02d}.csv"'
        return resp

    @action(detail=True, methods=['get'])
    def ecr(self, request, pk=None):
        self.ctx.require('payroll.view')
        run = self.get_object()
        resp = HttpResponse(payroll.pf_ecr(run), content_type='text/plain')
        resp['Content-Disposition'] = f'attachment; filename="PF-ECR-{run.year}-{run.month:02d}.txt"'
        return resp

    @action(detail=True, methods=['get'])
    def register(self, request, pk=None):
        self.ctx.require('payroll.view')
        from .exports import salary_register_xlsx
        return salary_register_xlsx(self.get_object())

    @action(detail=True, methods=['get'])
    def esi(self, request, pk=None):
        self.ctx.require('payroll.view')
        from .exports import esi_xlsx
        return esi_xlsx(self.get_object())


class PayslipView(HrView):
    def get(self, request, pk):
        p = m.Payslip.objects.filter(tenant=request.tenant, pk=pk).select_related('run', 'employee').first()
        if not p:
            return bad('Not found.', 404)
        own = self.ctx.is_self(p.employee_id)
        if not (own or self.ctx.can('payroll.view')):
            raise PermissionDenied
        if own and not self.ctx.can('payroll.view') and (p.run.status not in ('APPROVED', 'PAID') or p.on_hold):
            return bad('This payslip is not released yet.', 404)
        data = S.PayslipSer(p).data
        data['company'] = {'name': request.tenant.company_name, 'address': request.tenant.company_address}
        ytd_from = date(fy_start_year(date(p.run.year, p.run.month, 1)), 4, 1)
        ytd = m.Payslip.objects.filter(employee=p.employee, run__status__in=('APPROVED', 'PAID')).filter(
            Q(run__year__gt=ytd_from.year) | Q(run__year=ytd_from.year, run__month__gte=4)).filter(
            Q(run__year__lt=p.run.year) | Q(run__year=p.run.year, run__month__lte=p.run.month))
        data['ytd'] = {'gross': str(ytd.aggregate(t=Sum('gross'))['t'] or 0), 'net': str(ytd.aggregate(t=Sum('net_pay'))['t'] or 0),
                       'tds': str(sum((D(d_['amount']) for x in ytd for d_ in x.deductions if d_['code'] == 'TDS'), D0))}
        return ok(data)


class MyPayslipsView(HrView):
    def get(self, request):
        emp = target_employee(self.ctx, request, 'payroll.view')
        if not self.ctx.is_self(emp.id):
            self.ctx.require('payroll.view')
        qs = m.Payslip.objects.filter(employee=emp).select_related('run').order_by('-run__year', '-run__month')
        if self.ctx.is_self(emp.id) and not self.ctx.can('payroll.view'):
            qs = qs.filter(run__status__in=('APPROVED', 'PAID'), on_hold=False)
        return ok([{'id': p.id, 'period': p.run.period_label, 'year': p.run.year, 'month': p.run.month, 'gross': str(p.gross),
                    'deductions': str(p.total_deductions), 'net': str(p.net_pay), 'status': p.run.status} for p in qs])


class LoanViewSet(HrCrud):
    serializer_class = S.LoanSer
    scope_cap = 'payroll.view'
    http_method_names = ['get', 'post']

    def filter_queryset_extra(self, qs):
        if self.request.query_params.get('scope') == 'mine':
            qs = qs.filter(employee=self.ctx.employee)
        if self.request.query_params.get('status'):
            qs = qs.filter(status=self.request.query_params['status'])
        return qs.select_related('employee')

    def create(self, request, *args, **kwargs):
        d = request.data
        if d.get('employee') and not self.ctx.is_self(int(d['employee'])):
            self.ctx.require('payroll.run')
            emp = get_employee(self.ctx, d['employee'])
        else:
            emp = self.ctx.require_employee()
        amount = D(d.get('amount'))
        months = int(d.get('months') or 1)
        if amount <= 0 or months < 1 or months > 60:
            return bad('Enter the amount and 1–60 months.')
        emi = D(d.get('emi')) if d.get('emi') else r0(amount / months)
        t = today()
        nxt = (t.year + (1 if t.month == 12 else 0), 1 if t.month == 12 else t.month + 1)
        loan = m.Loan.objects.create(tenant=request.tenant, employee=emp, kind=d.get('kind', 'ADVANCE'), amount=amount, emi=emi,
                                     interest_rate=D(d.get('interest_rate')), start_year=int(d.get('start_year') or nxt[0]),
                                     start_month=int(d.get('start_month') or nxt[1]), balance=amount, reason=d.get('reason', ''))
        notify(request.tenant, hr_admin_users(request.tenant, 'payroll.approve'), f'{loan.get_kind_display()} request from {emp.full_name}',
               f'₹{amount} over {months} month(s): {loan.reason[:100]}', 'payroll/loans', 'loan')
        return ok(S.LoanSer(loan).data, 201)

    @action(detail=True, methods=['post'])
    def decide(self, request, pk=None):
        self.ctx.require('payroll.approve')
        loan = self.get_object()
        if loan.status != 'PENDING':
            return bad('Already decided.')
        if self.ctx.is_self(loan.employee_id):
            return bad('You cannot approve your own loan.')
        loan.status = 'ACTIVE' if request.data.get('approve') else 'REJECTED'
        loan.approved_by = request.user
        loan.save()
        notify(request.tenant, loan.employee.user, f'{loan.get_kind_display()} {"approved" if loan.status == "ACTIVE" else "not approved"}',
               f'₹{loan.amount}; recovery ₹{loan.emi}/month from {date(loan.start_year, loan.start_month, 1):%b %Y}.' if loan.status == 'ACTIVE' else '',
               'payroll/loans', 'loan')
        return ok(S.LoanSer(loan).data)


# ─────────────────────────────────────────────────────────────────────────────
# Tax declaration & regime comparison
# ─────────────────────────────────────────────────────────────────────────────

class DeclarationView(HrView):
    def _fy(self, request):
        return int(request.query_params.get('fy') or request.data.get('fy_start') or fy_start_year(today()))

    def get(self, request):
        if request.query_params.get('all'):
            self.ctx.require('payroll.view')
            qs = m.TaxDeclaration.objects.filter(tenant=request.tenant, fy_start=self._fy(request)).select_related('employee')
            return ok(S.DeclarationSer(qs, many=True).data)
        emp = target_employee(self.ctx, request, 'payroll.view')
        if not self.ctx.is_self(emp.id):
            self.ctx.require('payroll.view')        # line managers see their team, but not its tax and salary figures
        fy = self._fy(request)
        decl, _ = m.TaxDeclaration.objects.get_or_create(tenant=request.tenant, employee=emp, fy_start=fy,
                                                         defaults={'regime': emp.tax_regime})
        data = S.DeclarationSer(decl).data
        data['fy_label'] = fy_label(fy)
        data['fields'] = statutory.DECLARATION_FIELDS
        data['comparison'] = regime_comparison(emp, decl)
        return ok(data)

    def put(self, request):
        emp = target_employee(self.ctx, request, 'payroll.run')
        if not self.ctx.is_self(emp.id):
            self.ctx.require('payroll.run')
        fy = self._fy(request)
        decl, _ = m.TaxDeclaration.objects.get_or_create(tenant=request.tenant, employee=emp, fy_start=fy)
        if decl.status == 'VERIFIED' and not self.ctx.can('payroll.run'):
            return bad('Payroll has verified this declaration. Ask payroll to change it.')
        items = {k: str(D(v)) for k, v in (request.data.get('items') or {}).items() if k in dict((f[0], 1) for f in statutory.DECLARATION_FIELDS)}
        decl.items = items
        if request.data.get('regime') in ('NEW', 'OLD'):
            decl.regime = request.data['regime']
            emp.tax_regime = decl.regime
            emp.save(update_fields=['tax_regime'])
        if request.data.get('submit'):
            decl.status = 'SUBMITTED'
        if request.data.get('verify'):
            self.ctx.require('payroll.run')
            decl.status, decl.verified_by = 'VERIFIED', request.user
        decl.save()
        return self.get(request)


def regime_comparison(emp, decl):
    """Estimated tax for the full year under both regimes, from the current salary and this declaration."""
    sal = payroll.current_salary(emp)
    if not sal:
        return None
    s = settings_for(emp.tenant)
    annual_taxable = sum((D(x['monthly']) for x in sal.breakup if x['kind'] == 'EARNING' and x.get('taxable')), D0) * 12
    hra = sum((D(x['monthly']) for x in sal.breakup if x['code'] == 'HRA'), D0) * 12
    basic = sum((D(x['monthly']) for x in sal.breakup if x.get('is_basic_da')), D0) * 12
    items = {k: D(v) for k, v in (decl.items or {}).items()}
    pf = min(basic, D(s.pf_wage_ceiling) * 12) * D(s.pf_employee_rate) / 100 if (s.pf_enabled and emp.pf_applicable) else D0
    out = {}
    for regime in ('NEW', 'OLD'):
        rules = statutory.rules_for(regime, s.tax_slabs_override)
        gross = annual_taxable + items.get('PREV_INCOME', D0) + items.get('OTHER_INCOME', D0)
        ded = {'Standard deduction': D(rules['std_deduction'])}
        if regime == 'OLD':
            ded['HRA exemption'] = D(round(statutory.hra_exemption(float(hra), float(basic), float(items.get('RENT_MONTHLY', D0) * 12), items.get('METRO', D0) >= 1)))
            ded['Professional tax'] = D(2400) if s.pt_enabled and emp.pt_applicable else D0
            ded['80C (incl. PF)'] = min(items.get('80C', D0) + pf, D(150000))
            ded['80CCD(1B) NPS'] = min(items.get('80CCD1B', D0), D(50000))
            ded['80D health insurance'] = min(items.get('80D_SELF', D0), D(25000)) + min(items.get('80D_PARENTS', D0), D(50000))
            ded['24(b) home loan'] = min(items.get('24B', D0), D(200000))
            ded['80E / 80G / 80TTA'] = items.get('80E', D0) + items.get('80G', D0) + min(items.get('80TTA', D0), D(10000))
        taxable = max(gross - sum(ded.values(), D0), D0)
        from .payroll import _age
        tax = statutory.income_tax(taxable, regime, _age(emp.date_of_birth, today()), s.tax_slabs_override)
        out[regime] = {'gross': str(r0(gross)), 'deductions': {k: str(r0(v)) for k, v in ded.items() if v}, 'taxable': str(r0(taxable)),
                       'tax': tax, 'monthly': str(r0(D(tax['total']) / 12))}
    better = 'NEW' if out['NEW']['tax']['total'] <= out['OLD']['tax']['total'] else 'OLD'
    saving = abs(out['NEW']['tax']['total'] - out['OLD']['tax']['total'])
    return {**out, 'better': better, 'saving': saving}


# ─────────────────────────────────────────────────────────────────────────────
# Full & final settlement
# ─────────────────────────────────────────────────────────────────────────────

class SettlementViewSet(HrCrud):
    serializer_class = S.SettlementSer
    view_cap = 'payroll.view'
    http_method_names = ['get', 'post', 'patch']

    def filter_queryset_extra(self, qs):
        return qs.select_related('employee')

    def create(self, request, *args, **kwargs):
        self.ctx.require('payroll.run')
        emp = get_employee(self.ctx, request.data.get('employee'))
        sep = emp.separations.exclude(status__in=('WITHDRAWN', 'REJECTED')).order_by('-created_at').first()
        lwd = parse_date(request.data.get('last_working_day')) or (sep.last_working_day if sep else None) or emp.date_of_exit or today()
        lines = payroll.compute_settlement(emp, lwd, sep)
        earn, ded, net = payroll.settlement_totals(lines)
        st = m.Settlement.objects.filter(employee=emp, status='DRAFT').first()
        if st:
            st.lines, st.last_working_day, st.separation = lines, lwd, sep
        else:
            st = m.Settlement(tenant=request.tenant, employee=emp, separation=sep, last_working_day=lwd, lines=lines)
        st.total_earnings, st.total_deductions, st.net_amount = earn, ded, net
        st.save()
        return ok(S.SettlementSer(st).data, 201)

    def partial_update(self, request, *args, **kwargs):
        self.ctx.require('payroll.run')
        st = self.get_object()
        if st.status != 'DRAFT':
            return bad('Only draft settlements can be edited.')
        lines = request.data.get('lines')
        if isinstance(lines, list):
            st.lines = [{'label': str(x.get('label', ''))[:150], 'kind': x.get('kind', 'EARNING'), 'amount': str(D(x.get('amount'))),
                         'note': str(x.get('note', ''))[:200]} for x in lines]
            st.total_earnings, st.total_deductions, st.net_amount = payroll.settlement_totals(st.lines)
            st.save()
        return ok(S.SettlementSer(st).data)

    @action(detail=True, methods=['post'])
    def approve(self, request, pk=None):
        self.ctx.require('payroll.approve')
        st = self.get_object()
        if st.status != 'DRAFT':
            return bad('Already approved.')
        st.status, st.approved_by = 'APPROVED', request.user
        st.save()
        audit(self.ctx, request.tenant, 'settlement', st, f'Approved F&F for {st.employee.full_name}: ₹{st.net_amount}')
        return ok(S.SettlementSer(st).data)

    @action(detail=True, methods=['post'])
    def paid(self, request, pk=None):
        self.ctx.require('payroll.approve')
        st = self.get_object()
        if st.status != 'APPROVED':
            return bad('Approve it first.')
        st.status, st.paid_on = 'PAID', parse_date(request.data.get('paid_on'), today())
        st.save()
        m.Loan.objects.filter(employee=st.employee, status='ACTIVE').update(status='CLOSED', balance=0)
        return ok(S.SettlementSer(st).data)
