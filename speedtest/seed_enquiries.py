"""
Load-test data: add realistic dummy enquiries to the DEMO company so list speed can be tested at scale.

  python speedtest/seed_enquiries.py            -> add 1000 enquiries (+ 40 dummy customers, follow-ups)
  python speedtest/seed_enquiries.py 5000       -> add 5000
  python speedtest/seed_enquiries.py --remove   -> delete everything this script created

Run from the backend folder with the venv python. Only touches the company with subdomain 'erpdemo'.
Everything is tagged so it can be removed: enquiries have source_of_enquiry = 'Load test',
customers have website = 'loadtest.invalid'.
"""
import os, sys, random
from datetime import timedelta
from decimal import Decimal

sys.path.insert(0, os.getcwd())
os.environ.setdefault('DJANGO_SETTINGS_MODULE', 'config.settings')
import django
django.setup()
from django.db import transaction
from django.utils import timezone
from django.contrib.auth.models import User
from apps.tenants.models import Tenant
from apps.accounts.models import TenantUser
from apps.customers.models import Customer, CustomerPOC, CustomerAddress
from apps.enquiries.models import Enquiry, EnquiryFollowUp

TENANT = 'erpdemo'
SOURCE_TAG = 'Load test'
CUSTOMER_TAG = 'loadtest.invalid'

tenant = Tenant.objects.get(subdomain=TENANT)


def remove():
    with transaction.atomic():
        n_enq, _ = Enquiry.objects.filter(tenant=tenant, source_of_enquiry=SOURCE_TAG).delete()
        n_cus, _ = Customer.objects.filter(tenant=tenant, website=CUSTOMER_TAG, enquiries__isnull=True).delete()
    print(f'Removed load-test data: {n_enq} rows of enquiries/follow-ups, {n_cus} rows of customers/contacts/addresses.')


CITIES = [  # (city, state, region)
    ('Mumbai', 'Maharashtra', 'WEST'), ('Pune', 'Maharashtra', 'WEST'), ('Nagpur', 'Maharashtra', 'CENTRAL'),
    ('Ahmedabad', 'Gujarat', 'WEST'), ('Vadodara', 'Gujarat', 'WEST'), ('Surat', 'Gujarat', 'WEST'),
    ('Delhi', 'Delhi', 'NORTH'), ('Gurugram', 'Haryana', 'NORTH'), ('Ludhiana', 'Punjab', 'NORTH'),
    ('Jaipur', 'Rajasthan', 'NORTH'), ('Lucknow', 'Uttar Pradesh', 'NORTH'), ('Kanpur', 'Uttar Pradesh', 'NORTH'),
    ('Kolkata', 'West Bengal', 'EAST'), ('Bhubaneswar', 'Odisha', 'EAST'), ('Jamshedpur', 'Jharkhand', 'EAST'),
    ('Chennai', 'Tamil Nadu', 'SOUTH'), ('Coimbatore', 'Tamil Nadu', 'SOUTH'), ('Bengaluru', 'Karnataka', 'SOUTH'),
    ('Hyderabad', 'Telangana', 'SOUTH'), ('Visakhapatnam', 'Andhra Pradesh', 'SOUTH'), ('Kochi', 'Kerala', 'SOUTH'),
    ('Bhopal', 'Madhya Pradesh', 'CENTRAL'), ('Indore', 'Madhya Pradesh', 'CENTRAL'), ('Raipur', 'Chhattisgarh', 'CENTRAL'),
]
PREFIX = ['Bharat', 'Shree', 'Apex', 'National', 'Western', 'Eastern', 'Southern', 'Sunrise', 'Vardhman', 'Om Sai',
          'Global', 'Reliable', 'Prime', 'Supreme', 'Kaveri', 'Narmada', 'Ganga', 'Himalaya', 'Sahyadri', 'Deccan']
INDUSTRY = ['Power Generation', 'Petrochem', 'Fertilisers', 'Sugar Mills', 'Steel Works', 'Cement', 'Refinery',
            'Pharma', 'Paper Mills', 'Chemicals', 'Textiles', 'Distillery', 'Thermal Power', 'Water Treatment']
SUFFIX = ['Pvt Ltd', 'Ltd', 'Industries', 'Corporation', 'Co']
PRODUCTS = ['SWAS panel', 'Steam sampling system', 'Online pH analyser', 'Conductivity analyser', 'Silica analyser',
            'Dissolved oxygen analyser', 'Sample cooler', 'CEMS system', 'Effluent analyser', 'Gas analyser',
            'Flow meter', 'Pressure transmitter', 'Control valve', 'Steam trap', 'Condensate recovery unit']
FIRST = ['Rajesh', 'Suresh', 'Anil', 'Priya', 'Neha', 'Vikram', 'Amit', 'Sunita', 'Kiran', 'Deepak', 'Meera', 'Arjun']
LAST = ['Sharma', 'Patel', 'Iyer', 'Reddy', 'Nair', 'Gupta', 'Singh', 'Joshi', 'Desai', 'Kulkarni', 'Mehta', 'Rao']
TYPES = [t for t, _ in Enquiry.ENQUIRY_TYPE_CHOICES]
ORDER_TYPES = [t for t, _ in Enquiry.ORDER_TYPE_CHOICES]
DIVISIONS = [d for d, _ in Enquiry.DIVISION_CHOICES]
REMARKS = ['Shared revised technical offer.', 'Customer asked for delivery schedule.', 'Discussed commercial terms.',
           'Awaiting budget approval from client.', 'Site visit planned next week.', 'Client comparing with competitor quote.',
           'Requested reference installations.', 'Negotiating payment terms.', 'Technical clarification call done.']


def seed(count):
    rnd = random.Random(44)  # same data every run
    users = {tu.user.username: tu.user for tu in TenantUser.objects.filter(tenant=tenant).select_related('user')}
    reps = [users[u] for u in ('rep.priya', 'rep.karan', 'rep.ahmed', 'sales.demo') if u in users]
    managers = [users[u] for u in ('demo', 'gm2.demo') if u in users]
    if not reps:
        raise SystemExit('No employee users found in the demo company.')

    with transaction.atomic():
        # 40 extra customers so search / location filters have something to chew on
        customers = list(Customer.objects.filter(tenant=tenant, website=CUSTOMER_TAG))
        while len(customers) < 40:
            city, state, region = rnd.choice(CITIES)
            name = f'{rnd.choice(PREFIX)} {rnd.choice(INDUSTRY)} {rnd.choice(SUFFIX)}'
            c = Customer.objects.create(
                tenant=tenant, company_name=name, tier=rnd.choice('ABC'), region=region, country='India',
                state=state, city=city, default_currency='INR', website=CUSTOMER_TAG,
                telephone_primary=f'9{rnd.randint(100000000, 999999999)}',
                email=f'purchase{len(customers) + 1}@example.com', credit_period_days=rnd.choice([30, 45, 60, 90]),
                account_manager=rnd.choice(reps))
            first, last = rnd.choice(FIRST), rnd.choice(LAST)
            CustomerPOC.objects.create(customer=c, name=f'{first} {last}', email=f'{first.lower()}.{last.lower()}@example.com',
                                       phone=f'9{rnd.randint(100000000, 999999999)}', designation='Purchase Manager', is_primary=True)
            CustomerAddress.objects.create(customer=c, address_type='BILLING', entity_name=name, country='India',
                                           state=state, city=city, address_line=f'Plot {rnd.randint(1, 300)}, MIDC Area')
            customers.append(c)
        customers += list(Customer.objects.filter(tenant=tenant).exclude(website=CUSTOMER_TAG))

        now = timezone.now()
        created, followups = [], []
        for i in range(count):
            cust = rnd.choice(customers)
            age_days = int(rnd.triangular(0, 540, 60))           # more recent enquiries than old ones
            created_at = now - timedelta(days=age_days, hours=rnd.randint(0, 23), minutes=rnd.randint(0, 59))
            d = created_at.date()
            # older enquiries are more likely to be closed
            if age_days > 120:
                status = rnd.choices(['PO_RECEIVED', 'LOST', 'REGRET', 'NEGOTIATION', 'NEW'], [35, 30, 10, 15, 10])[0]
            else:
                status = rnd.choices(['NEW', 'NEGOTIATION', 'PO_RECEIVED', 'LOST', 'REGRET'], [45, 30, 12, 9, 4])[0]
            etype = rnd.choice(TYPES)
            currency = rnd.choices(['INR', 'USD', 'EUR'], [88, 9, 3])[0]
            value = Decimal(rnd.randrange(150_000, 25_000_000, 5_000)) if currency == 'INR' else Decimal(rnd.randrange(5_000, 400_000, 500))
            rep = rnd.choice(reps)
            poc = cust.pocs.first() if hasattr(cust, 'pocs') else None
            e = Enquiry(
                tenant=tenant, customer=cust, poc=poc,
                poc_name=poc.name if poc else '', poc_email=poc.email if poc else '', poc_phone=poc.phone if poc else '',
                enquiry_date=d, subject=f'{rnd.choice(PRODUCTS)} — {rnd.randint(1, 12)} nos',
                product_name=rnd.choice(PRODUCTS), assigned_to=rep, created_by=rnd.choice([rep, rep, rnd.choice(managers or reps)]),
                sales_rep=rnd.choice([rep, None]), regional_manager=rnd.choice(managers + [None]) if managers else None,
                priority=rnd.choices(['LOW', 'MEDIUM', 'HIGH'], [25, 50, 25])[0], enquiry_type=etype,
                source_of_enquiry=SOURCE_TAG, due_date=d + timedelta(days=rnd.randint(7, 45)),
                target_submission_date=d + timedelta(days=rnd.randint(5, 30)), prospective_value=value, currency=currency,
                region=cust.region if cust.region in dict(Enquiry.REGION_CHOICES) else rnd.choice([r for r, _ in Enquiry.REGION_CHOICES]),
                order_type=rnd.choice(ORDER_TYPES), division=rnd.choice(DIVISIONS), status=status,
                rejection_reason='Price too high compared to competitor.' if status in ('LOST', 'REGRET') else '',
                last_activity_at=created_at + timedelta(days=rnd.randint(0, min(age_days, 60))),
            )
            if etype == 'TENDER':
                e.emd_amount = Decimal(rnd.randrange(10_000, 500_000, 1_000))
                e.dd_pbg = rnd.choice(['DD', 'PBG'])
                e.emd_due_date = d + timedelta(days=rnd.randint(5, 20))
                e.tender_number = f'TND/{d.year}/{rnd.randint(1000, 9999)}'
            e.save()                                                   # save() assigns the next ENQ number
            created.append((e.id, created_at))
            for _ in range(rnd.choices([0, 1, 2, 3], [35, 35, 20, 10])[0]):
                followups.append(EnquiryFollowUp(
                    enquiry=e, follow_up_by=rep, follow_up_date=d + timedelta(days=rnd.randint(1, 40)),
                    contact_person=e.poc_name, contact_phone=e.poc_phone, contact_email=e.poc_email,
                    remarks=rnd.choice(REMARKS)))
            if (i + 1) % 250 == 0:
                print(f'  {i + 1} enquiries...')
        EnquiryFollowUp.objects.bulk_create(followups, batch_size=500)
        # created_at is auto_now_add: back-date it so lists sort and filter like real history
        for eid, ts in created:
            Enquiry.objects.filter(id=eid).update(created_at=ts)

    total = Enquiry.objects.filter(tenant=tenant, is_latest_revision=True).count()
    print(f'Added {count} enquiries, {len(followups)} follow-ups, {Customer.objects.filter(tenant=tenant, website=CUSTOMER_TAG).count()} load-test customers.')
    print(f'Demo company now has {total} enquiries.')


if __name__ == '__main__':
    if '--remove' in sys.argv:
        remove()
    else:
        nums = [a for a in sys.argv[1:] if a.isdigit()]
        seed(int(nums[0]) if nums else 1000)
