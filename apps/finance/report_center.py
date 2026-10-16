# apps/finance/report_center.py
"""
Report centre: saved report views and scheduled report e-mails.

  REPORTS        every report that can be saved, with the settings it takes
  run_report()   → (title, subtitle, columns, rows) for any saved view, with periods like "last month"
                   worked out on the day it runs — so a weekly e-mail always shows the latest figures
  to_xlsx()      the Excel file (same look as the Export button on report screens)
  run_saved()    makes the file, keeps it in the Report centre and e-mails it when e-mail is set up
  run_due()      hourly housekeeping: every schedule whose time has come
"""

import re
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from io import BytesIO

from django.core.files.base import ContentFile
from django.utils import timezone

from .models_p3 import ReportRun, ReportSchedule

PERIODS = {
    'this_month': 'This month', 'last_month': 'Last month', 'this_quarter': 'This quarter', 'last_quarter': 'Last quarter',
    'this_fy': 'This financial year to date', 'last_fy': 'Last financial year', 'last_7_days': 'Last 7 days', 'custom': 'Fixed dates',
}
AS_OF = {'today': 'Today', 'last_month_end': 'End of last month', 'last_fy_end': 'End of last financial year', 'custom': 'Fixed date'}

REPORTS = {
    'trial_balance': {'label': 'Trial Balance', 'period': True, 'scope': True},
    'profit_loss':   {'label': 'Profit & Loss', 'period': True, 'scope': True},
    'balance_sheet': {'label': 'Balance Sheet', 'as_of': True, 'scope': True},
    'receivables':   {'label': 'Receivables ageing', 'as_of': True},
    'payables':      {'label': 'Payables ageing', 'as_of': True},
    'cash_bank':     {'label': 'Cash & bank balances', 'as_of': True},
    'day_book':      {'label': 'Day Book (posted vouchers)', 'period': True},
    'stock_summary': {'label': 'Stock summary', 'period': True},
    'tag_pnl':       {'label': 'Profit & Loss by tag', 'period': True, 'dimension': True},
    'gst_3b':        {'label': 'GSTR-3B summary (last month)', 'month': True},
}

ZERO = Decimal('0')


def _fy_start(d):
    return date(d.year if d.month >= 4 else d.year - 1, 4, 1)


def _month_start(d):
    return d.replace(day=1)


def _prev_month(d):
    end = _month_start(d) - timedelta(days=1)
    return end.replace(day=1), end


def resolve_period(params, today=None):
    today = today or timezone.localdate()
    p = params.get('period') or 'this_fy'
    if p == 'this_month':
        return _month_start(today), today
    if p == 'last_month':
        return _prev_month(today)
    if p in ('this_quarter', 'last_quarter'):
        qstart = date(today.year, ((today.month - 1) // 3) * 3 + 1, 1)
        if p == 'this_quarter':
            return qstart, today
        end = qstart - timedelta(days=1)
        return date(end.year, ((end.month - 1) // 3) * 3 + 1, 1), end
    if p == 'last_fy':
        start = _fy_start(today)
        return date(start.year - 1, 4, 1), start - timedelta(days=1)
    if p == 'last_7_days':
        return today - timedelta(days=6), today
    if p == 'custom':
        try:
            return date.fromisoformat(params['from_date']), date.fromisoformat(params['to_date'])
        except (KeyError, ValueError):
            pass
    return _fy_start(today), today


def resolve_as_of(params, today=None):
    today = today or timezone.localdate()
    a = params.get('as_of') or 'today'
    if a == 'last_month_end':
        return _month_start(today) - timedelta(days=1)
    if a == 'last_fy_end':
        return _fy_start(today) - timedelta(days=1)
    if a == 'custom' and params.get('as_of_date'):
        try:
            return date.fromisoformat(params['as_of_date'])
        except ValueError:
            pass
    return today


def _flatten(nodes, keys, out=None, depth=0):
    out = [] if out is None else out
    for n in nodes:
        row = {'name': ('    ' * n.get('depth', depth)) + n['name'], '_bold': n['type'] == 'group'}
        row.update({k: n[k] for k in keys})
        out.append(row)
        _flatten(n.get('children') or [], keys, out, depth + 1)
    return out


def _amount_cols(*pairs):
    return [{'key': k, 'label': l, 'type': 'amount'} for k, l in pairs]


def run_report(tenant, report, params, today=None):
    from . import reports
    from .dimensions import scope
    params = params or {}
    if report not in REPORTS:
        raise ValueError('Unknown report.')
    label = REPORTS[report]['label']
    q, openings, scope_label = (None, True, '')
    if REPORTS[report].get('scope') and (params.get('branch') or params.get('dimension')):
        q, openings, scope_label = scope(tenant, params.get('branch'), params.get('dimension'), params.get('value'))
    suffix = f' — {scope_label}' if scope_label else ''

    if report == 'trial_balance':
        start, end = resolve_period(params, today)
        tb = reports.trial_balance(tenant, start, end, entry_q=q, openings=openings)
        rows = _flatten(tb['rows'], ('opening', 'debit', 'credit', 'closing'))
        rows.append({'name': 'Total', '_bold': True, 'debit': tb['totals']['debit'], 'credit': tb['totals']['credit']})
        return (label + suffix, f'{start:%d %b %Y} to {end:%d %b %Y} · balances: + = debit, − = credit',
                [{'key': 'name', 'label': 'Particulars'}] + _amount_cols(('opening', 'Opening'), ('debit', 'Debit'), ('credit', 'Credit'), ('closing', 'Closing')), rows)

    if report == 'profit_loss':
        start, end = resolve_period(params, today)
        pl = reports.profit_and_loss(tenant, start, end, entry_q=q, openings=openings)
        rows = []
        for title, key, total in (('Trading income', 'trading_income', 'total_trading_income'), ('Direct costs', 'trading_expense', 'total_trading_expense')):
            rows.append({'name': title.upper(), '_bold': True, 'amount': pl[total]})
            rows += _flatten(pl[key], ('amount',))
        rows.append({'name': 'GROSS PROFIT', '_bold': True, 'amount': pl['gross_profit']})
        for title, key, total in (('Other income', 'indirect_income', 'total_indirect_income'), ('Expenses', 'indirect_expense', 'total_indirect_expense')):
            rows.append({'name': title.upper(), '_bold': True, 'amount': pl[total]})
            rows += _flatten(pl[key], ('amount',))
        rows.append({'name': 'NET PROFIT', '_bold': True, 'amount': pl['net_profit']})
        return (label + suffix, f'{start:%d %b %Y} to {end:%d %b %Y}', [{'key': 'name', 'label': 'Particulars'}] + _amount_cols(('amount', 'Amount')), rows)

    if report == 'balance_sheet':
        as_of = resolve_as_of(params, today)
        bs = reports.balance_sheet(tenant, as_of, entry_q=q, openings=openings)
        rows = [{'name': 'LIABILITIES & EQUITY', '_bold': True, 'amount': bs['total_liabilities']}]
        rows += _flatten(bs['liabilities'], ('amount',))
        rows.append({'name': 'Profit for the period', 'amount': bs['current_period_profit']})
        rows.append({'name': 'ASSETS', '_bold': True, 'amount': bs['total_assets']})
        rows += _flatten(bs['assets'], ('amount',))
        return (label + suffix, f'As on {as_of:%d %b %Y}', [{'key': 'name', 'label': 'Particulars'}] + _amount_cols(('amount', 'Amount')), rows)

    if report in ('receivables', 'payables'):
        as_of = resolve_as_of(params, today)
        o = reports.outstanding(tenant, 'receivable' if report == 'receivables' else 'payable', as_of)
        rows = []
        for p in o['parties']:
            b = {k: ZERO for k in reports.BUCKETS}
            for bill in p['bills']:
                b[bill['bucket']] += bill['pending']
            b['not_due'] += p['on_account']
            rows.append({'name': p['name'], 'phone': p['phone'], 'total': p['total'], 'overdue': p['overdue'], **b})
        rows.append({'name': 'Total', '_bold': True, 'total': o['summary']['total'], **{k: o['summary'][k] for k in reports.BUCKETS}})
        return (label, f'As on {as_of:%d %b %Y}', [{'key': 'name', 'label': 'Party'}, {'key': 'phone', 'label': 'Phone'}] + _amount_cols(
            ('total', 'Total'), ('overdue', 'Overdue'), ('not_due', 'Not due'), ('d0_30', '1–30 days'), ('d31_60', '31–60'),
            ('d61_90', '61–90'), ('d90_plus', 'Over 90')), rows)

    if report == 'cash_bank':
        from .models import Ledger, LedgerKind
        from .services import compute_balances
        as_of = resolve_as_of(params, today)
        ledgers = list(Ledger.objects.filter(tenant=tenant, kind__in=[LedgerKind.CASH, LedgerKind.BANK], is_active=True))
        bal = compute_balances(tenant, as_of, as_of, ledgers)
        rows = [{'name': l.name, 'kind': l.get_kind_display(), 'balance': bal[l.id]['closing']} for l in sorted(ledgers, key=lambda x: (x.kind, x.name))]
        rows.append({'name': 'Total', '_bold': True, 'balance': sum((r['balance'] for r in rows), ZERO)})
        return (label, f'As on {as_of:%d %b %Y} · minus = overdrawn', [{'key': 'name', 'label': 'Account'}, {'key': 'kind', 'label': 'Type'}] + _amount_cols(('balance', 'Balance')), rows)

    if report == 'day_book':
        from .models import Voucher, VoucherStatus
        start, end = resolve_period(params, today)
        vs = Voucher.objects.filter(tenant=tenant, status=VoucherStatus.POSTED, voucher_date__gte=start, voucher_date__lte=end) \
            .select_related('party_ledger').order_by('voucher_date', 'voucher_number')[:5000]
        rows = [{'date': v.voucher_date.strftime('%d-%m-%Y'), 'number': v.voucher_number, 'type': v.get_voucher_type_display(),
                 'party': v.party_ledger.name if v.party_ledger else '', 'narration': v.narration[:120], 'amount': v.amount} for v in vs]
        return (label, f'{start:%d %b %Y} to {end:%d %b %Y}', [{'key': 'date', 'label': 'Date'}, {'key': 'number', 'label': 'Voucher'},
                {'key': 'type', 'label': 'Type'}, {'key': 'party', 'label': 'Party'}, {'key': 'narration', 'label': 'Narration'}] + _amount_cols(('amount', 'Amount')), rows)

    if report == 'stock_summary':
        from .inventory import stock_summary
        start, end = resolve_period(params, today)
        s = stock_summary(tenant, start, end)
        rows = [{**r, 'name': r['name'], '_bold': False} for r in s['rows']]
        rows.append({'name': 'Total', '_bold': True, **s['totals']})
        return (label, f'{start:%d %b %Y} to {end:%d %b %Y} · weighted average cost', [{'key': 'name', 'label': 'Item'}, {'key': 'unit', 'label': 'Unit'},
                {'key': 'opening_qty', 'label': 'Opening qty'}, {'key': 'in_qty', 'label': 'In'}, {'key': 'out_qty', 'label': 'Out'},
                {'key': 'closing_qty', 'label': 'Closing qty'}] + _amount_cols(('closing_value', 'Closing value'), ('sale_value', 'Sales'), ('gross_margin', 'Gross margin')), rows)

    if report == 'tag_pnl':
        from .dimensions import tag_pnl
        start, end = resolve_period(params, today)
        t = tag_pnl(tenant, params.get('dimension'), start, end, params.get('branch'))
        cols = [{'key': 'name', 'label': 'Ledger'}] + [{'key': c['id'] or '_none', 'label': c['name'], 'type': 'amount'} for c in t['columns']] + \
            [{'key': 'total', 'label': 'Total', 'type': 'amount'}]
        rows = []
        for title, key, tot in (('INCOME', 'income', 'total_income'), ('EXPENSES', 'expense', 'total_expense')):
            rows.append({'name': title, '_bold': True, **{c['id'] or '_none': t[tot].get(c['id'], 0) for c in t['columns']},
                         'total': sum(t[tot].values())})
            rows += [{'name': '    ' + r['name'], **{c['id'] or '_none': r['amounts'].get(c['id'], 0) for c in t['columns']}, 'total': r['total']}
                     for r in t[key]]
        rows.append({'name': 'NET PROFIT', '_bold': True, **{c['id'] or '_none': t['net'].get(c['id'], 0) for c in t['columns']}, 'total': t['grand']['net']})
        return (f'{label}: {t["dimension"]["name"]}', f'{start:%d %b %Y} to {end:%d %b %Y}', cols, rows)

    if report == 'gst_3b':
        from .gst import gstr3b
        month = _prev_month(today or timezone.localdate())[0] if not params.get('month') else date.fromisoformat(params['month'][:7] + '-01')
        s = gstr3b(tenant, month)['summary']
        rows = [{'tax': k.upper(), 'liability': s['liability'].get(k, ZERO), 'itc': s['itc'].get(k, ZERO),
                 'cash': s['cash_payable'].get(k, ZERO)} for k in ('igst', 'cgst', 'sgst', 'cess') if k in s['liability'] or k in s['itc']]
        rows.append({'tax': 'Total cash to pay', '_bold': True, 'cash': s['total_cash']})
        return (label.replace(' (last month)', ''), f'{s["period"]} · outward taxable {s["outward_taxable"]:,.2f}',
                [{'key': 'tax', 'label': 'Tax'}] + _amount_cols(('liability', 'Tax on sales'), ('itc', 'Input credit'), ('cash', 'Pay in cash')), rows)
    raise ValueError('Unknown report.')


def to_xlsx(title, subtitle, columns, rows, company=''):
    from openpyxl import Workbook
    from openpyxl.styles import Alignment, Font, PatternFill
    wb = Workbook()
    ws = wb.active
    ws.title = re.sub(r'[\[\]\*\?/\\:]', ' ', title)[:31]
    ws.append([title])
    ws['A1'].font = Font(bold=True, size=13)
    ws.append([f'{company} · {subtitle}' if company else subtitle])
    ws.append([])
    ws.append([c.get('label', c['key']) for c in columns])
    header = ws.max_row
    for cell in ws[header]:
        cell.font = Font(bold=True, color='FFFFFF')
        cell.fill = PatternFill('solid', fgColor='122C41')
    for r in rows:
        values = []
        for c in columns:
            v = r.get(c['key'], '')
            if isinstance(v, Decimal):
                v = float(v)
            elif isinstance(v, (date, datetime)):
                v = v.strftime('%d-%m-%Y')
            values.append(v)
        ws.append(values)
        if r.get('_bold'):
            for cell in ws[ws.max_row]:
                cell.font = Font(bold=True)
    for i, c in enumerate(columns, start=1):
        letter = ws.cell(row=header, column=i).column_letter
        ws.column_dimensions[letter].width = 16 if c.get('type') == 'amount' else (44 if i == 1 else 18)
        if c.get('type') == 'amount':
            for r in range(header + 1, ws.max_row + 1):
                ws.cell(row=r, column=i).number_format = '#,##,##0.00;[Red]-#,##,##0.00'
                ws.cell(row=r, column=i).alignment = Alignment(horizontal='right')
    ws.freeze_panes = ws.cell(row=header + 1, column=2)
    buf = BytesIO()
    wb.save(buf)
    return buf.getvalue()


def safe_name(text):
    return ''.join(ch if ch.isalnum() or ch in ' -_' else '_' for ch in text).strip()[:60] or 'report'


def recipients_list(text):
    from django.core.validators import validate_email
    out = []
    for part in re.split(r'[,;\s]+', text or ''):
        if part:
            validate_email(part)
            out.append(part)
    return out


def run_saved(saved, schedule=None, user=None, today=None):
    from .collect import email_ready
    title, subtitle, columns, rows = run_report(saved.tenant, saved.report, saved.params, today)
    content = to_xlsx(title, subtitle, columns, rows, saved.tenant.company_name)
    stamp = timezone.localtime().strftime('%Y%m%d-%H%M')
    run = ReportRun(tenant=saved.tenant, saved_report=saved, schedule=schedule, status='DONE')
    run.file.save(f'{safe_name(saved.name)}-{stamp}.xlsx', ContentFile(content), save=False)
    if schedule:
        to = recipients_list(schedule.recipients)
        if email_ready() and to:
            from django.core.mail import EmailMessage
            msg = EmailMessage(
                f'{saved.name} — {saved.tenant.company_name}',
                f'{title}\n{subtitle}\n\nThe report is attached as an Excel file.\n'
                f'Sent automatically by ApoCorp Finance ({schedule.get_frequency_display().lower()}).',
                to=to)
            msg.attach(run.file.name.rsplit('/', 1)[-1], content,
                       'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')
            try:
                msg.send(fail_silently=False)
                run.emailed_to, run.message = ', '.join(to), f'E-mailed to {len(to)} address(es)'
            except Exception as exc:
                run.status, run.message = 'FAILED', f'E-mail failed: {exc}'[:300]
        else:
            run.status, run.message = 'SAVED', 'E-mail is not set up on the server — the file is kept in the Report centre.'
    run.save()
    return run


def next_run(schedule, after=None):
    after = timezone.localtime(after or timezone.now())
    hour = min(max(int(schedule.hour or 9), 0), 23)
    day = after.date()
    for _ in range(400):
        candidate = timezone.make_aware(datetime.combine(day, time(hour, 0)))
        ok = (schedule.frequency == 'DAILY' or
              (schedule.frequency == 'WEEKLY' and day.weekday() == schedule.weekday) or
              (schedule.frequency == 'MONTHLY' and day.day == min(max(schedule.day_of_month, 1), 28)))
        if ok and candidate > after:
            return candidate
        day += timedelta(days=1)
    return None


def run_due(tenant, now=None):
    now = now or timezone.now()
    done = []
    for s in ReportSchedule.objects.filter(tenant=tenant, is_active=True, next_run_at__lte=now).select_related('saved_report'):
        try:
            run = run_saved(s.saved_report, s)
            s.last_status = run.message or 'Done'
        except Exception as exc:
            s.last_status = f'Problem: {exc}'[:300]
        s.last_run_at = now
        s.next_run_at = next_run(s, now)
        s.save(update_fields=['last_status', 'last_run_at', 'next_run_at'])
        done.append(s)
    return done
