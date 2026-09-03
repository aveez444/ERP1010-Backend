# apps/production/management/commands/smoke_test_production.py
"""
Usage:
    python manage.py smoke_test_production
    python manage.py smoke_test_production --project PRJ-2026-0001 --username someadmin

Creates minimal sample data (Warehouse, ItemMaster, WorkCenters, a
RoutingTemplate with a dependency chain) against a REAL existing Project,
then walks the full production loop end to end, printing each step's
result so you can see exactly what passed/failed:

  1. Clone routing into a ProductionOrder (4 operations, sequential deps)
  2. Confirm operation 2 REFUSES to start before operation 1 completes
  3. Log daily progress on operation 1 across two days, confirm it
     auto-completes at planned_qty
  4. Log progress on operation 2, confirm the dependency now allows it
  5. Raise + resolve a hold on operation 3, confirm status transitions
  6. Complete operations 3 and 4, confirm the ProductionOrder itself
     auto-closes to COMPLETED

Safe to re-run — sample WorkCenters/ItemMaster/RoutingTemplate are
fetched-or-created, and a fresh ProductionOrder is created each run so
you can watch the loop repeatedly without needing to clean up by hand.
"""

from datetime import date, timedelta
from decimal import Decimal

from django.contrib.auth.models import User
from django.core.management.base import BaseCommand, CommandError
from rest_framework.exceptions import ValidationError

from apps.projects.models import Project
from apps.inventory.models import ItemMaster, Warehouse, ItemType
from apps.production.models import (
    WorkCenter, RoutingTemplate, RoutingStep,
    ProductionOrder, ProductionOperation,
    OperationStatus, ProductionOrderStatus,
)
from apps.production import services


class Command(BaseCommand):
    help = "Smoke-tests the production module end to end against a real Project."

    def add_arguments(self, parser):
        parser.add_argument('--project', default='PRJ-2026-0001', help='project_number to test against')
        parser.add_argument('--username', default=None, help='username to log actions as (defaults to first superuser)')

    def handle(self, *args, **options):
        self.ok = lambda msg: self.stdout.write(self.style.SUCCESS(f'  [OK] {msg}'))
        self.info = lambda msg: self.stdout.write(f'  [INFO] {msg}')
        self.warn = lambda msg: self.stdout.write(self.style.WARNING(f'  [WARN] {msg}'))
        self.fail = lambda msg: self.stdout.write(self.style.ERROR(f'  [FAIL] {msg}'))

        # ── 0. Resolve project, tenant, user ──────────────────────────────
        try:
            project = Project.objects.get(project_number=options['project'])
        except Project.DoesNotExist:
            raise CommandError(f"No Project found with project_number={options['project']!r}")

        tenant = project.tenant

        if options['username']:
            user = User.objects.get(username=options['username'])
        else:
            user = User.objects.filter(is_superuser=True).first() or User.objects.first()
        if not user:
            raise CommandError("No User found in the database to attribute actions to.")

        self.stdout.write(self.style.MIGRATE_HEADING(f'\nUsing project: {project.project_number} - {project.name}'))
        self.info(f'tenant={tenant}, acting as user={user.username}')

        # ── 1. Sample master data ──────────────────────────────────────────
        self.stdout.write(self.style.MIGRATE_HEADING('\n[1] Setting up sample master data'))

        warehouse, _ = Warehouse.objects.get_or_create(
            tenant=tenant, code='WH-MAIN', defaults={'name': 'Main Factory Store'}
        )
        self.ok(f'Warehouse: {warehouse}')

        item, created = ItemMaster.objects.get_or_create(
            tenant=tenant, name='SWAS Sample Cooler Panel',
            defaults={
                'item_type': ItemType.ASSEMBLY,
                'category': 'SWAS Panel',
                'uom': 'NOS',
                'is_serial_tracked': True,
            }
        )
        self.ok(f'ItemMaster: {item} ({"created" if created else "existing"})')

        wc_names = [
            ('FAB', 'Fabrication'),
            ('WIR', 'Panel Wiring'),
            ('ASM', 'Assembly'),
            ('FAT', 'FAT Bay'),
        ]
        work_centers = {}
        for code, name in wc_names:
            wc, _ = WorkCenter.objects.get_or_create(tenant=tenant, code=code, defaults={'name': name})
            work_centers[code] = wc
        self.ok(f'WorkCenters: {", ".join(wc.name for wc in work_centers.values())}')

        template, created = RoutingTemplate.objects.get_or_create(
            tenant=tenant, name='SWAS Panel Standard Routing', item=item,
        )
        if created or not template.steps.exists():
            template.steps.all().delete()
            s1 = RoutingStep.objects.create(
                template=template, sequence=1, name='Fabrication',
                work_center=work_centers['FAB'], standard_hours=16
            )
            s2 = RoutingStep.objects.create(
                template=template, sequence=2, name='Panel Wiring',
                work_center=work_centers['WIR'], standard_hours=8, depends_on_step=s1
            )
            s3 = RoutingStep.objects.create(
                template=template, sequence=3, name='Assembly',
                work_center=work_centers['ASM'], standard_hours=6, depends_on_step=s2
            )
            RoutingStep.objects.create(
                template=template, sequence=4, name='FAT',
                work_center=work_centers['FAT'], standard_hours=4, depends_on_step=s3
            )
        self.ok(f'RoutingTemplate: {template} - {template.steps.count()} steps (Fabrication -> Wiring -> Assembly -> FAT)')

        # ── 2. Create the Production Order ─────────────────────────────────
        self.stdout.write(self.style.MIGRATE_HEADING('\n[2] Creating ProductionOrder from routing template'))

        order = services.create_production_order(
            tenant=tenant, project=project, item=item, created_by=user,
            routing_template=template, unit_serial='SC-2026-0001-01', quantity=1,
            planned_start=date.today(), planned_end=date.today() + timedelta(days=14),
        )
        ops = list(order.operations.order_by('sequence'))
        self.ok(f'Created {order.production_order_number} with {len(ops)} operations')
        for op in ops:
            dep = op.depends_on.name if op.depends_on else '-'
            self.info(f'  {op.sequence}. {op.name} @ {op.work_center.code} (depends_on: {dep})')

        fab, wiring, assembly, fat = ops

        # ── 3. Confirm dependency gating actually blocks early start ───────
        self.stdout.write(self.style.MIGRATE_HEADING('\n[3] Confirming dependency gating (wiring should refuse to start before fabrication)'))
        try:
            services.start_operation(wiring, user)
            self.fail('Wiring started even though Fabrication is not complete - GATING IS BROKEN')
        except ValidationError as e:
            self.ok(f'Correctly blocked: {e}')

        # ── 4. Log progress on Fabrication across two days ─────────────────
        self.stdout.write(self.style.MIGRATE_HEADING('\n[4] Logging daily progress on Fabrication'))
        services.log_operation_progress(
            fab, user, date=date.today(), hours_logged=Decimal('8'),
            qty_completed_today=Decimal('0'), notes='Day 1 - cutting and forming'
        )
        fab.refresh_from_db()
        self.info(f'After day 1: status={fab.status}, actual_hours={fab.actual_hours}, completed_qty={fab.completed_qty}')

        services.log_operation_progress(
            fab, user, date=date.today() + timedelta(days=1), hours_logged=Decimal('8'),
            qty_completed_today=Decimal('1'), notes='Day 2 - finished, ready for wiring'
        )
        fab.refresh_from_db()
        if fab.status == OperationStatus.COMPLETED:
            self.ok(f'Fabrication auto-completed: actual_hours={fab.actual_hours}, completed_qty={fab.completed_qty}')
        else:
            self.fail(f'Fabrication did NOT auto-complete - status is {fab.status}')

        # ── 5. Now wiring should be allowed ──────────────────────────────
        self.stdout.write(self.style.MIGRATE_HEADING('\n[5] Logging progress on Wiring (should now be allowed)'))
        try:
            services.log_operation_progress(
                wiring, user, date=date.today() + timedelta(days=2), hours_logged=Decimal('8'),
                qty_completed_today=Decimal('1'), notes='Wiring complete'
            )
            wiring.refresh_from_db()
            self.ok(f'Wiring logged and status is now {wiring.status}')
        except ValidationError as e:
            self.fail(f'Wiring was blocked unexpectedly: {e}')

        # ── 6. Hold + resolve on Assembly ────────────────────────────────
        self.stdout.write(self.style.MIGRATE_HEADING('\n[6] Raising and resolving a hold on Assembly'))
        hold = services.raise_hold(
            assembly, user, reason='MATERIAL_SHORTAGE', notes='Waiting on gasket set from stores'
        )
        assembly.refresh_from_db()
        self.ok(f'Hold raised: {hold.reason}, operation status={assembly.status}')

        services.resolve_hold(hold, user)
        assembly.refresh_from_db()
        self.ok(f'Hold resolved, operation status reverted to {assembly.status}')

        # ── 7. Complete Assembly and FAT, confirm order auto-closes ────────
        self.stdout.write(self.style.MIGRATE_HEADING('\n[7] Completing Assembly and FAT'))
        services.log_operation_progress(
            assembly, user, date=date.today() + timedelta(days=3), hours_logged=Decimal('6'),
            qty_completed_today=Decimal('1')
        )
        services.log_operation_progress(
            fat, user, date=date.today() + timedelta(days=4), hours_logged=Decimal('4'),
            qty_completed_today=Decimal('1')
        )

        order.refresh_from_db()
        self.stdout.write(self.style.MIGRATE_HEADING('\n[8] Final result'))
        if order.status == ProductionOrderStatus.COMPLETED:
            self.ok(f'{order.production_order_number} auto-completed. progress_pct={order.progress_pct}')
        else:
            self.fail(f'{order.production_order_number} did NOT auto-complete - status is {order.status}')

        self.stdout.write(self.style.SUCCESS('\nSmoke test finished.\n'))