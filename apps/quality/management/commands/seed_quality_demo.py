"""
Demo quality data on top of seed_engineering_demo: measuring instruments (one due soon, one overdue),
inspection plans for incoming castings, machined bodies and finished traps, quality settings, and one open
in-process inspection lot — so the quality screens have something to show and production receipts of the
finished traps go through final inspection.

    python manage.py seed_quality_demo --tenant STMLOK008

Safe to run again: instruments and plans that already exist are left as they are.
"""
from datetime import timedelta
from decimal import Decimal

from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from apps.products.models import Product
from apps.quality import services
from apps.quality.models import (CharKind, InspectionLot, InspectionPlan, LotOrigin, MeasuringInstrument,
                                 PlanCharacteristic, QualitySettings, Sampling, Stage)
from apps.tenants.models import Tenant

BODY_CAST = 'ME.CST.CAST.CS.SLTT35.15NB.BODY'
CAP_CAST = 'ME.CST.CAST.CS.SLTT35.15NB.CAP'
BODY_SCRW = 'ME.MCH.BODY.CS.SLTT35.15NB.SCRW'
FG_SCRW = 'ME.VLV.TD.CS.SLTT35.15NB.SCRW'
FG_SW = 'ME.VLV.TD.CS.SLTT35.15NB.SW'

# code, name, type, make, range, least count, location, days since calibration, frequency (days)
INSTRUMENTS = [
    ('VC-01', 'Digital vernier caliper', 'Vernier', 'Mitutoyo', '0-150 mm', '0.01 mm', 'QC lab', 60, 365),
    ('MC-01', 'Outside micrometer', 'Micrometer', 'Mitutoyo', '0-25 mm', '0.001 mm', 'QC lab', 120, 365),
    ('BG-01', 'Dial bore gauge', 'Bore gauge', 'Baker', '18-35 mm', '0.01 mm', 'Machine shop', 355, 365),   # due soon
    ('TPG-01', 'Thread plug gauge 1/2" BSP', 'Thread gauge', 'Gaugetech', '1/2" BSP', 'GO / NO-GO', 'Machine shop', 400, 365),  # overdue
    ('PG-01', 'Pressure gauge, hydro bench', 'Pressure gauge', 'Wika', '0-100 bar', '1 bar', 'Hydro test bench', 30, 180),
]

# (sequence, name, kind, unit, nominal, lower, upper, method, test_pressure, hold_seconds, critical, on_certificate)
VISUAL = (10, 'Visual: no cracks, blow holes or sand inclusions', CharKind.ATTRIBUTE, '', None, None, None, 'Visual, MSS SP-55', None, None, True, False)
PLANS = [
    (BODY_CAST, Stage.INCOMING, Sampling.PERCENT, Decimal('10'), 'ASTM A216 WCB, MSS SP-55', [
        VISUAL,
        (20, 'Overall length', CharKind.MEASURE, 'mm', '75', '74.5', '76', 'Vernier', None, None, True, False),
        (30, 'Material test certificate checked', CharKind.TEXT, '', None, None, None, 'EN 10204 3.1 from foundry', None, None, False, False),
    ]),
    (CAP_CAST, Stage.INCOMING, Sampling.FIXED, Decimal('5'), 'ASTM A216 WCB', [
        VISUAL,
        (20, 'Outside diameter', CharKind.MEASURE, 'mm', '42', '41.6', '42.4', 'Vernier', None, None, True, False),
    ]),
    (BODY_SCRW, Stage.IN_PROCESS, Sampling.FIXED, Decimal('5'), 'Drawing SLTT35-B-01 rev B', [
        (10, 'Bore diameter', CharKind.MEASURE, 'mm', '22', '21.98', '22.03', 'Bore gauge', None, None, True, False),
        (20, 'BSP thread 1/2"', CharKind.ATTRIBUTE, '', None, None, None, 'Thread plug gauge GO / NO-GO', None, None, True, False),
        (30, 'Face flatness', CharKind.MEASURE, 'mm', None, None, '0.05', 'Surface plate & dial', None, None, False, False),
    ]),
] + [
    (fg, Stage.FINAL, Sampling.ALL, Decimal('0'), 'API 598, ASME B16.34', [
        (10, 'Visual & marking (nameplate, flow arrow)', CharKind.ATTRIBUTE, '', None, None, None, 'Visual', None, None, True, True),
        (20, 'Hydrostatic shell test', CharKind.PRESSURE, 'bar', None, None, None, 'API 598 table 5', Decimal('30'), 60, True, True),
        (30, 'Seat leak test (air)', CharKind.PRESSURE, 'bar', None, None, None, 'API 598, zero visible leakage', Decimal('6'), 30, True, True),
        (40, 'End-to-end length', CharKind.MEASURE, 'mm', '78', '77', '79', 'Vernier', None, None, False, True),
    ]) for fg in (FG_SCRW, FG_SW)
]


class Command(BaseCommand):
    help = "Create demo instruments, inspection plans and quality settings for one company (run seed_engineering_demo first)."

    def add_arguments(self, parser):
        parser.add_argument('--tenant', required=True, help="Company code (subdomain) or exact company name.")

    @transaction.atomic
    def handle(self, *args, **opts):
        key = opts['tenant'].strip()
        t = Tenant.objects.filter(Q(subdomain__iexact=key) | Q(company_name__iexact=key)).first()
        if not t:
            raise CommandError(f"No company with code or name '{key}'.")
        P = {p.part_no: p for p in Product.objects.filter(tenant=t, part_no__in=[BODY_CAST, CAP_CAST, BODY_SCRW, FG_SCRW, FG_SW])}
        if len(P) < 5:
            raise CommandError("Run seed_engineering_demo for this company first.")
        today = timezone.localdate()

        s = QualitySettings.for_tenant(t)
        if not s.authorised_signatory:
            s.authorised_signatory = 'R. Kulkarni'
            s.save(update_fields=['authorised_signatory', 'updated_at'])

        made_inst = 0
        for code, name, typ, make, rng, lc, loc, ago, freq in INSTRUMENTS:
            if MeasuringInstrument.objects.filter(tenant=t, code=code).exists():
                continue
            last = today - timedelta(days=ago)
            MeasuringInstrument.objects.create(
                tenant=t, code=code, name=name, instrument_type=typ, make=make, serial_no=f'SN-{code}-2024', range_text=rng,
                least_count=lc, location=loc, calibration_agency='Precision Calibration Labs (NABL)',
                calibration_frequency_days=freq, last_calibrated_on=last, calibration_due_on=last + timedelta(days=freq),
                calibration_certificate_no=f'PCL/{last.year}/{code}')
            made_inst += 1

        made_plans = 0
        for part, stage, sampling, value, std, chars in PLANS:
            if InspectionPlan.objects.filter(tenant=t, item=P[part], stage=stage).exists():
                continue
            plan = InspectionPlan.objects.create(tenant=t, item=P[part], stage=stage, sampling=sampling, sample_value=value,
                                                 standard_ref=std, notes='Demo data')
            for seq, name, kind, unit, nom, lo, hi, method, pressure, hold, crit, cert in chars:
                PlanCharacteristic.objects.create(
                    plan=plan, sequence=seq, name=name, kind=kind, unit=unit,
                    nominal=Decimal(nom) if nom else None, lower_limit=Decimal(lo) if lo else None,
                    upper_limit=Decimal(hi) if hi else None, method=method,
                    test_medium='Water' if kind == CharKind.PRESSURE and pressure and pressure > 10 else ('Air' if kind == CharKind.PRESSURE else ''),
                    test_pressure=pressure, hold_seconds=hold, is_critical=crit, on_certificate=cert)
            made_plans += 1

        lot_msg = ''
        if not InspectionLot.objects.filter(tenant=t, origin=LotOrigin.MANUAL, source_ref__startswith='[demo]').exists():
            lot = services.create_lot(t, item=P[BODY_SCRW], stage=Stage.IN_PROCESS, origin=LotOrigin.MANUAL, quantity=40,
                                      source_ref='[demo] First-off check, CNC-01', due_on=today - timedelta(days=1))
            lot_msg = f", open in-process lot {lot.lot_no}"

        self.stdout.write(self.style.SUCCESS(
            f"{t.company_name}: {made_inst} instruments, {made_plans} inspection plans{lot_msg}. "
            f"Final inspection: {s.get_final_inspection_display()}."))
