"""
Demo field team (company `hrdemo` only). Each demo person follows a timetable on a fixed route around Pune / Mumbai /
Bengaluru: drive (≈25 km/h) → stop at a client (checked in / out automatically) → drive on → … → wait at the end.
ensure_today() starts today's day and fills the GPS trail up to now (so the demo works on any date and time);
advance() adds the next position for everyone — the live map calls it while the demo company is open.
Scenarios: two people sit at a client (sales visit, commissioning), others drive between clients, one went quiet
(GPS off for 40 min), one has not started the day.
"""
import math
import random
from datetime import datetime, time, timedelta
from decimal import Decimal

from django.db import transaction
from django.utils import timezone

from .attendance import haversine_m
from .common import today

# employee_code → route (waypoints), stops (site, purpose, waypoint index, minutes on site), mode, vehicle
ROUTES = {
    'DEMO0006': {'name': 'Ahmed', 'mode': 'MOVING', 'vehicle': 'TWO_WHEELER', 'route': [
        (18.5913, 73.7389), (18.5983, 73.7639), (18.6150, 73.7800), (18.6298, 73.7997), (18.6400, 73.8200), (18.6450, 73.8470),
        (18.6900, 73.8500), (18.7280, 73.8550), (18.7600, 73.8600), (18.7450, 73.8150), (18.7000, 73.7900), (18.6500, 73.7700)],
        'stops': [('Pimpri Auto Components', 'SALES_VISIT', 3, 40), ('Bhosari Engineering Works', 'DEMO', 5, 55),
                  ('Deccan Pharma — Chakan plant', 'SALES_VISIT', 8, 60)]},
    'DEMO0007': {'name': 'Priya', 'mode': 'AT_SITE', 'vehicle': 'FOUR_WHEELER', 'route': [
        (18.5913, 73.7389), (18.5750, 73.7650), (18.5590, 73.7868), (18.5450, 73.8200), (18.5310, 73.8470), (18.5200, 73.8800),
        (18.5089, 73.9260)],
        'stops': [('Baner Tech Park', 'DEMO', 2, 35), ('Indus Water Works — Hadapsar', 'SALES_VISIT', 6, 600)]},
    'DEMO0008': {'name': 'Karan', 'mode': 'MOVING', 'vehicle': 'FOUR_WHEELER', 'route': [
        (19.1136, 72.8697), (19.1150, 72.8900), (19.1176, 72.9060), (19.1500, 72.9350), (19.1900, 72.9600), (19.2183, 72.9781),
        (19.2500, 73.0100), (19.2813, 73.0483)],
        'stops': [('Powai Research Centre', 'SALES_VISIT', 2, 45), ('Konkan Steel — Thane works', 'COLLECTION', 5, 50),
                  ('Bhiwandi Textiles', 'SALES_VISIT', 7, 60)]},
    'DEMO0010': {'name': 'Ravi', 'mode': 'AT_SITE', 'vehicle': 'COMPANY', 'route': [
        (18.5913, 73.7389), (18.6200, 73.7100), (18.6600, 73.6900), (18.7000, 73.6800), (18.7350, 73.6750)],
        'stops': [('Sahyadri Chemicals — Talegaon plant', 'COMMISSIONING', 4, 600)]},
    'DEMO0011': {'name': 'Arjun', 'mode': 'MOVING', 'vehicle': 'TWO_WHEELER', 'route': [
        (12.9698, 77.7500), (12.9500, 77.7000), (12.9200, 77.6700), (12.8900, 77.6650), (12.8452, 77.6602), (12.8800, 77.6200),
        (12.9300, 77.5800), (12.9800, 77.5500), (13.0285, 77.5197)],
        'stops': [('Hosur Road Breweries', 'AMC', 3, 50), ('Silicon Valves — Electronic City', 'SERVICE', 4, 90),
                  ('Peenya Pumps', 'SERVICE', 8, 75)]},
    'DEMO0012': {'name': 'Imran', 'mode': 'OFFLINE', 'vehicle': 'TWO_WHEELER', 'route': [
        (18.5913, 73.7389), (18.5700, 73.8000), (18.5400, 73.8500), (18.5018, 73.8636)],
        'stops': [('Swargate Bottling Plant', 'SERVICE', 3, 80)]},
    'DEMO0009': {'name': 'Sneha', 'mode': 'MOVING', 'vehicle': 'PUBLIC', 'route': [
        (19.1136, 72.8697), (19.0900, 72.8680), (19.0660, 72.8656), (19.0300, 72.8450), (18.9980, 72.8300), (19.0300, 72.9000),
        (19.0771, 72.9986)],
        'stops': [('Harbour Logistics — BKC office', 'MEETING', 2, 45), ('Unity Foods — Lower Parel HQ', 'SALES_VISIT', 4, 50),
                  ('Vashi Chemicals', 'COLLECTION', 6, 40)]},
}
SPEED_MPS = 7.0          # ≈25 km/h in city traffic
OUTCOMES = {'SALES_VISIT': ('QUOTE_REQUESTED', 'Wants a revised quotation with 2 years AMC.'),
            'DEMO': ('INTERESTED', 'Plant head liked the demo — trial unit requested.'),
            'COLLECTION': ('PAYMENT_COLLECTED', 'Cheque collected against the August invoice.'),
            'MEETING': ('INTERESTED', 'Quarterly review done; two new enquiries.'),
            'SERVICE': ('WORK_DONE', 'Transmitter replaced and loop tested.'), 'AMC': ('WORK_DONE', 'Quarterly calibration done.'),
            'COMMISSIONING': ('WORK_DONE', 'Analyser panel commissioned.')}


def timetable(plan, start):
    """[(from_dt, to_dt, kind, a, b, stop_no)] — kind DRIVE (a → b) or STOP (at a)."""
    segs = []
    at = start
    stops = {idx: (k, mins) for k, (_, _, idx, mins) in enumerate(plan['stops'])}
    route = plan['route']
    for i in range(len(route)):
        if i in stops:
            k, mins = stops[i]
            segs.append((at, at + timedelta(minutes=mins), 'STOP', route[i], route[i], k))
            at += timedelta(minutes=mins)
        if i + 1 < len(route):
            secs = haversine_m(route[i][0], route[i][1], route[i + 1][0], route[i + 1][1]) / SPEED_MPS
            segs.append((at, at + timedelta(seconds=secs), 'DRIVE', route[i], route[i + 1], None))
            at += timedelta(seconds=secs)
    segs.append((at, at + timedelta(days=1), 'WAIT', route[-1], route[-1], None))
    return segs


def _jitter(lat, lng, metres=12):
    dlat = (random.random() - 0.5) * 2 * metres / 111000
    dlng = (random.random() - 0.5) * 2 * metres / (111000 * math.cos(math.radians(lat)))
    return lat + dlat, lng + dlng


def where(plan, start, at):
    """(lat, lng, speed m/s, kind, stop_no) at time `at`."""
    for f, t, kind, a, b, stop in timetable(plan, start):
        if f <= at < t:
            if kind == 'DRIVE':
                frac = (at - f).total_seconds() / max((t - f).total_seconds(), 1)
                lat, lng = a[0] + (b[0] - a[0]) * frac, a[1] + (b[1] - a[1]) * frac
                lat, lng = _jitter(lat, lng, 8)
                return lat, lng, SPEED_MPS, kind, None
            lat, lng = _jitter(a[0], a[1], 15)
            return lat, lng, 0.0, kind, stop
    a = plan['route'][0]
    return a[0], a[1], 0.0, 'WAIT', None


def _d(x):
    return Decimal(str(round(x, 6)))


def _sync_visits(emp, day, plan, start, now):
    """Visits follow the timetable: checked in while at the stop, checked out (with an outcome) after it."""
    from .models import FieldVisit
    stops = {k: (f, t) for f, t, kind, a, b, k in timetable(plan, start) if kind == 'STOP'}
    for k, (site_name, purpose, idx, mins) in enumerate(plan['stops']):
        v = FieldVisit.objects.filter(employee=emp, planned_date=day.date, site__name=site_name).select_related('site').first()
        if not v or k not in stops:
            continue
        f, t = stops[k]
        lat, lng = float(v.site.latitude), float(v.site.longitude)
        if f <= now and v.status == 'PLANNED':
            v.status, v.day, v.check_in_at = 'IN_PROGRESS', day, f
            v.check_in_lat, v.check_in_lng, v.check_in_accuracy = _d(lat + 0.0003), _d(lng + 0.0002), 12
            v.check_in_distance_m, v.check_in_ok = 40, True
            v.save()
        if t <= now and v.status == 'IN_PROGRESS':
            outcome, note = OUTCOMES.get(purpose, ('INTERESTED', ''))
            v.status, v.check_out_at, v.duration_min = 'COMPLETED', t, mins
            v.check_out_lat, v.check_out_lng, v.check_out_distance_m = v.check_in_lat, v.check_in_lng, 40
            v.outcome, v.notes = outcome, note
            v.collection_amount = Decimal('185000') if outcome == 'PAYMENT_COLLECTED' else Decimal('0')
            v.contact_met = v.site.contact_person
            v.save()


@transaction.atomic
def ensure_today(tenant):
    from .field import new_visit_no
    from .models import AttendancePunch, Employee, FieldDay, FieldSite, FieldVisit, LocationPing
    now = timezone.now()
    t = today()
    tz = timezone.get_current_timezone()
    # Demo days start at 9:30, or 2½ hours ago when the demo is opened later (so people are always mid-route).
    start = max(timezone.make_aware(datetime.combine(t, time(9, 30)), tz), now - timedelta(hours=2, minutes=30))
    if start > now - timedelta(minutes=20):
        start = now - timedelta(hours=2)
    made = 0
    for code, plan in ROUTES.items():
        emp = Employee.objects.filter(tenant=tenant, employee_code=code, status='ACTIVE').first()
        if not emp:
            continue
        FieldDay.objects.filter(employee=emp, status='ACTIVE', date__lt=t).update(status='AUTO_CLOSED')
        if FieldDay.objects.filter(employee=emp, date=t).exists():
            continue
        r0 = plan['route'][0]
        day = FieldDay.objects.create(tenant=tenant, employee=emp, date=t, started_at=start, start_lat=_d(r0[0]), start_lng=_d(r0[1]),
                                      vehicle=plan['vehicle'], consent_at=start, device='Demo phone')
        AttendancePunch.objects.get_or_create(tenant=tenant, employee=emp, at=start, defaults={
            'kind': 'IN', 'latitude': _d(r0[0]), 'longitude': _d(r0[1]), 'source': 'FIELD', 'note': 'Start of field day'})
        for k, (site_name, purpose, idx, mins) in enumerate(plan['stops']):
            site = FieldSite.objects.filter(tenant=tenant, name=site_name).first()
            if site is None:
                lat, lng = plan['route'][idx]
                site = FieldSite.objects.create(tenant=tenant, name=site_name, latitude=_d(lat), longitude=_d(lng), location_verified=True,
                                                assigned_to=emp)
            else:   # keep the timetable's stop exactly on the site
                lat, lng = float(site.latitude), float(site.longitude)
                plan['route'][idx] = (lat, lng)
            FieldVisit.objects.get_or_create(tenant=tenant, employee=emp, site=site, planned_date=t, defaults={
                'visit_no': new_visit_no(tenant), 'purpose': purpose, 'planned_time': (start + timedelta(minutes=60 + 75 * k)).astimezone(tz).time().replace(second=0, microsecond=0),
                'objective': {'COMMISSIONING': 'Loop check and start-up of the analyser panel', 'SALES_VISIT': 'Discuss the open enquiry and present the new range',
                              'COLLECTION': 'Collect the pending payment against the last invoice', 'SERVICE': 'Breakdown call — flow transmitter',
                              'AMC': 'Quarterly calibration visit', 'DEMO': 'Live demo for the plant head', 'MEETING': 'Quarterly review with procurement'}.get(purpose, '')})
        last_at = now - timedelta(minutes=40) if plan['mode'] == 'OFFLINE' else now
        rows = []
        at = start
        while at <= last_at:
            lat, lng, speed, kind, stop = where(plan, start, at)
            rows.append(LocationPing(tenant=tenant, employee=emp, day=day, at=at, latitude=_d(lat), longitude=_d(lng),
                                     accuracy_m=random.randint(6, 25), speed_mps=Decimal(str(round(speed, 2))),
                                     battery_pct=max(18, 96 - int((at - start).total_seconds() // 900))))
            at += timedelta(minutes=2)
        LocationPing.objects.bulk_create(rows, ignore_conflicts=True)
        _sync_visits(emp, day, plan, start, last_at)
        made += 1
    return made


def advance(tenant):
    """One new GPS point for each demo person still sharing their location (called by the live map)."""
    from .models import Employee, FieldDay, FieldVisit, LocationPing
    ensure_today(tenant)
    now = timezone.now()
    moved = 0
    for code, plan in ROUTES.items():
        if plan['mode'] == 'OFFLINE':
            continue
        emp = Employee.objects.filter(tenant=tenant, employee_code=code).first()
        day = FieldDay.objects.filter(employee=emp, status='ACTIVE', date=today()).first() if emp else None
        if not day:
            continue
        last = LocationPing.objects.filter(employee=emp).order_by('-at').first()
        if last and (now - last.at).total_seconds() < 12:
            continue
        for k, (site_name, purpose, idx, mins) in enumerate(plan['stops']):
            v = FieldVisit.objects.filter(employee=emp, planned_date=day.date, site__name=site_name).select_related('site').first()
            if v and v.site and v.site.latitude is not None:
                plan['route'][idx] = (float(v.site.latitude), float(v.site.longitude))
        lat, lng, speed, kind, stop = where(plan, day.started_at, now)
        open_v = FieldVisit.objects.filter(employee=emp, status='IN_PROGRESS').first()
        LocationPing.objects.get_or_create(tenant=tenant, employee=emp, at=now, defaults={
            'day': day, 'visit': open_v, 'latitude': _d(lat), 'longitude': _d(lng), 'accuracy_m': random.randint(6, 20),
            'speed_mps': Decimal(str(round(speed, 2))), 'battery_pct': max(15, 96 - int((now - day.started_at).total_seconds() // 900))})
        _sync_visits(emp, day, plan, day.started_at, now)
        moved += 1
    return {'moved': moved}
