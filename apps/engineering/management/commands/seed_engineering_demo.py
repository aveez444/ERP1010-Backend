"""
Dummy data for building and demoing Phase 1 (item master, BOM, routing, standard cost).

    python manage.py seed_engineering_demo --tenant STMLOK008

Safe to run again: existing items, work centres, vendors and BOMs are left as they are.
Codes follow STEAMLOK's numbering style but all values are made up.
"""
from decimal import Decimal

from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.db.models import Q

from apps.engineering import services
from apps.engineering.models import BOM, BOMLine, BOMOperation, OperationMode, ProcessType, WorkCentre
from apps.products.models import Product, UnitOfMeasure
from apps.tenants.models import Tenant
from apps.vendors.models import Vendor

ITEMS = [
    # part_no, name, item_type, purchase price (bought items), sale price (sellable items), attributes
    ('ME.CST.CAST.CS.SLTT35.15NB.BODY', 'SLTT35 15NB body casting, ASTM A216 WCB (common for SCRW/SW)', 'RAW', 200, None,
     {'model': 'SLTT35', 'size': '15NB', 'material': 'WCB'}),
    ('ME.CST.CAST.CS.SLTT35.15NB.CAP', 'SLTT35 15NB cap casting, ASTM A216 WCB', 'RAW', 55, None,
     {'model': 'SLTT35', 'size': '15NB', 'material': 'WCB'}),
    ('ME.MCH.DISC.SS420.SLTT35.15NB', 'SLTT35 15NB hardened disc, SS420', 'BOUGHT_OUT', 40, None,
     {'model': 'SLTT35', 'size': '15NB', 'material': 'SS420'}),
    ('ME.HW.GSKT.SS.SLTT35.15NB', 'SLTT35 15NB spiral wound gasket, SS', 'BOUGHT_OUT', 15, None, {'size': '15NB'}),
    ('EL.TAG.NAME.SS.001', 'SS nameplate, laser marked blank', 'BOUGHT_OUT', 10, None, {}),
    ('CH.PNT.RP.001', 'Rust preventive spray (per trap)', 'CONSUMABLE', 3, None, {}),
    ('ME.MCH.BODY.CS.SLTT35.15NB.SCRW', 'SLTT35 15NB body machined, screwed BSP', 'SEMI', None, None,
     {'model': 'SLTT35', 'size': '15NB', 'end_connection': 'SCRW'}),
    ('ME.MCH.BODY.CS.SLTT35.15NB.SW', 'SLTT35 15NB body machined, socket weld', 'SEMI', None, None,
     {'model': 'SLTT35', 'size': '15NB', 'end_connection': 'SW'}),
    ('ME.MCH.CAP.CS.SLTT35.15NB', 'SLTT35 15NB cap machined', 'SEMI', None, None, {'model': 'SLTT35', 'size': '15NB'}),
    ('ME.VLV.TD.CS.SLTT35.15NB.SCRW', 'Steamlok thermodynamic steam trap SLTT35 15NB, screwed BSP, A216 WCB, non-IBR',
     'FINISHED', None, 650, {'model': 'SLTT35', 'size': '15NB', 'end_connection': 'SCRW', 'ibr': 'No'}),
    ('ME.VLV.TD.CS.SLTT35.15NB.SW', 'Steamlok thermodynamic steam trap SLTT35 15NB, socket weld, A216 WCB, non-IBR',
     'FINISHED', None, 690, {'model': 'SLTT35', 'size': '15NB', 'end_connection': 'SW', 'ibr': 'No'}),
    ('ME.VLV.BALL.CS.15NB.#150.SCRW', 'Ball valve 15NB #150 screwed, A105 (traded)', 'TRADED', 320, 450, {'size': '15NB'}),
    ('FG.SVC.JOB.PAINT.001', 'Painting charges per piece (job work)', 'SERVICE', 8, None, {}),
]

WORK_CENTRES = [
    ('WC-CNC', 'CNC lathes (2 machines)', 'CNC', 180, 2, 2),
    ('WC-VMC', 'VMC milling', 'VMC', 220, 1, 2),
    ('WC-WASH', 'Washing & deburring', 'WASHING', 90, 1, 1),
    ('WC-ASSY', 'Assembly bench', 'ASSEMBLY', 150, 2, 1),
    ('WC-HYDRO', 'Hydro test bench (10 stations)', 'TESTING', 240, 1, 1),
]


class Command(BaseCommand):
    help = "Create demo items, work centres, a job worker and active BOMs with routings for one company."

    def add_arguments(self, parser):
        parser.add_argument('--tenant', required=True, help="Company code (subdomain) or exact company name.")

    @transaction.atomic
    def handle(self, *args, **opts):
        key = opts['tenant'].strip()
        tenant = Tenant.objects.filter(Q(subdomain__iexact=key) | Q(company_name__iexact=key)).first()
        if not tenant:
            raise CommandError(f"No company with code or name '{key}'.")

        nos, _ = UnitOfMeasure.objects.get_or_create(tenant=tenant, name='Numbers', defaults={'symbol': 'NOS'})
        ProcessType.ensure_defaults(tenant)
        pt = {p.code: p for p in ProcessType.objects.filter(tenant=tenant)}

        items = {}
        for part_no, name, typ, buy, sell, attrs in ITEMS:
            p = Product.objects.filter(tenant=tenant, part_no=part_no).first()
            if not p:
                p = Product(tenant=tenant, part_no=part_no, name=name, description=name, item_type=typ, unit=nos,
                            default_purchase_price=buy, default_sale_price=sell, attributes=attrs, hsn_code='84813000')
                p.apply_type_defaults()
                p.save()
            items[part_no] = p

        wcs = {}
        for code, name, typ, rate, machines, shifts in WORK_CENTRES:
            wcs[code], _ = WorkCentre.objects.get_or_create(
                tenant=tenant, code=code,
                defaults={'name': name, 'wc_type': typ, 'hourly_rate': rate, 'machine_count': machines,
                          'shifts_per_day': shifts})

        jw = Vendor.objects.filter(tenant=tenant, name='Shree Ganesh CNC Works (demo)').first()
        if not jw:
            jw = Vendor(tenant=tenant, name='Shree Ganesh CNC Works (demo)', vendor_type='SUBCONTRACTOR', category='MECHANICAL')
            jw.save()

        I = items
        machining = [
            (10, 'CNC facing & rough boring', 'MACHINING', OperationMode.IN_HOUSE, 'WC-CNC', '2', None, 0),
            (30, 'Wash & deburr', 'MACHINING', OperationMode.IN_HOUSE, 'WC-WASH', '1', None, 0),
        ]
        boms = [
            ('ME.MCH.BODY.CS.SLTT35.15NB.SCRW', [('ME.CST.CAST.CS.SLTT35.15NB.BODY', '1', '2')],
             machining + [(20, 'Drilling & BSP threading', 'DRILL_THREAD', OperationMode.EITHER, 'WC-VMC', '3', jw, 55)]),
            ('ME.MCH.BODY.CS.SLTT35.15NB.SW', [('ME.CST.CAST.CS.SLTT35.15NB.BODY', '1', '2')],
             machining + [(20, 'Counter-bore socket weld pocket', 'MACHINING', OperationMode.EITHER, 'WC-VMC', '4', jw, 60)]),
            ('ME.MCH.CAP.CS.SLTT35.15NB', [('ME.CST.CAST.CS.SLTT35.15NB.CAP', '1', '1')],
             [(10, 'CNC turning & seat lapping', 'MACHINING', OperationMode.IN_HOUSE, 'WC-CNC', '5', None, 0)]),
        ]
        for fg, body in (('ME.VLV.TD.CS.SLTT35.15NB.SCRW', 'ME.MCH.BODY.CS.SLTT35.15NB.SCRW'),
                         ('ME.VLV.TD.CS.SLTT35.15NB.SW', 'ME.MCH.BODY.CS.SLTT35.15NB.SW')):
            boms.append((fg,
                         [(body, '1', '0'), ('ME.MCH.CAP.CS.SLTT35.15NB', '1', '0'), ('ME.MCH.DISC.SS420.SLTT35.15NB', '1', '0'),
                          ('ME.HW.GSKT.SS.SLTT35.15NB', '1', '0'), ('EL.TAG.NAME.SS.001', '1', '0'), ('CH.PNT.RP.001', '1', '0')],
                         [(10, 'Bench assembly & torquing', 'ASSEMBLY', OperationMode.IN_HOUSE, 'WC-ASSY', '4', None, 0),
                          (20, 'Hydrostatic shell test 30 bar', 'TESTING', OperationMode.IN_HOUSE, 'WC-HYDRO', '3', None, 0),
                          (30, 'Painting', 'PAINTING', OperationMode.JOB_WORK, None, '0', jw, 8)]))

        made = 0
        for item_code, lines, ops in boms:
            item = I[item_code]
            if BOM.objects.filter(tenant=tenant, item=item).exists():
                continue
            bom = BOM.objects.create(tenant=tenant, item=item, revision=1, change_note='Demo data')
            for seq, (comp, qty, scrap) in enumerate(lines, start=1):
                BOMLine.objects.create(bom=bom, sequence=seq * 10, component=I[comp], quantity=Decimal(qty),
                                       scrap_percent=Decimal(scrap))
            for seq, name, ptype, mode, wc, minutes, vendor, rate in ops:
                BOMOperation.objects.create(bom=bom, sequence=seq, name=name, process_type=pt.get(ptype), mode=mode,
                                            work_centre=wcs.get(wc) if wc else None, std_minutes_per_piece=Decimal(minutes),
                                            default_vendor=vendor, job_work_rate=Decimal(rate))
            services.activate(bom, None)
            made += 1

        costs = services.roll_up(tenant)
        self.stdout.write(self.style.SUCCESS(
            f"{tenant.company_name}: {len(items)} items, {len(wcs)} work centres, 1 job worker, {made} new BOMs."))
        for part_no, cost in sorted(costs.items()):
            self.stdout.write(f"  {part_no:40s} standard cost ₹{Decimal(cost):,.2f}")
