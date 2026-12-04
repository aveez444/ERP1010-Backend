"""
Demo production data on top of seed_engineering_demo: a few operators (HR employees), stock of bought-out
parts and castings, a finished-goods work order with sub-orders, one sub-order part-way through with shift logs.

    python manage.py seed_production_demo --tenant STMLOK008
"""
from datetime import timedelta

from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from apps.hr.models import Employee
from apps.production import services
from apps.production.models import WorkOrder
from apps.products.models import Product
from apps.stock import services as stock
from apps.stock.models import BatchSource, MovementType
from apps.tenants.models import Tenant

FG = 'ME.VLV.TD.CS.SLTT35.15NB.SCRW'
BOUGHT = [('ME.MCH.DISC.SS420.SLTT35.15NB', 150, 40), ('ME.HW.GSKT.SS.SLTT35.15NB', 200, 15),
          ('EL.TAG.NAME.SS.001', 300, 10), ('CH.PNT.RP.001', 300, 3)]
CASTINGS = [('ME.CST.CAST.CS.SLTT35.15NB.CAP', 'H-24161', 120, 55), ('ME.CST.CAST.CS.SLTT35.15NB.BODY', 'H-24170', 120, 200)]
OPERATORS = [('OP01', 'Ramesh', 'Patil'), ('OP02', 'Suresh', 'Jadhav'), ('OP03', 'Anil', 'Shinde')]


class Command(BaseCommand):
    help = "Create demo operators, stock and work orders for one company (run seed_engineering_demo first)."

    def add_arguments(self, parser):
        parser.add_argument('--tenant', required=True)

    @transaction.atomic
    def handle(self, *args, **opts):
        key = opts['tenant'].strip()
        t = Tenant.objects.filter(Q(subdomain__iexact=key) | Q(company_name__iexact=key)).first()
        if not t:
            raise CommandError(f"No company with code or name '{key}'.")
        P = {p.part_no: p for p in Product.objects.filter(tenant=t)}
        if FG not in P:
            raise CommandError("Run seed_engineering_demo for this company first.")
        if WorkOrder.objects.filter(tenant=t, remarks__startswith='[demo]').exists():
            self.stdout.write("Demo work orders already exist — nothing to do.")
            return
        today = timezone.localdate()
        ops = []
        for code, first, last in OPERATORS:
            e = Employee.objects.filter(tenant=t, employee_code=code).first()
            if not e:
                e = Employee.objects.create(tenant=t, employee_code=code, first_name=first, last_name=last,
                                            date_of_joining=today - timedelta(days=400))
            ops.append(e)
        stores = stock.default_warehouse(t)
        for part, qty, rate in BOUGHT:
            it = P[part]
            b = stock.get_or_create_batch(t, it, 'OPEN-1', source=BatchSource.OPENING) if it.tracking == 'BATCH' else None
            stock.receive(t, it, stores, qty, rate, batch=b, mtype=MovementType.OPENING, remarks='Demo opening stock')
        for part, heat, qty, rate in CASTINGS:
            it = P[part]
            b = stock.get_or_create_batch(t, it, heat, heat_no=heat, mtc_ref=f'MTC/{heat}', source=BatchSource.OPENING) if it.tracking == 'BATCH' else None
            stock.receive(t, it, stores, qty, rate, batch=b, mtype=MovementType.OPENING, remarks='Demo opening stock')

        wo = services.create_work_order(t, P[FG], 50, None, planned_start=today, planned_end=today + timedelta(days=12),
                                        sales_order_ref='Demo customer PO 4471', priority='HIGH', remarks='[demo]')
        children = services.create_child_orders(wo)
        for c in children:
            c.remarks = f'[demo] For {wo.wo_number}'
            c.save(update_fields=['remarks'])
        cap = next((c for c in children if 'CAP' in c.item.part_no), None)
        if cap:
            services.release(cap)
            m = cap.materials.first()
            plan_batch = stock.get_or_create_batch(t, m.item, 'H-24161') if m.item.tracking == 'BATCH' else None
            services.issue_material(cap, [{'material': m, 'batch': plan_batch, 'quantity': m.required_qty}])
            op = cap.operations.first()
            for day, (good, rej, mins, who) in enumerate([(22, 1, 120, ops[0]), (18, 0, 95, ops[1])]):
                services.log_production(op, {'log_date': today - timedelta(days=1 - day), 'shift': 'A', 'operator': who,
                                             'good_qty': good, 'reject_qty': rej, 'minutes': mins,
                                             'reject_reason': 'Seat chatter' if rej else ''})
            services.receive_output(cap, {'good_qty': 35})
        self.stdout.write(self.style.SUCCESS(
            f"Created {wo.wo_number} (50 × {FG}) with sub-orders {', '.join(c.wo_number for c in children)}; "
            f"{len(ops)} operators."))
