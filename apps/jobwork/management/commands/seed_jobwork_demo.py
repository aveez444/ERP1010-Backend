"""
Demo job-work data on top of seed_engineering_demo: casting stock with heat numbers, a second job worker
(painter), job-work orders, challans of different ages and a receipt with rejects — so the job-work
dashboard, ageing and ITC-04 screens have something to show.

    python manage.py seed_jobwork_demo --tenant STMLOK008
"""
from datetime import timedelta
from decimal import Decimal

from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from apps.engineering.models import ProcessType
from apps.jobwork import services
from apps.jobwork.models import JobWorkChallan, JobWorkOrder
from apps.products.models import Product
from apps.stock import services as stock
from apps.stock.models import BatchSource, MovementType
from apps.tenants.models import Tenant
from apps.vendors.models import Vendor, VendorAddress

BODY = 'ME.CST.CAST.CS.SLTT35.15NB.BODY'
CAP = 'ME.CST.CAST.CS.SLTT35.15NB.CAP'
SCRW = 'ME.MCH.BODY.CS.SLTT35.15NB.SCRW'
SW = 'ME.MCH.BODY.CS.SLTT35.15NB.SW'


class Command(BaseCommand):
    help = "Create demo job-work orders, challans and receipts for one company (run seed_engineering_demo first)."

    def add_arguments(self, parser):
        parser.add_argument('--tenant', required=True)

    @transaction.atomic
    def handle(self, *args, **opts):
        key = opts['tenant'].strip()
        t = Tenant.objects.filter(Q(subdomain__iexact=key) | Q(company_name__iexact=key)).first()
        if not t:
            raise CommandError(f"No company with code or name '{key}'.")
        items = {p.part_no: p for p in Product.objects.filter(tenant=t, part_no__in=[BODY, CAP, SCRW, SW])}
        if len(items) < 4:
            raise CommandError("Run seed_engineering_demo for this company first.")
        if JobWorkOrder.objects.filter(tenant=t, instructions__startswith='[demo]').exists():
            self.stdout.write("Demo job work already exists — nothing to do.")
            return
        today = timezone.localdate()
        cnc = Vendor.objects.filter(tenant=t, name='Shree Ganesh CNC Works (demo)').first()
        if not cnc:
            raise CommandError("Demo job worker missing; run seed_engineering_demo first.")
        if not cnc.gstin:
            cnc.gstin = '27AAHFS9999K1Z2'
            cnc.save(update_fields=['gstin'])
        painter = Vendor.objects.filter(tenant=t, name='Colour Coat Industries (demo)').first()
        if not painter:
            painter = Vendor(tenant=t, name='Colour Coat Industries (demo)', vendor_type='SUBCONTRACTOR',
                             category='MECHANICAL', gstin='27AADCC4321L1Z9')
            painter.save()
            VendorAddress.objects.create(vendor=painter, address_type='BILLING', line1='Gat 112, Chakan MIDC',
                                         city='Pune', state='Maharashtra')
        ProcessType.ensure_defaults(t)
        pt = {p.code: p for p in ProcessType.objects.filter(tenant=t)}
        stores = stock.default_warehouse(t)

        # Casting stock with heat numbers (opening stock)
        heats = {}
        for part, heat, qty, rate in ((BODY, 'H-24117', 300, 200), (BODY, 'H-24152', 200, 205), (CAP, 'H-24120', 400, 55)):
            item = items[part]
            b = stock.get_or_create_batch(t, item, heat, heat_no=heat, mtc_ref=f'MTC/{heat}', source=BatchSource.OPENING)
            if not stock.item_on_hand(t, item) or part == BODY and heat == 'H-24152':
                stock.receive(t, item, stores, qty, rate, batch=b if item.tracking == 'BATCH' else None,
                              mtype=MovementType.OPENING, remarks='Demo opening stock')
            heats[heat] = b if item.tracking == 'BATCH' else None

        def order(vendor, process, inp, out, qty, rate):
            return JobWorkOrder.objects.create(
                tenant=t, jwo_number=services.next_jwo_number(t), vendor=vendor, process_type=pt.get(process),
                input_item=items[inp], output_item=items[out], quantity=qty, rate=rate, tax_pct=Decimal('12'),
                expected_return_date=today + timedelta(days=15), instructions='[demo] Drawing rev B, threads per BSP')

        def backdate(ch, days):
            JobWorkChallan.objects.filter(pk=ch.pk).update(challan_date=today - timedelta(days=days))
            ch.refresh_from_db()

        o1 = order(cnc, 'DRILL_THREAD', BODY, SCRW, 250, Decimal('55'))
        c1 = services.create_challan(o1, {'lines': [{'item': items[BODY], 'batch': heats['H-24117'], 'quantity': 150}],
                                          'vehicle_number': 'MH14 GH 2231'})
        backdate(c1, 200)
        services.create_receipt(o1, {'receipt_date': today - timedelta(days=185), 'vendor_challan_number': 'SG/DC/118',
                                     'lines': [{'challan_line': c1.lines.first(), 'good_qty': 120, 'jw_reject_qty': 3,
                                                'material_reject_qty': 2, 'loss_qty': 0,
                                                'reject_reason': 'Thread damaged / blow hole in casting'}]})
        c2 = services.create_challan(o1, {'lines': [{'item': items[BODY], 'batch': heats['H-24152'], 'quantity': 80}]})
        backdate(c2, 20)

        o2 = order(cnc, 'MACHINING', BODY, SW, 100, Decimal('60'))
        c3 = services.create_challan(o2, {'lines': [{'item': items[BODY], 'batch': heats['H-24117'], 'quantity': 60}]})
        backdate(c3, 290)

        o3 = order(painter, 'PAINTING', SCRW, SCRW, 100, Decimal('8'))
        sb = stock.default_warehouse(t)
        scrw_batch = None
        if items[SCRW].tracking == 'BATCH':
            from apps.stock.models import Batch
            scrw_batch = Batch.objects.filter(tenant=t, item=items[SCRW]).first()
        c4 = services.create_challan(o3, {'from_warehouse': sb,
                                          'lines': [{'item': items[SCRW], 'batch': scrw_batch, 'quantity': 60}]})
        backdate(c4, 5)
        self.stdout.write(self.style.SUCCESS(
            f"Created {JobWorkOrder.objects.filter(tenant=t).count()} job-work orders and "
            f"{JobWorkChallan.objects.filter(tenant=t).count()} challans for {t.company_name}."))
