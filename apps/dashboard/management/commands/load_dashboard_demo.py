"""
Demo history for the dashboards (demo company `erpdemo` only — run load_erp_link_demo first).

  python manage.py load_dashboard_demo

Adds a year of activity so every dashboard chart has something to show: three sales reps with enquiries,
quotations, orders, dispatches and invoices; vendors, warehouses and stock; purchase orders, goods received and
vendor bills; engineering items, BOMs, packages and change notices; projects with costs and milestones; MRP runs.
Safe to re-run: each part stops if it was loaded before. Never touches any other company.
"""
import random
from datetime import timedelta
from decimal import Decimal

from django.contrib.auth.models import Permission, User
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.utils import timezone

from apps.accounts.models import TenantUser
from apps.tenants.models import Tenant

REPS = [('rep.ahmed', 'Ahmed', 'Memon'), ('rep.priya', 'Priya', 'Nair'), ('rep.karan', 'Karan', 'Shah')]
PRODUCTS = [  # (name, hsn, unit price ₹)
    ('SWAS Analyser', '90271000', 1850000), ('Marine Analyser', '90278090', 1250000), ('Gas Analyser', '90271000', 640000),
    ('Steam Trap', '84818090', 42000), ('Gate Valve 4"', '84818030', 35000), ('Pressure Gauge', '90262000', 4000),
]
CUSTOMERS = [('Deccan Petrochem Pvt Ltd', 'Maharashtra'), ('Karnataka Steels Ltd', 'Karnataka'), ('Gujarat Fertilisers Co', 'Gujarat'),
             ('Tamil Power Gen', 'Tamil Nadu'), ('Pune Sugar Mills', 'Maharashtra'), ('Coastal Marine Services', 'Kerala')]


class Command(BaseCommand):
    help = 'Load a year of demo sales activity into the erpdemo company for the dashboards'

    def handle(self, *args, **opts):
        tenant = Tenant.objects.filter(subdomain='erpdemo').first()
        if not tenant:
            raise CommandError('Demo company "erpdemo" not found — run: python manage.py load_erp_link_demo')
        random.seed(44)
        if User.objects.filter(username=REPS[0][0]).exists():
            self.stdout.write('Sales demo already loaded.')
        else:
            with transaction.atomic():
                n = self._sales(tenant)
            self.stdout.write(self.style.SUCCESS(f'Loaded {n} orders across 12 months for erpdemo. '
                                                 'Reps log in as rep.ahmed / rep.priya / rep.karan with Demo@12345.'))
        from apps.inventory.models import Warehouse
        if Warehouse.objects.filter(tenant=tenant, code='DEMO-MS').exists():
            self.stdout.write('Operations demo already loaded.')
        else:
            with transaction.atomic():
                self._operations(tenant)
            self.stdout.write(self.style.SUCCESS('Loaded purchase, inventory, vendor, engineering, project and MRP demo data for erpdemo.'))

    def _sales(self, tenant):
        from apps.customers.models import Customer, CustomerAddress
        from apps.enquiries.models import Enquiry
        from apps.logistics.models import BackOrder, SalesInvoice, SalesInvoiceLineItem
        from apps.orders.models import OALineItem, Order, OrderAcknowledgement
        from apps.quotations.models import Quotation, QuotationLineItem

        perms = list(Permission.objects.all())
        reps = []
        for username, first, last in REPS:
            u = User.objects.create_user(username=username, password='Demo@12345', first_name=first, last_name=last)
            u.user_permissions.set(perms)
            TenantUser.objects.create(user=u, tenant=tenant, role='employee')
            reps.append(u)

        customers = []
        for name, state in CUSTOMERS:
            c = Customer.objects.filter(tenant=tenant, company_name__startswith=name.split()[0]).first()
            if not c:
                c = Customer.objects.create(tenant=tenant, company_name=name, state=state, country='India', city='—', credit_period_days=30)
                CustomerAddress.objects.create(customer=c, address_type='BILLING', entity_name=name, country='India', state=state,
                                               city='—', address_line='Industrial Area', is_default=True)
            customers.append(c)

        today = timezone.localdate()
        weight = {0: 1.0, 1: 0.8, 2: 0.55}           # Ahmed sells most, Karan least
        made = 0
        seq = 0
        for months_back in range(11, -1, -1):
            month_start = (today.replace(day=1) - timedelta(days=months_back * 30)).replace(day=1)
            for r_i, rep in enumerate(reps):
                for _ in range(random.randint(2, 4)):
                    seq += 1
                    day = month_start + timedelta(days=random.randint(0, 25))
                    if day > today:
                        day = today
                    when = timezone.make_aware(timezone.datetime(day.year, day.month, day.day, 11, 0))
                    cust = random.choice(customers)
                    lines = random.sample(PRODUCTS, random.randint(1, 3))
                    qty = {p[0]: random.randint(1, 4) * (10 if p[2] < 50000 else 1) for p in lines}
                    value = sum(Decimal(p[2]) * qty[p[0]] for p in lines)
                    enq = Enquiry.objects.create(tenant=tenant, customer=cust, subject=f'{lines[0][0]} requirement', assigned_to=rep,
                                                 prospective_value=value * Decimal('1.1'), enquiry_date=day, status='NEW')
                    Enquiry.objects.filter(pk=enq.pk).update(created_at=when)
                    if random.random() > 0.78:
                        continue                                    # no quotation (still open / lost)
                    q = Quotation.objects.create(tenant=tenant, enquiry=enq, quotation_number=f'QT-DD-{seq:04d}', currency='INR',
                                                 total_amount=value, tax_amount=value * Decimal('0.18'), grand_total=value * Decimal('1.18'))
                    Quotation.objects.filter(pk=q.pk).update(created_at=when + timedelta(days=2))
                    for p in lines:
                        lt = Decimal(p[2]) * qty[p[0]]
                        QuotationLineItem.objects.create(quotation=q, product_name_snapshot=p[0], hsn_snapshot=p[1], unit_snapshot='NOS',
                                                         quantity=qty[p[0]], unit_price=p[2], tax_percent=18, tax_amount=lt * Decimal('0.18'),
                                                         line_total=lt)
                    if random.random() > 0.62 * weight[r_i] + 0.2:
                        Enquiry.objects.filter(pk=enq.pk).update(status='NEGOTIATION')
                        continue                                    # quoted, not won (yet)
                    Enquiry.objects.filter(pk=enq.pk).update(status='PO_RECEIVED')
                    oa = OrderAcknowledgement.objects.create(tenant=tenant, quotation=q, oa_number=f'OA-DD-{seq:04d}', status='CONVERTED',
                                                             total_value=value * Decimal('1.18'), billing_snapshot={'state': cust.state})
                    for p in lines:
                        lt = Decimal(p[2]) * qty[p[0]]
                        OALineItem.objects.create(oa=oa, description=p[0], hsn_code=p[1], quantity=qty[p[0]], unit='NOS', unit_price=p[2],
                                                  tax_percent=18, tax_amount=lt * Decimal('0.18'), total=lt * Decimal('1.18'))
                    order_day = day + timedelta(days=6)
                    o = Order.objects.create(tenant=tenant, oa=oa, order_number=f'ORD-DD-{seq:04d}', total_value=value * Decimal('1.18'),
                                             stage='DISPATCH' if months_back else random.choice(['PRODUCTION', 'DISPATCH']),
                                             order_category='INTERNATIONAL' if cust.state == 'Kerala' and random.random() > 0.4 else 'DOMESTIC')
                    Order.objects.filter(pk=o.pk).update(created_at=timezone.make_aware(timezone.datetime(order_day.year, order_day.month, min(order_day.day, 28), 12, 0)) if order_day <= today else when)
                    made += 1
                    if months_back >= 1 or random.random() > 0.5:
                        bo = BackOrder.objects.create(tenant=tenant, order=o, status='DELIVERED' if months_back > 1 else 'IN_TRANSIT',
                                                      expected_dispatch_date=order_day + timedelta(days=20))
                        if months_back >= 1 and random.random() > 0.25:
                            inv = SalesInvoice.objects.create(tenant=tenant, order=o, back_order=bo, invoice_date=min(order_day + timedelta(days=22), today),
                                                              bill_to={'state': cust.state}, status='CONFIRMED',
                                                              net_amount=value, tax_amount=value * Decimal('0.18'), grand_total=value * Decimal('1.18'))
                            for p in lines:
                                lt = Decimal(p[2]) * qty[p[0]]
                                SalesInvoiceLineItem.objects.create(invoice=inv, description=p[0], hsn_code=p[1], quantity=qty[p[0]], unit='NOS',
                                                                    unit_price=p[2], tax_percent=18, tax_amount=lt * Decimal('0.18'), total=lt * Decimal('1.18'))
        return made

    # ─────────────────────────────────────────────────────────────────────
    # Operations: vendors, stock, purchase, engineering, projects, MRP
    # ─────────────────────────────────────────────────────────────────────

    def _operations(self, tenant):
        from apps.customers.models import Customer
        from apps.engineering.models import EngineeringBOM, EngineeringItemMaster, EngineeringPackage, EngineeringPackageChangeNotice
        from apps.inventory.models import ItemMaster, StockBatch, StockLedger, Warehouse
        from apps.mrp.models import MRPLine, MRPRun
        from apps.projects.models import Project, ProjectCostEntry, ProjectMaterialRequirement, ProjectMilestone
        from apps.purchase.models import GRN, GRNItem, PurchaseIndent, PurchaseOrder, RFQ, VendorInvoice
        from apps.vendors.models import ApprovedVendorList, Vendor, VendorAddress

        today = timezone.localdate()
        gm = User.objects.filter(username='demo').first()

        # Dates are back-filled at the very end: the models number new records from the newest
        # created_at, so back-dating each record straight away would make them reuse numbers.
        pending = []

        def backdate(model, pk, **fields):
            pending.append((model, pk, fields))

        def when(days_ago, hour=11):
            d = today - timedelta(days=days_ago)
            return timezone.make_aware(timezone.datetime(d.year, d.month, d.day, hour, 0))

        # Vendors (categories, ratings, MSME, one inactive, one blacklisted)
        specs = [('Bharat Forge Castings', 'MECHANICAL', 'Maharashtra', 4.6, True), ('Volt Electricals', 'ELECTRICAL', 'Gujarat', 4.2, True),
                 ('Steel Mart India', 'RAW_MATERIAL', 'Maharashtra', 3.9, False), ('Precision Seals Co', 'CONSUMABLE', 'Tamil Nadu', 4.4, True),
                 ('SwiftMove Logistics', 'LOGISTICS', 'Karnataka', 3.6, False), ('Apex IT Services', 'IT', 'Maharashtra', 4.0, False),
                 ('Old Line Traders', 'OTHER', 'Gujarat', 2.1, False), ('Shoddy Supplies', 'RAW_MATERIAL', 'Delhi', 1.4, False)]
        vendors = list(Vendor.objects.filter(tenant=tenant))
        for i, (name, cat, state, rating, msme) in enumerate(specs):
            v = Vendor.objects.create(tenant=tenant, name=name, category=cat, rating=Decimal(str(rating)), msme_registered=msme,
                                      credit_days=random.choice([30, 45, 60]), is_approved=rating >= 3.5, created_by=gm,
                                      status='BLACKLISTED' if rating < 2 else 'INACTIVE' if rating < 2.5 else 'ACTIVE')
            VendorAddress.objects.create(vendor=v, address_type='BILLING', line1='Industrial Estate', city='—', state=state, pincode='400001')
            backdate(Vendor, v.pk, created_at=when(random.randint(5, 360)))
            vendors.append(v)
        active_vendors = [v for v in vendors if v.status == 'ACTIVE']
        for v in active_vendors[:5]:
            ApprovedVendorList.objects.create(tenant=tenant, vendor=v, item_category=v.category, approved_by=gm, approved_at=timezone.now())

        # Inventory: warehouses, items, batches, a year of movements
        wh_main = Warehouse.objects.create(tenant=tenant, code='DEMO-MS', name='Main Store, Pune')
        wh_blr = Warehouse.objects.create(tenant=tenant, code='DEMO-BLR', name='Bengaluru Warehouse')
        item_specs = [('SS Pipe 2" Sch 40', 'RAW_MATERIAL', 'MTR', 1450, 120), ('MS Plate 10mm', 'RAW_MATERIAL', 'KG', 92, 800),
                      ('Gate Valve Body', 'SEMI_FINISHED', 'NOS', 6800, 15), ('Pressure Gauge 0-40 bar', 'FINISHED', 'NOS', 3900, 20),
                      ('SWAS Panel Assembly', 'ASSEMBLY', 'NOS', 420000, 2), ('Gasket Set', 'CONSUMABLE', 'SET', 650, 60),
                      ('O-Ring Kit', 'SPARE', 'SET', 380, 80), ('Steam Trap Body', 'SEMI_FINISHED', 'NOS', 9200, 10),
                      ('Analyser Sensor', 'SPARE', 'NOS', 58000, 4), ('Welding Rods', 'CONSUMABLE', 'KG', 310, 50)]
        items = []
        for name, typ, uom, cost, reorder in item_specs:
            it = ItemMaster.objects.create(tenant=tenant, name=name, item_type=typ, uom=uom, standard_cost=cost, reorder_level=reorder,
                                           reorder_qty=reorder * 2, is_batch_tracked=False, created_by=gm)
            items.append(it)
            on_hand = Decimal(reorder) * Decimal(str(random.choice([0.4, 0.8, 1.6, 2.5, 3.2])))
            StockBatch.objects.create(tenant=tenant, item=it, batch_number=f'B-{it.pk.hex[:6].upper()}', warehouse=random.choice([wh_main, wh_main, wh_blr]),
                                      quantity_on_hand=on_hand, unit_cost=cost, received_date=today - timedelta(days=30),
                                      qc_status='PENDING' if typ == 'ASSEMBLY' else 'PASSED')
            for _ in range(random.randint(5, 9)):
                qty = Decimal(reorder) * Decimal(str(random.choice([0.3, 0.5, 0.8, 1.0])))
                incoming = random.random() > 0.45
                led = StockLedger.objects.create(item=it, warehouse=wh_main, transaction_type='GRN_RECEIPT' if incoming else 'ISSUE_TO_PRODUCTION',
                                                 qty_in=qty if incoming else None, qty_out=None if incoming else qty, balance_after=on_hand, unit_cost=cost,
                                                 remarks='Demo movement', created_by=gm)
                backdate(StockLedger, led.pk, created_at=when(random.randint(0, 350)))

        # Purchase: indents, RFQs, POs, GRNs and vendor bills over 12 months
        for k in range(14):
            ind = PurchaseIndent.objects.create(tenant=tenant, raised_by=gm, department='Production',
                                                status=random.choice(['SUBMITTED', 'APPROVED', 'FULFILLED', 'FULFILLED', 'DRAFT']))
            backdate(PurchaseIndent, ind.pk, created_at=when(random.randint(0, 350)))
        for k in range(9):
            rfq = RFQ.objects.create(tenant=tenant, created_by=gm, status=random.choice(['SENT', 'QUOTED', 'CLOSED', 'CLOSED']))
            backdate(RFQ, rfq.pk, created_at=when(random.randint(0, 340)))
        weights = {v.pk: w for v, w in zip(active_vendors, [5, 4, 3, 2, 2, 1, 1, 1])}
        for k in range(26):
            v = random.choices(active_vendors, weights=[weights.get(x.pk, 1) for x in active_vendors])[0]
            days = random.randint(0, 355)
            sub = Decimal(random.choice([45000, 120000, 260000, 480000, 750000, 1200000]))
            status = 'RECEIVED' if days > 60 else random.choice(['APPROVED', 'SENT', 'PARTIALLY_RECEIVED', 'PENDING_APPROVAL'])
            po = PurchaseOrder.objects.create(tenant=tenant, vendor=v, status=status, sub_total=sub, tax_amount=sub * Decimal('0.18'),
                                              total_value=sub * Decimal('1.18'), created_by=gm)
            backdate(PurchaseOrder, po.pk, created_at=when(days), po_date=today - timedelta(days=days))
            if status in ('RECEIVED', 'PARTIALLY_RECEIVED'):
                grn = GRN.objects.create(tenant=tenant, po=po, vendor=v, received_by=gm, received_date=today - timedelta(days=max(days - 12, 0)),
                                         warehouse=wh_main, status='STOCK_UPDATED')
                it = random.choice(items)
                GRNItem.objects.create(grn=grn, item=it, received_qty=10, accepted_qty=10, uom=it.uom, unit_cost=sub / 10)
                inv_day = today - timedelta(days=max(days - 15, 0))
                paid = days > 120
                VendorInvoice.objects.create(tenant=tenant, vendor=v, po=po, grn=grn, invoice_number=f'{v.name[:3].upper()}/{k + 1:03d}', invoice_date=inv_day,
                                             amount=sub, tax_amount=sub * Decimal('0.18'), total_amount=sub * Decimal('1.18'),
                                             match_status='APPROVED' if days > 30 else random.choice(['PENDING', 'MATCHED', 'MISMATCH']),
                                             due_date=inv_day + timedelta(days=v.credit_days or 30),
                                             payment_status='PAID' if paid else random.choice(['UNPAID', 'PARTIAL']), approved_by=gm if days > 30 else None)

        # Engineering: items, BOMs, packages, change notices
        eng_items = []
        for i, (name, cls) in enumerate([('SWAS Panel', 'A'), ('Sample Cooler', 'A'), ('Analyser Rack', 'A'), ('Flow Meter', 'B'), ('Needle Valve', 'B'),
                                         ('Tube Fitting 1/4"', 'C'), ('SS Tubing 6mm', 'C'), ('Cable Gland', 'C'), ('Junction Box', 'B'), ('Pressure Regulator', 'B'),
                                         ('Mounting Bracket', 'C'), ('Enclosure', 'B')]):
            eng = EngineeringItemMaster.objects.create(tenant=tenant, name=name, item_class=cls, uom='NOS', created_by=gm)
            backdate(EngineeringItemMaster, eng.pk, created_at=when(random.randint(30, 360)))
            eng_items.append(eng)
        boms = []
        for i, parent in enumerate(eng_items[:7]):
            b = EngineeringBOM.objects.create(tenant=tenant, name=f'{parent.name} BOM', parent_item=parent, version='1.0',
                                              effective_date=today - timedelta(days=200), created_by=gm)
            backdate(EngineeringBOM, b.pk, status=['APPROVED', 'APPROVED', 'APPROVED', 'PENDING_APPROVAL', 'DRAFT', 'APPROVED', 'OBSOLETE'][i],
                                                          created_at=when(random.randint(10, 340)))
            boms.append(b)

        # Projects (customers from the sales demo)
        customers = list(Customer.objects.filter(tenant=tenant)[:5])
        projects = []
        for i, (name, value, status, start_ago, end_in) in enumerate([
                ('Deccan Refinery SWAS', 18500000, 'ACTIVE', 210, 60), ('Karnataka Steel Analysers', 9200000, 'ACTIVE', 150, -10),
                ('Gujarat Fertiliser Upgrade', 6400000, 'ON_HOLD', 300, 20), ('Tamil Power Boiler Panels', 12800000, 'PLANNING', 30, 240),
                ('Coastal Marine Retrofit', 4100000, 'COMPLETED', 360, -90)]):
            pr = Project.objects.create(tenant=tenant, name=name, customer=customers[i % len(customers)], contract_value=value, status=status,
                                        start_date=today - timedelta(days=start_ago), end_date=today + timedelta(days=end_in), project_manager=gm)
            spent = Decimal(value) * Decimal(str([0.62, 1.07, 0.35, 0.05, 0.84][i]))
            split = [Decimal('0.45'), Decimal('0.2'), Decimal('0.15'), Decimal('0.15'), Decimal('0.05')]
            backdate(Project, pr.pk, procurement_cost=spent * split[0], inventory_cost=spent * split[1], labour_cost=spent * split[2],
                                                    vendor_cost=spent * split[3], other_cost=spent * split[4])
            for ctype, part in zip(('PROCUREMENT', 'INVENTORY', 'LABOUR', 'VENDOR', 'OTHER'), split):
                for _ in range(3):
                    ce = ProjectCostEntry.objects.create(project=pr, cost_type=ctype, amount=(spent * part / 3).quantize(Decimal('0.01')), recorded_by=gm)
                    backdate(ProjectCostEntry, ce.pk, recorded_at=when(random.randint(0, min(start_ago, 340))))
            for m in range(4):
                due = today - timedelta(days=start_ago) + timedelta(days=(start_ago + end_in) * (m + 1) // 4)
                done = due < today and random.random() > 0.3
                ProjectMilestone.objects.create(project=pr, title=['Design freeze', 'Procurement', 'Assembly & FAT', 'Dispatch & commissioning'][m],
                                                due_date=due, is_completed=done, completed_date=due if done else None)
            for eng in random.sample(eng_items, 3):
                ProjectMaterialRequirement.objects.create(project=pr, item=eng, required_qty=random.randint(2, 20),
                                                          status=random.choice(['REQUIRED', 'RESERVED', 'PURCHASED', 'RECEIVED', 'ISSUED']), created_by=gm)
            projects.append(pr)

        for i, pr in enumerate(projects[:4]):
            pkg = EngineeringPackage.objects.create(tenant=tenant, name=f'{pr.name} package', project=pr, version='1', created_by=gm)
            backdate(EngineeringPackage, pkg.pk, status=['ACCEPTED', 'RELEASED', 'UNDER_REVIEW', 'DRAFT'][i],
                                                                released_at=when(random.randint(20, 300)) if i < 2 else None,
                                                                created_at=when(random.randint(30, 320)))
            if i < 3:
                ecn = EngineeringPackageChangeNotice.objects.create(package=pkg, title=f'Change to {pr.name}', requested_by=gm,
                                                                    priority=random.choice(['LOW', 'MEDIUM', 'HIGH']),
                                                                    status=random.choice(['PENDING', 'UNDER_REVIEW', 'APPROVED']))
                backdate(EngineeringPackageChangeNotice, ecn.pk, created_at=when(random.randint(5, 250)))

        # MRP runs with shortages
        for k in range(10):
            pr = projects[k % 4]
            b = boms[k % 3]
            days = random.randint(0, 340)
            failed = k == 4
            run = MRPRun.objects.create(tenant=tenant, project=pr, bom=b, run_by=gm, status='FAILED' if failed else 'COMPLETED',
                                        total_items=6, items_with_shortage=0 if failed else random.randint(1, 4),
                                        total_shortage_value=Decimal('0') if failed else Decimal(random.choice([85000, 140000, 320000, 510000])))
            backdate(MRPRun, run.pk, created_at=when(days), run_at=when(days), completed_at=None if failed else when(days, 12))
            if not failed:
                for eng in random.sample(eng_items, 4):
                    req = Decimal(random.randint(4, 40))
                    avail = (req * Decimal(str(random.choice([0, 0.25, 0.5, 1.2])))).quantize(Decimal('1'))
                    short = max(req - avail, Decimal('0'))
                    MRPLine.objects.create(mrp_run=run, engineering_item=eng, item_class=eng.item_class, required_qty=req, uom='NOS',
                                           available_qty=avail, shortage_qty=short, has_shortage=short > 0,
                                           status='CONVERTED' if days > 120 and short else 'PENDING', indent_raised=days > 120 and short > 0)

        for model, pk, fields in pending:
            model.objects.filter(pk=pk).update(**fields)
