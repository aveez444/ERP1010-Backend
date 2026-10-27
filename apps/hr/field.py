"""
Field force tracking.

How it works on the phone (FieldApp.jsx):
  1. "Start my day" — the person agrees to location sharing for working hours only (consent is stored), picks a vehicle.
     This also punches attendance IN.
  2. While the HR app is open the phone sends its position every tracking_interval_sec (batched; queued offline).
  3. At a client: "Check in" → we measure the distance to the client site's geofence. Purpose = sales visit,
     commissioning, installation, service, collection … The first check-in at a site with no position teaches us
     where the site is.
  4. "Check out" with the outcome (order value, payment collected, work done …).
  5. "End my day" → distance travelled from the GPS trail (jitter and suspicious jumps removed) → travel allowance
     line on the month's expense claim; attendance OUT.

Managers see everyone on the live map (status LIVE / STALE / OFFLINE, activity "At <client> — Commissioning",
"Travelling", "Idle 25 min"), replay any day's route, and get alerts (GPS off, outside geofence, fake-GPS suspicion).

Honest limit: a web page can only read GPS while it is open on the phone (screen on). For all-day background tracking
the same API can be called by a small native wrapper app later — nothing on the server needs to change.
"""
from collections import defaultdict
from datetime import datetime, timedelta
from decimal import Decimal

from django.db import IntegrityError, transaction
from django.utils import timezone

from . import attendance
from .attendance import fmt_distance, haversine_m
from .common import D, D0, local, next_number, notify, r2, settings_for, today


class FieldError(Exception):
    pass


def active_day(employee):
    from .models import FieldDay
    return FieldDay.objects.filter(employee=employee, status='ACTIVE').order_by('-started_at').first()


@transaction.atomic
def start_day(employee, *, lat=None, lng=None, accuracy=None, vehicle='TWO_WHEELER', odometer=None, consent=False, device=''):
    from .models import FieldDay
    if not consent:
        raise FieldError('Please agree to share your location during working hours to start your day.')
    d = active_day(employee)
    if d and local(d.started_at).date() == today():
        return d
    if d:   # yesterday's day left open
        close_day(d, auto=True)
    now = timezone.now()
    day = FieldDay.objects.create(tenant=employee.tenant, employee=employee, date=local(now).date(), started_at=now,
                                  start_lat=D(lat) if lat not in (None, '') else None,
                                  start_lng=D(lng) if lng not in (None, '') else None, vehicle=vehicle or 'TWO_WHEELER',
                                  odometer_start=odometer or None, consent_at=now, device=(device or '')[:200])
    if lat not in (None, ''):
        _save_ping(employee, day, None, {'lat': lat, 'lng': lng, 'accuracy': accuracy, 'at': now}, settings_for(employee.tenant))
    try:
        attendance.punch(employee, kind='IN', lat=lat, lng=lng, accuracy=accuracy, source='FIELD', device=device, note='Start of field day')
    except attendance.PunchError:
        pass
    return day


@transaction.atomic
def end_day(employee, *, lat=None, lng=None, accuracy=None, odometer=None, device=''):
    d = active_day(employee)
    if not d:
        raise FieldError('Your day is not started.')
    open_visit = d.visits.filter(status='IN_PROGRESS').first()
    if open_visit:
        raise FieldError(f'Check out of {open_visit.place} first.')
    if lat not in (None, ''):
        _save_ping(employee, d, None, {'lat': lat, 'lng': lng, 'accuracy': accuracy, 'at': timezone.now()}, settings_for(employee.tenant))
        d.end_lat, d.end_lng = D(lat), D(lng)
    if odometer:
        d.odometer_end = odometer
    close_day(d)
    try:
        attendance.punch(employee, kind='OUT', lat=lat, lng=lng, accuracy=accuracy, source='FIELD', device=device, note='End of field day')
    except attendance.PunchError:
        pass
    return d


def close_day(d, auto=False):
    s = settings_for(d.tenant)
    last = d.pings.order_by('-at').first()
    d.ended_at = last.at if (auto and last) else timezone.now()
    d.status = 'AUTO_CLOSED' if auto else 'ENDED'
    d.distance_km = route_distance_km(list(d.pings.order_by('at')))
    if d.odometer_start and d.odometer_end and d.odometer_end > d.odometer_start:
        odo = D(d.odometer_end - d.odometer_start)
        # trust the odometer only when it is close to what GPS saw (±30%, or GPS had too few points)
        if d.distance_km == 0 or abs(odo - d.distance_km) <= d.distance_km * Decimal('0.3'):
            d.distance_km = odo
    rate = {'TWO_WHEELER': s.km_rate_two_wheeler, 'FOUR_WHEELER': s.km_rate_four_wheeler}.get(d.vehicle, D0)
    d.allowance = r2(d.distance_km * rate)
    visits = d.visits.filter(status='COMPLETED').count()
    d.summary = f'{visits} visit(s), {d.distance_km} km'
    d.save()
    if s.auto_travel_claim and d.allowance > 0:
        add_to_travel_claim(d, rate)
    return d


def add_to_travel_claim(day, rate):
    from .models import ExpenseClaim, ExpenseLine
    month = f'{day.date:%Y-%m}'
    claim = ExpenseClaim.objects.filter(employee=day.employee, auto_month=month, status='DRAFT').first()
    if not claim:
        claim = ExpenseClaim.objects.create(
            tenant=day.tenant, employee=day.employee, auto_month=month,
            claim_no=next_number(day.tenant, ExpenseClaim, 'claim_no', f'TRV/{day.date:%Y%m}/', 3),
            title=f'Field travel — {day.date:%B %Y}', status='DRAFT')
    if ExpenseLine.objects.filter(claim=claim, field_day=day).exists():
        return claim
    ExpenseLine.objects.create(claim=claim, date=day.date, category='TRAVEL_KM', km=day.distance_km, amount=day.allowance,
                               description=f'{day.get_vehicle_display()} — {day.summary}', field_day=day,
                               system_note=f'GPS route {day.distance_km} km × ₹{rate}/km')
    claim.total = sum((ln.amount for ln in claim.lines.all()), D0)
    claim.save(update_fields=['total'])
    return claim


# ─────────────────────────────────────────────────────────────────────────────
# Pings
# ─────────────────────────────────────────────────────────────────────────────

def _parse_at(v):
    if isinstance(v, datetime):
        return v if timezone.is_aware(v) else timezone.make_aware(v)
    if v in (None, ''):
        return timezone.now()
    if isinstance(v, (int, float)) or str(v).isdigit():
        return datetime.fromtimestamp(float(v) / (1000 if float(v) > 1e11 else 1), tz=timezone.get_current_timezone())
    dt = datetime.fromisoformat(str(v).replace('Z', '+00:00'))
    return dt if timezone.is_aware(dt) else timezone.make_aware(dt)


def _save_ping(employee, day, visit, p, s, prev=None):
    from .models import LocationPing
    at = _parse_at(p.get('at'))
    now = timezone.now()
    if at > now + timedelta(minutes=2):
        at = now
    lat, lng = D(p['lat']), D(p['lng'])
    if not (-90 <= lat <= 90 and -180 <= lng <= 180):
        return None
    acc = int(float(p['accuracy'])) if p.get('accuracy') not in (None, '') else None
    flagged, reason = False, ''
    if p.get('mock'):
        flagged, reason = True, 'Phone reports a fake-GPS app'
    elif acc is not None and acc > 500:
        flagged, reason = True, f'Poor GPS accuracy ({acc} m)'
    elif prev is not None:
        secs = (at - prev.at).total_seconds()
        dist = haversine_m(prev.latitude, prev.longitude, lat, lng)
        if secs > 0 and dist > 200 and (dist / secs) * 3.6 > s.max_speed_kmph:
            flagged, reason = True, f'Jumped {fmt_distance(dist)} in {int(secs)} s — possible fake GPS'
    try:
        with transaction.atomic():
            return LocationPing.objects.create(
                tenant=employee.tenant, employee=employee, day=day, visit=visit, at=at, latitude=lat, longitude=lng,
                accuracy_m=acc, speed_mps=D(p['speed']) if p.get('speed') not in (None, '') else None,
                heading=int(float(p['heading'])) if p.get('heading') not in (None, '') else None,
                battery_pct=int(float(p['battery'])) if p.get('battery') not in (None, '') else None,
                is_mock=bool(p.get('mock')), flagged=flagged, flag_reason=reason)
    except IntegrityError:
        return None


def record_pings(employee, pings):
    """Saves a batch of positions from the phone. Positions are only kept while the person's day is started."""
    from .models import LocationPing
    day = active_day(employee)
    if not day:
        return {'saved': 0, 'ignored': len(pings), 'reason': 'Day not started — positions are not recorded.'}
    s = settings_for(employee.tenant)
    visit = day.visits.filter(status='IN_PROGRESS').first()
    prev = LocationPing.objects.filter(employee=employee, flagged=False).order_by('-at').first()
    saved = flagged = 0
    earliest = day.started_at - timedelta(minutes=2)
    for p in sorted(pings[:500], key=lambda x: str(x.get('at', ''))):
        try:
            if _parse_at(p.get('at')) < earliest:      # queued from before the day started — not counted
                continue
            row = _save_ping(employee, day, visit, p, s, prev)
        except (KeyError, ValueError, TypeError, ArithmeticError):
            continue
        if row:
            saved += 1
            if row.flagged:
                flagged += 1
            else:
                prev = row
    if flagged:
        notify(employee.tenant, employee.reporting_manager.user if employee.reporting_manager_id and employee.reporting_manager.user_id else None,
               f'GPS check for {employee.full_name}', f'{flagged} location point(s) looked wrong (fake GPS / jumps).', 'field/live', 'field')
    return {'saved': saved, 'flagged': flagged, 'interval': s.tracking_interval_sec}


def clean_trail(pings, max_acc=150, min_move=25):
    """Drops flagged and inaccurate points and GPS jitter (moves shorter than min_move metres)."""
    out = []
    for p in pings:
        if p.flagged or (p.accuracy_m is not None and p.accuracy_m > max_acc):
            continue
        if out and haversine_m(out[-1].latitude, out[-1].longitude, p.latitude, p.longitude) < min_move:
            continue
        out.append(p)
    return out


def route_distance_km(pings):
    trail = clean_trail(pings)
    total = 0.0
    for a, b in zip(trail, trail[1:]):
        total += haversine_m(a.latitude, a.longitude, b.latitude, b.longitude)
    return r2(total / 1000)


# ─────────────────────────────────────────────────────────────────────────────
# Visits
# ─────────────────────────────────────────────────────────────────────────────

def new_visit_no(tenant):
    from .models import FieldVisit
    return next_number(tenant, FieldVisit, 'visit_no', f'FV/{today():%y%m}/', 4)


@transaction.atomic
def check_in(employee, *, visit=None, site=None, site_name='', purpose='SALES_VISIT', lat=None, lng=None, accuracy=None,
             objective=''):
    from .models import FieldVisit
    day = active_day(employee)
    if not day:
        raise FieldError('Start your day first.')
    if day.visits.filter(status='IN_PROGRESS').exists():
        raise FieldError('You are already checked in somewhere. Check out first.')
    if lat in (None, '') or lng in (None, ''):
        raise FieldError('Location is needed to check in. Turn on GPS and try again.')
    s = settings_for(employee.tenant)
    now = timezone.now()
    if visit is None:
        visit = FieldVisit(tenant=employee.tenant, employee=employee, visit_no=new_visit_no(employee.tenant),
                           planned_date=local(now).date(), site=site, site_name=site_name or (site.name if site else ''),
                           purpose=purpose, objective=objective)
    elif visit.status not in ('PLANNED', 'MISSED'):
        raise FieldError('This visit is already done.')
    site = visit.site
    lat, lng = D(lat), D(lng)
    acc = int(float(accuracy)) if accuracy not in (None, '') else None
    flags = []
    dist = None
    ok = None
    if site and site.latitude is not None:
        dist = haversine_m(lat, lng, site.latitude, site.longitude)
        radius = site.radius_m or s.visit_geofence_m
        ok = dist <= radius + min(acc or 0, 150)
        if not ok:
            flags.append(f'Checked in {fmt_distance(dist)} away from the site')
    elif site:
        site.latitude, site.longitude, site.location_verified = lat, lng, False
        site.save(update_fields=['latitude', 'longitude', 'location_verified'])
        flags.append('Site position learnt from this check-in — confirm it on the map')
    if acc and acc > 200:
        flags.append(f'GPS accuracy was poor ({acc} m)')
    visit.day = day
    visit.status = 'IN_PROGRESS'
    visit.check_in_at, visit.check_in_lat, visit.check_in_lng, visit.check_in_accuracy = now, lat, lng, acc
    visit.check_in_distance_m = int(dist) if dist is not None else None
    visit.check_in_ok = ok
    visit.flags = flags
    visit.save()
    _save_ping(employee, day, visit, {'lat': lat, 'lng': lng, 'accuracy': acc, 'at': now}, s)
    if ok is False and employee.reporting_manager_id and employee.reporting_manager.user_id:
        notify(employee.tenant, employee.reporting_manager.user, f'{employee.full_name} checked in outside the site',
               f'{visit.place}: {flags[0]}', 'field/live', 'field')
    return visit


@transaction.atomic
def check_out(employee, visit, *, lat=None, lng=None, accuracy=None, outcome='', notes='', order_value=0, collection=0,
              contact_met='', next_action='', next_action_date=None, photo=None):
    s = settings_for(employee.tenant)
    if visit.status != 'IN_PROGRESS':
        raise FieldError('You are not checked in to this visit.')
    if not outcome:
        raise FieldError('Choose the outcome of the visit.')
    if s.require_visit_photo and not photo and not visit.photo:
        raise FieldError('Add a photo of the site / meeting before checking out.')
    now = timezone.now()
    visit.check_out_at = now
    if lat not in (None, ''):
        visit.check_out_lat, visit.check_out_lng = D(lat), D(lng)
        site = visit.site
        if site and site.latitude is not None:
            visit.check_out_distance_m = int(haversine_m(lat, lng, site.latitude, site.longitude))
        _save_ping(employee, visit.day, visit, {'lat': lat, 'lng': lng, 'accuracy': accuracy, 'at': now}, s)
    visit.duration_min = int((now - visit.check_in_at).total_seconds() // 60)
    visit.status = 'COMPLETED'
    visit.outcome = outcome
    visit.notes = notes
    visit.order_value = D(order_value)
    visit.collection_amount = D(collection)
    visit.contact_met = contact_met
    visit.next_action = next_action
    visit.next_action_date = next_action_date
    if photo:
        visit.photo = photo
    if visit.duration_min < 5:
        visit.flags = (visit.flags or []) + [f'Very short visit ({visit.duration_min} min)']
    visit.save()
    from . import performance
    performance.refresh_auto_goals(employee)
    return visit


def mark_missed(tenant, before=None):
    """Planned visits whose day has passed without a check-in become MISSED."""
    from .models import FieldVisit
    before = before or today()
    return FieldVisit.objects.filter(tenant=tenant, status='PLANNED', planned_date__lt=before).update(status='MISSED')


def close_stale_days(tenant):
    """Days left open from earlier dates are closed with the last known position."""
    from .models import FieldDay
    n = 0
    for d in FieldDay.objects.filter(tenant=tenant, status='ACTIVE', date__lt=today()):
        close_day(d, auto=True)
        n += 1
    return n


# ─────────────────────────────────────────────────────────────────────────────
# Live board, route replay, analytics
# ─────────────────────────────────────────────────────────────────────────────

def _activity(day, last, recent, open_visit, s, now):
    if open_visit:
        mins = int((now - open_visit.check_in_at).total_seconds() // 60)
        return 'AT_SITE', f'At {open_visit.place} — {open_visit.get_purpose_display()} ({mins} min)'
    if not last:
        return 'NO_SIGNAL', 'Day started — waiting for the first GPS position'
    if last.speed_mps is not None and float(last.speed_mps) > 1.5:
        return 'TRAVELLING', f'Travelling ({float(last.speed_mps) * 3.6:.0f} km/h)'
    window = [p for p in recent if (last.at - p.at).total_seconds() <= 300]
    if window and max(haversine_m(p.latitude, p.longitude, last.latitude, last.longitude) for p in window) > 150:
        return 'TRAVELLING', 'Travelling'
    # idle since the last real move
    idle_from = last.at
    for p in reversed(recent):
        if haversine_m(p.latitude, p.longitude, last.latitude, last.longitude) > 150:
            break
        idle_from = p.at
    idle = int((now - idle_from).total_seconds() // 60)
    return ('IDLE', f'Not moving for {idle} min') if idle >= 15 else ('STOPPED', 'Stopped')


def live_board(tenant, employee_ids=None):
    """One row per field employee: where they are now and what they are doing."""
    from .models import Employee, FieldDay, FieldVisit, LocationPing
    s = settings_for(tenant)
    now = timezone.now()
    d = today()
    qs = Employee.objects.filter(tenant=tenant, status__in=('ACTIVE', 'ON_NOTICE')).select_related('designation', 'department')
    days = {fd.employee_id: fd for fd in FieldDay.objects.filter(tenant=tenant, status='ACTIVE')}
    field_ids = set(qs.filter(work_mode='FIELD').values_list('id', flat=True)) | set(days)
    if employee_ids is not None:
        field_ids &= set(employee_ids)
    emps = {e.id: e for e in qs.filter(id__in=field_ids)}
    since = now - timedelta(hours=14)
    recent = defaultdict(list)
    for p in LocationPing.objects.filter(employee_id__in=emps, at__gte=since, flagged=False).order_by('at'):
        recent[p.employee_id].append(p)
    open_visits = {v.employee_id: v for v in FieldVisit.objects.filter(employee_id__in=emps, status='IN_PROGRESS').select_related('site')}
    today_visits = defaultdict(lambda: {'planned': 0, 'done': 0, 'orders': D0})
    for v in FieldVisit.objects.filter(employee_id__in=emps, planned_date=d):
        t = today_visits[v.employee_id]
        t['planned'] += 1
        if v.status == 'COMPLETED':
            t['done'] += 1
            t['orders'] += v.order_value
    flags_today = defaultdict(int)
    for eid in LocationPing.objects.filter(employee_id__in=emps, at__date=d, flagged=True).values_list('employee_id', flat=True):
        flags_today[eid] += 1
    rows = []
    for eid, e in emps.items():
        day = days.get(eid)
        pts = recent.get(eid, [])
        last = pts[-1] if pts else None
        age = int((now - last.at).total_seconds()) if last else None
        if not day:
            state, activity, text = 'OFF_DUTY', 'OFF_DUTY', 'Day not started'
        else:
            live_secs = max(180, s.tracking_interval_sec * 3)
            state = 'LIVE' if age is not None and age <= live_secs else ('STALE' if age is not None and age <= s.stale_after_min * 60 else 'OFFLINE')
            activity, text = _activity(day, last, pts, open_visits.get(eid), s, now)
            if state == 'OFFLINE':
                text = (f'No signal for {age // 60} min — GPS off or app closed' if age else 'No GPS signal yet') + \
                       (f'. Last: {text}' if activity in ('AT_SITE',) else '')
        trail = clean_trail([p for p in pts if day and p.at >= day.started_at])
        km = 0.0
        for a, b in zip(trail, trail[1:]):
            km += haversine_m(a.latitude, a.longitude, b.latitude, b.longitude)
        ov = open_visits.get(eid)
        rows.append({
            'employee': eid, 'name': e.full_name, 'code': e.employee_code, 'designation': e.designation.name if e.designation_id else '',
            'department': e.department.name if e.department_id else '', 'state': state, 'activity': activity, 'text': text,
            'lat': float(last.latitude) if last else None, 'lng': float(last.longitude) if last else None,
            'accuracy': last.accuracy_m if last else None, 'battery': last.battery_pct if last else None,
            'last_seen': last.at.isoformat() if last else None, 'last_seen_secs': age,
            'day_started': day.started_at.isoformat() if day else None, 'vehicle': day.vehicle if day else None,
            'km_today': round(km / 1000, 1),
            'visit': {'id': ov.id, 'place': ov.place, 'purpose': ov.purpose, 'purpose_label': ov.get_purpose_display(),
                      'since': ov.check_in_at.isoformat(), 'inside_geofence': ov.check_in_ok} if ov else None,
            'visits_planned': today_visits[eid]['planned'], 'visits_done': today_visits[eid]['done'],
            'orders_today': str(today_visits[eid]['orders']), 'gps_flags_today': flags_today.get(eid, 0),
            'trail': [[float(p.latitude), float(p.longitude)] for p in trail[-60:]],
        })
    order = {'LIVE': 0, 'STALE': 1, 'OFFLINE': 2, 'OFF_DUTY': 3}
    rows.sort(key=lambda r: (order[r['state']], r['name']))
    counts = defaultdict(int)
    for r in rows:
        counts[r['state']] += 1
        if r['activity'] == 'AT_SITE':
            counts['AT_SITE'] += 1
        if r['activity'] == 'TRAVELLING':
            counts['TRAVELLING'] += 1
    alerts = []
    for r in rows:
        if r['state'] == 'OFFLINE':
            alerts.append({'employee': r['employee'], 'name': r['name'], 'tone': 'warn', 'text': r['text']})
        if r['gps_flags_today']:
            alerts.append({'employee': r['employee'], 'name': r['name'], 'tone': 'bad',
                           'text': f'{r["gps_flags_today"]} suspicious GPS point(s) today'})
        if r['visit'] and r['visit']['inside_geofence'] is False:
            alerts.append({'employee': r['employee'], 'name': r['name'], 'tone': 'warn',
                           'text': f'Checked in at {r["visit"]["place"]} from outside the site area'})
        if r['activity'] == 'IDLE' and 'min' in r['text']:
            try:
                if int(r['text'].split()[-2]) >= 45:
                    alerts.append({'employee': r['employee'], 'name': r['name'], 'tone': 'info', 'text': r['text']})
            except (ValueError, IndexError):
                pass
        if r['battery'] is not None and r['battery'] <= 15 and r['state'] != 'OFF_DUTY':
            alerts.append({'employee': r['employee'], 'name': r['name'], 'tone': 'info', 'text': f'Phone battery {r["battery"]}%'})
    return {'rows': rows, 'counts': dict(counts), 'alerts': alerts, 'generated_at': now.isoformat(),
            'interval': s.tracking_interval_sec}


def route(employee, d):
    from .models import FieldDay, FieldVisit, LocationPing
    pings = list(LocationPing.objects.filter(employee=employee, at__date=d).order_by('at'))
    days = list(FieldDay.objects.filter(employee=employee, date=d))
    visits = list(FieldVisit.objects.filter(employee=employee).filter(planned_date=d).select_related('site'))
    trail = clean_trail(pings)
    km = 0.0
    segs = []
    for a, b in zip(trail, trail[1:]):
        km += haversine_m(a.latitude, a.longitude, b.latitude, b.longitude)
    # Stops: 10+ minutes within 150 m
    stops = []
    i = 0
    while i < len(trail):
        j = i
        while j + 1 < len(trail) and haversine_m(trail[i].latitude, trail[i].longitude, trail[j + 1].latitude, trail[j + 1].longitude) <= 150:
            j += 1
        mins = (trail[j].at - trail[i].at).total_seconds() / 60
        if mins >= 10:
            stops.append({'lat': float(trail[i].latitude), 'lng': float(trail[i].longitude), 'from': trail[i].at.isoformat(),
                          'to': trail[j].at.isoformat(), 'minutes': int(mins)})
            i = j + 1
        else:
            i += 1
    return {
        'date': str(d), 'employee': employee.id, 'name': employee.full_name,
        'points': [{'lat': float(p.latitude), 'lng': float(p.longitude), 'at': p.at.isoformat(), 'acc': p.accuracy_m,
                    'speed': float(p.speed_mps) if p.speed_mps is not None else None, 'flagged': p.flagged,
                    'reason': p.flag_reason, 'visit': p.visit_id} for p in pings],
        'km': round(km / 1000, 2), 'stops': stops,
        'days': [{'id': x.id, 'started_at': x.started_at.isoformat(), 'ended_at': x.ended_at.isoformat() if x.ended_at else None,
                  'status': x.status, 'vehicle': x.get_vehicle_display(), 'distance_km': str(x.distance_km),
                  'allowance': str(x.allowance)} for x in days],
        'visits': [visit_dict(v) for v in visits],
        'flagged': sum(1 for p in pings if p.flagged),
    }


def visit_dict(v):
    return {
        'id': v.id, 'visit_no': v.visit_no, 'place': v.place, 'site': v.site_id, 'purpose': v.purpose,
        'purpose_label': v.get_purpose_display(), 'status': v.status, 'status_label': v.get_status_display(),
        'planned_date': str(v.planned_date), 'planned_time': v.planned_time.strftime('%H:%M') if v.planned_time else None,
        'check_in_at': v.check_in_at.isoformat() if v.check_in_at else None,
        'check_out_at': v.check_out_at.isoformat() if v.check_out_at else None, 'duration_min': v.duration_min,
        'lat': float(v.check_in_lat) if v.check_in_lat is not None else (float(v.site.latitude) if v.site_id and v.site.latitude is not None else None),
        'lng': float(v.check_in_lng) if v.check_in_lng is not None else (float(v.site.longitude) if v.site_id and v.site.longitude is not None else None),
        'site_lat': float(v.site.latitude) if v.site_id and v.site.latitude is not None else None,
        'site_lng': float(v.site.longitude) if v.site_id and v.site.longitude is not None else None,
        'site_radius': v.site.radius_m if v.site_id else None,
        'check_in_distance_m': v.check_in_distance_m, 'check_in_ok': v.check_in_ok, 'outcome': v.outcome,
        'outcome_label': v.get_outcome_display() if v.outcome else '', 'order_value': str(v.order_value),
        'collection_amount': str(v.collection_amount), 'notes': v.notes, 'flags': v.flags, 'objective': v.objective,
        'next_action': v.next_action, 'next_action_date': str(v.next_action_date) if v.next_action_date else None,
        'contact_met': v.contact_met, 'photo': v.photo.url if v.photo else None,
    }


def analytics(tenant, start, end, employee_ids=None):
    from .models import FieldDay, FieldVisit
    from .models_field import PURPOSES
    visits = FieldVisit.objects.filter(tenant=tenant, planned_date__gte=start, planned_date__lte=end).select_related('employee')
    days = FieldDay.objects.filter(tenant=tenant, date__gte=start, date__lte=end)
    if employee_ids is not None:
        visits = visits.filter(employee_id__in=employee_ids)
        days = days.filter(employee_id__in=employee_ids)
    per = defaultdict(lambda: {'planned': 0, 'completed': 0, 'missed': 0, 'unplanned': 0, 'minutes': 0, 'orders': D0,
                               'collections': D0, 'outside': 0, 'km': D0, 'days': 0, 'allowance': D0, 'name': ''})
    purpose = defaultdict(int)
    outcomes = defaultdict(int)
    by_day = defaultdict(lambda: {'completed': 0, 'orders': D0})
    for v in visits:
        r = per[v.employee_id]
        r['name'] = v.employee.full_name
        if v.status == 'COMPLETED':
            r['completed'] += 1
            r['minutes'] += v.duration_min
            r['orders'] += v.order_value
            r['collections'] += v.collection_amount
            purpose[v.purpose] += 1
            if v.outcome:
                outcomes[v.get_outcome_display()] += 1
            by_day[str(v.planned_date)]['completed'] += 1
            by_day[str(v.planned_date)]['orders'] += v.order_value
            if v.assigned_by_id is None and v.check_in_at and v.created_at and abs((v.check_in_at - v.created_at).total_seconds()) < 120:
                r['unplanned'] += 1
            else:
                r['planned'] += 1
        elif v.status == 'MISSED':
            r['missed'] += 1
            r['planned'] += 1
        elif v.status == 'PLANNED':
            r['planned'] += 1
        if v.check_in_ok is False:
            r['outside'] += 1
    for fd in days.select_related('employee'):
        r = per[fd.employee_id]
        r['name'] = r['name'] or fd.employee.full_name
        r['km'] += fd.distance_km
        r['days'] += 1
        r['allowance'] += fd.allowance
    rows = []
    for eid, r in per.items():
        done_planned = r['completed'] - r['unplanned']
        rows.append({**r, 'employee': eid, 'orders': str(r['orders']), 'collections': str(r['collections']), 'km': str(r['km']),
                     'allowance': str(r['allowance']),
                     'plan_adherence': round(done_planned / r['planned'] * 100) if r['planned'] else None,
                     'avg_minutes': round(r['minutes'] / r['completed']) if r['completed'] else 0,
                     'visits_per_day': round(r['completed'] / r['days'], 1) if r['days'] else None})
    rows.sort(key=lambda x: -x['completed'])
    labels = dict(PURPOSES)
    return {
        'rows': rows,
        'purpose': [{'label': labels.get(k, k), 'code': k, 'count': n} for k, n in sorted(purpose.items(), key=lambda x: -x[1])],
        'outcomes': [{'label': k, 'count': n} for k, n in sorted(outcomes.items(), key=lambda x: -x[1])],
        'trend': [{'date': k, 'completed': v['completed'], 'orders': str(v['orders'])} for k, v in sorted(by_day.items())],
        'totals': {'completed': sum(r['completed'] for r in rows), 'orders': str(sum((D(r['orders']) for r in rows), D0)),
                   'collections': str(sum((D(r['collections']) for r in rows), D0)), 'km': str(sum((D(r['km']) for r in rows), D0)),
                   'missed': sum(r['missed'] for r in rows), 'outside': sum(r['outside'] for r in rows)},
    }
