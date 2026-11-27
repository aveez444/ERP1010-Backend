"""
ITC-04 working file: what was sent to job workers and what came back in a return period.

Follows the sections of the GST ITC-04 form (Table 4: goods sent; Table 5A: goods received back,
with losses). Goods always come back to us before going to the next job worker, so Table 5B stays empty. Check it against the current offline
tool's template before uploading — the portal's column layout changes from time to time.
"""
from datetime import date
from decimal import Decimal
from io import BytesIO

from openpyxl import Workbook
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter

from apps.stock.models import WarehouseKind

from .models import ChallanLine, ChallanStatus, GoodsKind, ReceiptLine

UQC = {'nos': 'NOS', 'no': 'NOS', 'no.': 'NOS', 'pc': 'PCS', 'pcs': 'PCS', 'ea': 'NOS', 'each': 'NOS', 'piece': 'PCS',
       'pieces': 'PCS', 'kg': 'KGS', 'kgs': 'KGS', 'g': 'GMS', 'gm': 'GMS', 'set': 'SET', 'sets': 'SET',
       'm': 'MTR', 'mtr': 'MTR', 'mtrs': 'MTR', 'l': 'LTR', 'ltr': 'LTR', 'pair': 'PRS', 'box': 'BOX', 'ton': 'TON'}

STATE_CODES = {
    'jammu and kashmir': '01', 'himachal pradesh': '02', 'punjab': '03', 'chandigarh': '04', 'uttarakhand': '05',
    'haryana': '06', 'delhi': '07', 'rajasthan': '08', 'uttar pradesh': '09', 'bihar': '10', 'sikkim': '11',
    'arunachal pradesh': '12', 'nagaland': '13', 'manipur': '14', 'mizoram': '15', 'tripura': '16', 'meghalaya': '17',
    'assam': '18', 'west bengal': '19', 'jharkhand': '20', 'odisha': '21', 'chhattisgarh': '22', 'madhya pradesh': '23',
    'gujarat': '24', 'dadra and nagar haveli and daman and diu': '26', 'maharashtra': '27', 'karnataka': '29', 'goa': '30',
    'lakshadweep': '31', 'kerala': '32', 'tamil nadu': '33', 'puducherry': '34', 'andaman and nicobar islands': '35',
    'telangana': '36', 'andhra pradesh': '37', 'ladakh': '38',
}


def periods(year, frequency):
    """Return periods of an Indian financial year starting in April of `year`."""
    if frequency == 'HALF_YEARLY':
        return [
            {'key': f'{year}-H1', 'label': f'Apr–Sep {year}', 'from': date(year, 4, 1), 'to': date(year, 9, 30),
             'due': date(year, 10, 25)},
            {'key': f'{year}-H2', 'label': f'Oct {year}–Mar {year + 1}', 'from': date(year, 10, 1),
             'to': date(year + 1, 3, 31), 'due': date(year + 1, 4, 25)},
        ]
    return [{'key': f'{year}-FY', 'label': f'FY {year}-{str(year + 1)[2:]}', 'from': date(year, 4, 1),
             'to': date(year + 1, 3, 31), 'due': date(year + 1, 4, 25)}]


def uqc(item):
    sym = (getattr(item.unit, 'symbol', '') or getattr(item.unit, 'name', '') or '').strip().lower() if item.unit_id else ''
    return UQC.get(sym, 'OTH' if sym else 'NOS')


def vendor_gst(vendor):
    gstin = (vendor.gstin or '').strip().upper()
    state = ''
    addr = vendor.addresses.first() if hasattr(vendor, 'addresses') else None
    if addr is not None:
        gstin = gstin or (getattr(addr, 'gstin_for_address', '') or '').strip().upper()
        state = getattr(addr, 'state', '') or ''
    if gstin[:2].isdigit():
        code = gstin[:2]
    else:
        code = STATE_CODES.get(state.strip().lower(), '')
    return gstin, code, state


def _sent_rows(tenant, d1, d2):
    qs = (ChallanLine.objects.filter(challan__tenant=tenant, challan__challan_date__range=(d1, d2))
          .exclude(challan__status=ChallanStatus.CANCELLED)
          .select_related('challan', 'challan__vendor', 'challan__from_warehouse', 'item', 'item__unit')
          .order_by('challan__challan_date', 'challan__challan_number', 'id'))
    rows = []
    for l in qs:
        ch = l.challan
        gstin, code, state = vendor_gst(ch.vendor)
        rows.append({
            'onward': ch.from_warehouse.kind == WarehouseKind.JOB_WORKER,
            'gstin': gstin, 'state_code': code, 'state': state, 'vendor': ch.vendor.name,
            'challan_no': ch.challan_number, 'challan_date': ch.challan_date,
            'goods_kind': 'Capital goods' if ch.goods_kind == GoodsKind.CAPITAL else 'Inputs',
            'hsn': l.hsn_code or l.item.hsn_code or '', 'description': f"{l.item.part_no} {l.item.name}".strip(),
            'uqc': uqc(l.item), 'qty': l.quantity, 'value': l.value,
            'from_vendor': ch.from_warehouse.vendor.name if ch.from_warehouse.vendor_id else '',
        })
    return rows


def _received_rows(tenant, d1, d2):
    qs = (ReceiptLine.objects.filter(receipt__tenant=tenant, receipt__receipt_date__range=(d1, d2))
          .select_related('receipt', 'receipt__vendor', 'receipt__order__process_type', 'challan_line__challan',
                          'challan_line__item', 'challan_line__item__unit')
          .order_by('receipt__receipt_date', 'receipt__receipt_number', 'id'))
    rows = []
    for rl in qs:
        r, cl = rl.receipt, rl.challan_line
        gstin, code, state = vendor_gst(r.vendor)
        returned = rl.good_qty + rl.jw_reject_qty + rl.material_reject_qty + rl.unprocessed_qty
        rows.append({
            'gstin': gstin, 'state_code': code, 'state': state, 'vendor': r.vendor.name,
            'orig_challan_no': cl.challan.challan_number, 'orig_challan_date': cl.challan.challan_date,
            'jw_challan_no': r.vendor_challan_number or r.receipt_number,
            'jw_challan_date': r.vendor_challan_date or r.receipt_date,
            'nature': r.order.process_type.name if r.order.process_type else 'Job work',
            'hsn': cl.hsn_code or cl.item.hsn_code or '', 'description': f"{cl.item.part_no} {cl.item.name}".strip(),
            'uqc': uqc(cl.item), 'qty': returned, 'loss_uqc': uqc(cl.item) if rl.loss_qty else '',
            'loss_qty': rl.loss_qty, 'receipt_no': r.receipt_number,
            'good': rl.good_qty, 'rejected': rl.jw_reject_qty + rl.material_reject_qty, 'unprocessed': rl.unprocessed_qty,
        })
    return rows


def summary(tenant, d1, d2):
    sent, recd = _sent_rows(tenant, d1, d2), _received_rows(tenant, d1, d2)
    missing = sorted({r['vendor'] for r in sent + recd if not r['gstin'] and not r['state_code']})
    no_hsn = sorted({r['description'] for r in sent + recd if not r['hsn']})
    return {
        'sent_lines': len([r for r in sent if not r['onward']]), 'onward_lines': len([r for r in sent if r['onward']]),
        'received_lines': len(recd),
        'sent_value': sum((r['value'] for r in sent if not r['onward']), Decimal(0)),
        'sent_qty': sum((r['qty'] for r in sent if not r['onward']), Decimal(0)),
        'received_qty': sum((r['qty'] for r in recd), Decimal(0)),
        'loss_qty': sum((r['loss_qty'] for r in recd), Decimal(0)),
        'vendors_missing_gst': missing, 'items_missing_hsn': no_hsn,
        'sent': sent, 'received': recd,
    }


HEAD_FILL = PatternFill('solid', fgColor='1F3A5F')
HEAD_FONT = Font(bold=True, color='FFFFFF')
THIN = Side(style='thin', color='BBBBBB')
BOX = Border(left=THIN, right=THIN, top=THIN, bottom=THIN)


def _sheet(wb, title, intro, headers, rows):
    ws = wb.create_sheet(title)
    ws.append([intro])
    ws['A1'].font = Font(bold=True, size=12)
    ws.append([])
    ws.append(headers)
    for c in range(1, len(headers) + 1):
        cell = ws.cell(row=3, column=c)
        cell.fill, cell.font, cell.border = HEAD_FILL, HEAD_FONT, BOX
        cell.alignment = Alignment(wrap_text=True, vertical='center')
    for r in rows:
        ws.append(r)
    for row in ws.iter_rows(min_row=4, max_row=ws.max_row):
        for cell in row:
            cell.border = BOX
            if isinstance(cell.value, date):
                cell.number_format = 'DD-MM-YYYY'
            elif isinstance(cell.value, (int, float)):
                cell.number_format = '#,##0.00'
    for i, h in enumerate(headers, 1):
        ws.column_dimensions[get_column_letter(i)].width = max(12, min(40, len(h) + 4))
    ws.row_dimensions[3].height = 32
    ws.freeze_panes = 'A4'
    return ws


def build_workbook(tenant, d1, d2, period_label=''):
    data = summary(tenant, d1, d2)
    wb = Workbook()
    ws = wb.active
    ws.title = 'Summary'
    ws.append([f'ITC-04 working file — {tenant.company_name}'])
    ws['A1'].font = Font(bold=True, size=14)
    ws.append([f'GSTIN: {tenant.gstin or "—"}'])
    ws.append([f'Period: {period_label or ""} ({d1:%d-%m-%Y} to {d2:%d-%m-%Y})'])
    ws.append([])
    for k, v in [('Lines sent to job workers (Table 4)', data['sent_lines']),
                 ('Value of goods sent (₹)', float(data['sent_value'])),
                 ('Lines received back (Table 5A)', data['received_lines']),
                 ('Quantity lost in process', float(data['loss_qty']))]:
        ws.append([k, v])
    ws.append([])
    if data['vendors_missing_gst']:
        ws.append(['Job workers without GSTIN / state (fill in the vendor master):', ', '.join(data['vendors_missing_gst'])])
    if data['items_missing_hsn']:
        ws.append(['Items without HSN code:', ', '.join(data['items_missing_hsn'][:30])])
    ws.append(['Check against the current GST offline tool template before uploading.'])
    ws.column_dimensions['A'].width = 55
    ws.column_dimensions['B'].width = 40

    def f(v):
        return float(v) if isinstance(v, Decimal) else v

    _sheet(wb, '4 Sent to job worker', 'Table 4 — Inputs / capital goods sent for job work',
           ['GSTIN of job worker', 'State code', 'Job worker', 'Challan number', 'Challan date', 'Types of goods',
            'HSN', 'Description of goods', 'UQC', 'Quantity', 'Taxable value (₹)'],
           [[r['gstin'], r['state_code'], r['vendor'], r['challan_no'], r['challan_date'], r['goods_kind'], r['hsn'],
             r['description'], r['uqc'], f(r['qty']), f(r['value'])] for r in data['sent'] if not r['onward']])
    _sheet(wb, '5A Received back', 'Table 5A — Inputs / capital goods received back from job worker',
           ['GSTIN of job worker', 'State code', 'Job worker', 'Original challan no.', 'Original challan date',
            'Job worker challan no.', 'Job worker challan date', 'Nature of job work done', 'HSN', 'Description of goods',
            'UQC', 'Quantity', 'Losses UQC', 'Losses quantity', 'Our receipt no.'],
           [[r['gstin'], r['state_code'], r['vendor'], r['orig_challan_no'], r['orig_challan_date'], r['jw_challan_no'],
             r['jw_challan_date'], r['nature'], r['hsn'], r['description'], r['uqc'], f(r['qty']), r['loss_uqc'],
             f(r['loss_qty']), r['receipt_no']] for r in data['received']])
    buf = BytesIO()
    wb.save(buf)
    return buf.getvalue(), data
