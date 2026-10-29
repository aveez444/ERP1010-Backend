"""Self-service (My HR, punch, my attendance / leave, my profile) and the HR Command Centre."""
from datetime import timedelta
from decimal import Decimal, InvalidOperation

from django.db.models import Count, Q
from django.utils import timezone
from rest_framework.exceptions import ValidationError
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from . import services
from .access import IsHRManager, IsTenantMember, hr_context, ist_time, today
from .models import (
    AttendanceCorrection, AttendanceRecord, Employee, Holiday, LeaveRequest, LeaveType, Resignation,
)
from .serializers import EmployeeSerializer, EmployeeSelfUpdateSerializer, LeaveRequestSerializer
from .views_time import MEMBER

WORKED = ('PRESENT', 'WORKING')
EXPECTED_OFF = ('HOLIDAY', 'WEEKLY_OFF', None)


def _require_employee(ctx):
    if not ctx.employee:
        raise ValidationError('Your HR profile is not set up yet. Please ask HR to add you.')
    return ctx.employee


def _today_block(emp, book, settings):
    d = book.today
    rec = book.records.get((emp.pk, d))
    st = book.status(emp, d)
    return {
        'date': d, 'status': st, 'punch_rule': emp.punch_rule,
        'in_time': ist_time(rec.punch_in) if rec else None,
        'out_time': ist_time(rec.punch_out) if rec else None,
        'late': book.is_late(rec), 'minutes': book.minutes(rec),
        'can_punch_in': emp.punch_rule != 'NONE' and not (rec and rec.punch_in) and st not in ('LEAVE', None),
        'can_punch_out': bool(rec and rec.punch_in and not rec.punch_out),
        'office': ({'name': emp.office.name, 'has_location': emp.office.latitude is not None,
                    'radius_m': emp.office.radius_m} if emp.office else None),
        'shift': f"{settings.shift_start:%H:%M} - {settings.shift_end:%H:%M}",
    }


class MeView(APIView):
    """GET my HR profile; PATCH my own contact details."""
    permission_classes = MEMBER

    def get(self, request):
        ctx = hr_context(request)
        return Response({
            'linked': ctx.employee is not None,
            'role': ctx.tenant_user.role,
            'is_manager': ctx.is_manager,
            'has_reportees': bool(ctx.reportee_ids()),
            'username': request.user.username,
            'employee': EmployeeSerializer(ctx.employee, context={'request': request}).data if ctx.employee else None,
        })

    def patch(self, request):
        emp = _require_employee(hr_context(request))
        ser = EmployeeSelfUpdateSerializer(emp, data=request.data, partial=True)
        ser.is_valid(raise_exception=True)
        ser.save()
        services.audit(request, 'Own profile updated', emp, ', '.join(ser.validated_data))
        return self.get(request)


class MyHomeView(APIView):
    """Everything on the 'My HR' page in one call."""
    permission_classes = MEMBER

    def get(self, request):
        ctx = hr_context(request)
        d = today()
        data = {'linked': ctx.employee is not None, 'is_manager': ctx.is_manager, 'today': d}

        # Approvals waiting for me
        pend = Q(status='PENDING')
        if not ctx.is_manager:
            pend &= Q(employee__reporting_manager=ctx.employee) if ctx.employee else Q(pk__in=[])
        if ctx.employee:
            pend &= ~Q(employee=ctx.employee)
        data['approvals'] = {
            'leave': LeaveRequest.objects.filter(pend, tenant=request.tenant).count(),
            'corrections': AttendanceCorrection.objects.filter(pend, tenant=request.tenant).count(),
            'resignations': (Resignation.objects.filter(tenant=request.tenant, status='PENDING').count()
                             if ctx.is_manager else 0),
        }
        data['holidays'] = list(Holiday.objects.filter(tenant=request.tenant, date__gte=d)
                                .values('date', 'name', 'is_optional')[:5])
        if not ctx.employee:
            return Response(data)

        emp = ctx.employee
        settings = services.hr_settings(request.tenant)
        first, last = services.month_bounds()
        book = services.DayBook(request.tenant, [emp], first, last)
        data['employee'] = {'id': emp.pk, 'name': emp.full_name, 'code': emp.employee_code,
                            'designation': emp.designation, 'department': emp.department.name if emp.department else '',
                            'reporting_manager': emp.reporting_manager.full_name if emp.reporting_manager else ''}
        data['punch'] = _today_block(emp, book, settings)
        data['month_summary'] = book.summary(emp)
        data['leave_balances'] = services.balances(emp)
        data['my_pending'] = {
            'leave': emp.leave_requests.filter(status='PENDING').count(),
            'corrections': emp.corrections.filter(status='PENDING').count(),
        }
        data['upcoming_leave'] = LeaveRequestSerializer(
            emp.leave_requests.filter(status='APPROVED', end_date__gte=d).select_related('leave_type')[:3],
            many=True, context={'request': request}).data

        team = list(emp.reportees.exclude(status='EXITED'))
        if team:
            tbook = services.DayBook(request.tenant, team, d, d)
            data['team_today'] = [{'id': e.pk, 'name': e.full_name, 'status': tbook.status(e, d),
                                   'in_time': ist_time(getattr(tbook.records.get((e.pk, d)), 'punch_in', None))}
                                  for e in team]
        return Response(data)


class PunchView(APIView):
    """POST {lat, lng} -> punch in, or punch out if already in. Location is checked against the punch rule."""
    permission_classes = MEMBER

    def post(self, request):
        emp = _require_employee(hr_context(request))
        if emp.status == 'EXITED':
            raise ValidationError('You have exited the company.')
        if emp.punch_rule == 'NONE':
            raise ValidationError('You do not need to punch; your attendance is marked automatically.')
        lat, lng = self._coords(request.data)
        distance = None
        if emp.punch_rule == 'OFFICE':
            office = emp.office
            if not office or office.latitude is None:
                raise ValidationError('Your office location is not set. Please ask HR.')
            if lat is None:
                raise ValidationError('Please allow location access to punch from the office.')
            distance = services.distance_m(lat, lng, office.latitude, office.longitude)
            if distance > office.radius_m:
                raise ValidationError(f'You are {distance} m from {office.name}. Punch is allowed within {office.radius_m} m.')
        elif lat is not None and emp.office and emp.office.latitude is not None:
            distance = services.distance_m(lat, lng, emp.office.latitude, emp.office.longitude)

        d, now = today(), timezone.now()
        rec, _ = AttendanceRecord.objects.get_or_create(tenant=request.tenant, employee=emp, date=d)
        if not rec.punch_in:
            rec.punch_in, rec.in_lat, rec.in_lng, rec.in_distance_m, rec.source = now, lat, lng, distance, 'PUNCH'
            msg = 'Punched in'
        elif not rec.punch_out:
            rec.punch_out, rec.out_lat, rec.out_lng = now, lat, lng
            msg = 'Punched out'
        else:
            raise ValidationError('You have already punched out today. Ask for a correction if something is wrong.')
        rec.save()
        settings = services.hr_settings(request.tenant)
        book = services.DayBook(request.tenant, [emp], d, d)
        return Response({'message': f'{msg} at {ist_time(now)}', 'punch': _today_block(emp, book, settings)})

    @staticmethod
    def _coords(data):
        try:
            lat, lng = data.get('lat'), data.get('lng')
            if lat in (None, '') or lng in (None, ''):
                return None, None
            lat, lng = Decimal(str(lat)).quantize(Decimal('0.000001')), Decimal(str(lng)).quantize(Decimal('0.000001'))
        except (InvalidOperation, TypeError):
            raise ValidationError('Location could not be read.')
        if not (-90 <= lat <= 90 and -180 <= lng <= 180):
            raise ValidationError('Location could not be read.')
        return lat, lng


class MyAttendanceView(APIView):
    """GET ?month=YYYY-MM -> each day of the month with status and punch times. HR / team leads may pass ?employee=."""
    permission_classes = MEMBER

    def get(self, request):
        ctx = hr_context(request)
        emp = ctx.employee
        other = request.query_params.get('employee')
        if other and (not emp or str(emp.pk) != other):
            emp = Employee.objects.filter(tenant=request.tenant, pk=other).first()
            if not emp or not (ctx.is_manager or emp.reporting_manager_id == getattr(ctx.employee, 'pk', None)):
                raise ValidationError('Not found.')
        emp = _require_employee(ctx) if emp is None else emp
        first, last = services.month_bounds(request.query_params.get('month'))
        book = services.DayBook(request.tenant, [emp], first, last)
        days = []
        for d in services.daterange(first, last):
            rec = book.records.get((emp.pk, d))
            lr = book.leaves.get((emp.pk, d))
            days.append({
                'date': d, 'status': book.status(emp, d), 'in_time': ist_time(rec.punch_in) if rec else None,
                'out_time': ist_time(rec.punch_out) if rec else None, 'minutes': book.minutes(rec),
                'late': book.is_late(rec), 'source': rec.source if rec else None,
                'holiday': book.holidays.get(d, ''), 'leave_type': lr.leave_type.name if lr else '',
            })
        corrections = list(emp.corrections.filter(date__range=(first, last))
                           .values('id', 'date', 'punch_in', 'punch_out', 'reason', 'status'))
        return Response({'employee': {'id': emp.pk, 'name': emp.full_name, 'punch_rule': emp.punch_rule},
                         'month': first.strftime('%Y-%m'), 'days': days, 'summary': book.summary(emp),
                         'corrections': corrections})


class MyLeaveView(APIView):
    """GET ?year= -> my balances, my requests and the year's holidays."""
    permission_classes = MEMBER

    def get(self, request):
        emp = _require_employee(hr_context(request))
        year = int(request.query_params.get('year') or today().year)
        reqs = emp.leave_requests.filter(start_date__year=year).select_related('leave_type', 'decided_by')
        return Response({
            'year': year,
            'balances': services.balances(emp, year),
            'requests': LeaveRequestSerializer(reqs, many=True, context={'request': request, 'hr': hr_context(request)}).data,
            'holidays': list(Holiday.objects.filter(tenant=request.tenant, date__year=year).values('date', 'name', 'is_optional')),
            'leave_types': list(LeaveType.objects.filter(tenant=request.tenant, is_active=True)
                                .values('id', 'name', 'code', 'is_paid', 'allow_half_day')),
        })


class CommandCentreView(APIView):
    """HR managers' dashboard: headcount, today, attrition, departments, trend, people dates, pending work."""
    permission_classes = [IsAuthenticated, IsHRManager]

    def get(self, request):
        t = request.tenant
        d = today()
        all_emps = Employee.objects.filter(tenant=t)
        active = list(all_emps.exclude(status='EXITED').select_related('department'))
        n = len(active)

        # Today
        book = services.DayBook(t, active, d - timedelta(days=13), d)
        today_counts = {}
        for e in active:
            st = book.status(e, d) or 'NA'
            today_counts[st] = today_counts.get(st, 0) + 1
        late_today = sum(1 for e in active if book.is_late(book.records.get((e.pk, d))))

        # 14-day attendance trend (share of expected people who were in)
        trend = []
        for i in range(13, -1, -1):
            day = d - timedelta(days=i)
            expected = present = 0
            for e in active:
                st = book.status(e, day)
                if st in EXPECTED_OFF:
                    continue
                if st in ('LEAVE',):
                    continue
                expected += 1
                if st in WORKED:
                    present += 1
                elif st in ('HALF_DAY', 'HALF_LEAVE'):
                    present += 0.5
            trend.append({'date': day, 'present_pct': round(100 * present / expected, 1) if expected else None,
                          'present': present, 'expected': expected})

        # Attrition, last 12 months
        year_ago = d - timedelta(days=365)
        exits_12m = all_emps.filter(status='EXITED', date_of_exit__gt=year_ago, date_of_exit__lte=d).count()
        start_count = all_emps.filter(date_of_joining__lte=year_ago).exclude(date_of_exit__lte=year_ago).count()
        avg = (start_count + n) / 2 or 1
        month_start = d.replace(day=1)

        # People dates in the next 30 days
        soon = d + timedelta(days=30)
        birthdays = []
        for e in active:
            if not e.date_of_birth:
                continue
            try:
                nxt = e.date_of_birth.replace(year=d.year)
            except ValueError:            # 29 Feb
                nxt = e.date_of_birth.replace(year=d.year, day=28)
            if nxt < d:
                try:
                    nxt = nxt.replace(year=d.year + 1)
                except ValueError:
                    nxt = nxt.replace(year=d.year + 1, day=28)
            if nxt <= soon:
                birthdays.append({'id': e.pk, 'name': e.full_name, 'date': nxt})
        birthdays.sort(key=lambda x: x['date'])
        probation = [{'id': e.pk, 'name': e.full_name, 'date': e.probation_end_date} for e in active
                     if e.probation_end_date and d <= e.probation_end_date <= soon]
        probation.sort(key=lambda x: x['date'])
        notice = [{'id': e.pk, 'name': e.full_name, 'date': e.date_of_exit} for e in active
                  if e.status == 'ON_NOTICE' and e.date_of_exit]

        depts = {}
        modes = {}
        for e in active:
            k = e.department.name if e.department else 'No department'
            depts[k] = depts.get(k, 0) + 1
            modes[e.work_mode] = modes.get(e.work_mode, 0) + 1

        pending = {
            'leave': LeaveRequest.objects.filter(tenant=t, status='PENDING').count(),
            'corrections': AttendanceCorrection.objects.filter(tenant=t, status='PENDING').count(),
            'resignations': Resignation.objects.filter(tenant=t, status='PENDING').count(),
        }
        joiners = all_emps.filter(date_of_joining__gte=month_start, date_of_joining__lte=d).count()
        exits_month = all_emps.filter(date_of_exit__gte=month_start, date_of_exit__lte=d, status='EXITED').count()
        present_now = today_counts.get('PRESENT', 0) + today_counts.get('WORKING', 0)
        on_leave = today_counts.get('LEAVE', 0) + today_counts.get('HALF_LEAVE', 0)

        briefing = []
        if n:
            if d.weekday() in book.settings.work_days and d not in book.holidays:
                briefing.append(f"{present_now} of {n} people are in today, {on_leave} on leave"
                                f"{f' and {late_today} came in late' if late_today else ''}.")
            else:
                briefing.append(f"Today is {book.holidays.get(d) or 'a weekly off'}.")
        if sum(pending.values()):
            parts = [f"{v} {k}" for k, v in pending.items() if v]
            briefing.append(f"Waiting for you: {', '.join(parts)}.")
        if birthdays and birthdays[0]['date'] == d:
            briefing.append(f"Birthday today: {', '.join(b['name'] for b in birthdays if b['date'] == d)}.")
        if probation:
            briefing.append(f"{len(probation)} probation period(s) end in the next 30 days.")
        if not n:
            briefing.append('No employees yet. Add people or create them from existing ERP logins under People.')

        return Response({
            'date': d, 'briefing': briefing,
            'headcount': n, 'joiners_this_month': joiners, 'exits_this_month': exits_month,
            'today': {'present': present_now, 'on_leave': on_leave, 'late': late_today,
                      'not_in': today_counts.get('NOT_IN', 0), 'counts': today_counts},
            'attrition_pct': round(100 * exits_12m / avg, 1), 'exits_12m': exits_12m,
            'departments': sorted(({'name': k, 'count': v} for k, v in depts.items()), key=lambda x: -x['count']),
            'work_modes': [{'mode': k, 'count': v} for k, v in modes.items()],
            'trend': trend, 'birthdays': birthdays[:8], 'probation': probation[:8], 'on_notice': notice[:8],
            'pending': pending,
            'status_split': list(all_emps.values('status').annotate(c=Count('id'))),
        })
