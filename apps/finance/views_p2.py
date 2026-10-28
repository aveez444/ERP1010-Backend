# apps/finance/views_p2.py
"""
Phase 2 API: AI bill capture, Ask your books, Guardian 2.0, learning forecast & what-if,
month-end close, ledger integrity (hash chain), auditor portal, smart collections & interest,
ITC-at-risk, variance explanations, working-capital optimiser and the Ctrl+K search.

Business rules live in the matching modules; these views check permissions, parse input and shape responses.
"""

from datetime import date
from decimal import Decimal

from django.contrib.auth.models import Permission, User
from django.db import transaction
from django.db.models import Q
from django.http import FileResponse, HttpResponse
from django.utils import timezone
from rest_framework import serializers, status
from rest_framework.decorators import action
from rest_framework.exceptions import PermissionDenied, ValidationError
from rest_framework.parsers import FormParser, JSONParser, MultiPartParser
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.accounts.models import TenantUser

from . import (
    access, ai, assistant, audit_portal, capture, chain, close, collect, forecast, guardian, howto, itc, variance, wcap,
)
from .models import AccountingPeriod, FinancialYear, Ledger, LedgerKind, Voucher, VoucherStatus
from .models_ext import FinanceMember, FinanceRole
from .models_p2 import (
    AssistantLog, AuditEngagement, AuditQuery, AuditSample, AuditSampleItem, BillCapture, CloseTask, CollectionAction,
)
from .services import audit
from .views import FINANCE_PERMISSIONS, _parse_date
from .views_ext import TenantViewSet, _dec, _month


def _require(request, cap):
    access.require(request, cap)


def _require_any(request, *caps):
    if not any(access.has(request, c) for c in caps):
        access.require(request, caps[0])


def _ledger(request, pk, kinds=None):
    l = Ledger.objects.filter(tenant=request.tenant, pk=pk).first() if pk else None
    if not l or (kinds and l.kind not in kinds):
        raise ValidationError({'detail': 'Choose a valid party.'})
    return l


def _name(u):
    return (u.get_full_name() or u.username) if u else ''


# ─────────────────────────────────────────────────────────────────────────────
# AI status
# ─────────────────────────────────────────────────────────────────────────────

class AiStatusView(APIView):
    permission_classes = FINANCE_PERMISSIONS

    def get(self, request):
        return Response({**ai.status(request.tenant), 'email_ready': collect.email_ready()})


# ─────────────────────────────────────────────────────────────────────────────
# AI bill capture
# ─────────────────────────────────────────────────────────────────────────────

class CaptureView(APIView):
    """GET recent captures · POST a bill file → read and checked."""
    permission_classes = FINANCE_PERMISSIONS
    parser_classes = [MultiPartParser, FormParser, JSONParser]

    def get(self, request):
        _require(request, 'voucher.create')
        qs = BillCapture.objects.filter(tenant=request.tenant).select_related('supplier', 'voucher', 'created_by')
        if request.query_params.get('status'):
            qs = qs.filter(status__in=request.query_params['status'].split(','))
        return Response([capture.capture_row(c) for c in qs[:60]])

    def post(self, request):
        _require(request, 'voucher.create')
        files = request.FILES.getlist('file')
        if not files:
            raise ValidationError({'detail': 'Choose a bill to upload.'})
        rows = [capture.capture_row(capture.upload(request.tenant, request.user, f)) for f in files[:10]]
        return Response(rows[0] if len(rows) == 1 else rows, status=status.HTTP_201_CREATED)


class CaptureDetailView(APIView):
    permission_classes = FINANCE_PERMISSIONS

    def _get(self, request, pk):
        _require(request, 'voucher.create')
        c = BillCapture.objects.filter(tenant=request.tenant, pk=pk).select_related('supplier', 'voucher', 'created_by').first()
        if not c:
            raise ValidationError({'detail': 'Bill not found.'})
        return c

    def get(self, request, pk):
        c = self._get(request, pk)
        if request.query_params.get('file'):
            return FileResponse(c.file.open('rb'), content_type=c.content_type or 'application/octet-stream',
                                filename=c.file_name, as_attachment=False)
        return Response(capture.capture_row(c))

    def delete(self, request, pk):
        c = self._get(request, pk)
        c.status = 'DISCARDED'
        c.save(update_fields=['status'])
        return Response(status=status.HTTP_204_NO_CONTENT)


class CaptureActionView(APIView):
    """POST check → re-run the checks on edited fields · POST draft → create the draft voucher."""
    permission_classes = FINANCE_PERMISSIONS

    def post(self, request, pk, act):
        _require(request, 'voucher.create')
        c = BillCapture.objects.filter(tenant=request.tenant, pk=pk).first()
        if not c:
            raise ValidationError({'detail': 'Bill not found.'})
        d = request.data
        if act == 'check':
            supplier = Ledger.objects.filter(tenant=request.tenant, pk=d.get('supplier')).first() if d.get('supplier') else None
            fields = {k: d.get(k, '') for k in capture.EMPTY}
            fields['items'] = d.get('items') or []
            warnings, suggest = capture.check(request.tenant, fields, supplier)
            return Response({'warnings': warnings, 'suggest': suggest})
        if act == 'draft':
            if d.get('new_supplier'):
                _require(request, 'masters.manage')
            voucher, totals = capture.create_draft(request.tenant, request.user, c, d)
            return Response({'voucher_id': str(voucher.id), 'totals': {k: str(Decimal(v) / 100) for k, v in totals.items()},
                             'capture': capture.capture_row(BillCapture.objects.get(pk=c.pk))}, status=status.HTTP_201_CREATED)
        raise ValidationError({'detail': 'Unknown action.'})


# ─────────────────────────────────────────────────────────────────────────────
# Ask your books
# ─────────────────────────────────────────────────────────────────────────────

class AssistantView(APIView):
    permission_classes = FINANCE_PERMISSIONS

    def get(self, request):
        _require(request, 'reports.view')
        mine = AssistantLog.objects.filter(tenant=request.tenant, user=request.user)[:15]
        return Response({'ai': ai.status(request.tenant), 'recent': [{'question': x.question, 'at': x.created_at, 'engine': x.engine} for x in mine],
                         'suggestions': ['How much cash do we have?', 'Who owes us the most?', 'What is our profit this month?',
                                         'How much did we spend on rent this year?', 'Why did profit change last month?',
                                         'Biggest payments this quarter', 'GST payable for last month',
                                         'Cash forecast for the next 13 weeks', 'Any risks or red flags?', 'Top 5 customers this year'],
                         'howto': howto.topics()})

    def post(self, request):
        _require(request, 'reports.view')
        return Response(assistant.ask(request.tenant, request.user, request.data.get('question', ''), request.data.get('history') or [],
                                      guide=request.data.get('guide') or None))


# ─────────────────────────────────────────────────────────────────────────────
# Guardian 2.0
# ─────────────────────────────────────────────────────────────────────────────

class GuardianView(APIView):
    permission_classes = FINANCE_PERMISSIONS

    def get(self, request):
        _require(request, 'reports.view')
        return Response(guardian.run(request.tenant))


class GuardianReviewView(APIView):
    permission_classes = FINANCE_PERMISSIONS

    def post(self, request):
        _require_any(request, 'audit.manage', 'voucher.approve')
        d = request.data
        r = guardian.review(request.tenant, request.user, d.get('key', ''), d.get('status', 'OK'), d.get('note', ''),
                            d.get('kind', ''), d.get('title', ''))
        return Response({'key': r.key, 'status': r.status})

    def delete(self, request):
        _require_any(request, 'audit.manage', 'voucher.approve')
        from .models_p2 import GuardianReview
        key = request.query_params.get('key', '')
        GuardianReview.objects.filter(tenant=request.tenant, key=key).delete()
        audit(request.tenant, request.user, 'REOPEN', 'GuardianFinding', key[:64], key[:150])
        return Response(status=status.HTTP_204_NO_CONTENT)


# ─────────────────────────────────────────────────────────────────────────────
# Learning forecast & what-if
# ─────────────────────────────────────────────────────────────────────────────

class ForecastView(APIView):
    permission_classes = FINANCE_PERMISSIONS

    def get(self, request):
        _require(request, 'reports.view')
        return Response(forecast.learning_forecast(request.tenant))

    def post(self, request):
        _require(request, 'reports.view')
        return Response(forecast.learning_forecast(request.tenant, scenario=request.data.get('scenario') or request.data,
                                                   save_snapshot=False))


# ─────────────────────────────────────────────────────────────────────────────
# Month-end close
# ─────────────────────────────────────────────────────────────────────────────

class CloseOverviewView(APIView):
    permission_classes = FINANCE_PERMISSIONS

    def get(self, request):
        _require(request, 'reports.view')
        today = timezone.localdate()
        fy = (FinancialYear.objects.filter(tenant=request.tenant, pk=request.query_params['fy']).first()
              if request.query_params.get('fy') else
              FinancialYear.objects.filter(tenant=request.tenant, start_date__lte=today, end_date__gte=today).first())
        if not fy:
            raise ValidationError({'detail': 'No financial year found.'})
        close.default_tasks(request.tenant)
        years = [{'id': str(y.id), 'name': y.name} for y in FinancialYear.objects.filter(tenant=request.tenant)]
        return Response({'financial_year': {'id': str(fy.id), 'name': fy.name}, 'years': years,
                         'months': close.year_overview(request.tenant, fy)})


class CloseChecklistView(APIView):
    permission_classes = FINANCE_PERMISSIONS

    def _period(self, request, pk):
        p = AccountingPeriod.objects.filter(financial_year__tenant=request.tenant, pk=pk).select_related('closed_by').first()
        if not p:
            raise ValidationError({'detail': 'Month not found.'})
        return p

    def get(self, request, pk):
        _require(request, 'reports.view')
        return Response(close.checklist(request.tenant, self._period(request, pk)))

    def post(self, request, pk, act=None):
        p = self._period(request, pk)
        d = request.data
        if act == 'signoff':
            _require_any(request, 'periods.close', 'voucher.create')
            close.sign_off(request.tenant, request.user, p, d.get('key', ''), d.get('status', 'DONE'), d.get('note', ''))
        elif act == 'unsign':
            _require_any(request, 'periods.close', 'voucher.create')
            close.undo_sign_off(request.tenant, request.user, p, d.get('key', ''))
        elif act == 'lock':
            _require(request, 'periods.close')
            close.lock(request.tenant, request.user, p, d.get('force_note', ''))
        else:
            raise ValidationError({'detail': 'Unknown action.'})
        return Response(close.checklist(request.tenant, self._period(request, pk)))


class CloseTaskSerializer(serializers.ModelSerializer):
    owner_name = serializers.SerializerMethodField()

    class Meta:
        model = CloseTask
        fields = ('id', 'title', 'description', 'owner', 'owner_name', 'due_day', 'sequence', 'is_active')

    def get_owner_name(self, obj):
        return _name(obj.owner)

    def validate_owner(self, value):
        if value and not TenantUser.objects.filter(user=value, tenant=self.context['request'].tenant).exists():
            raise serializers.ValidationError('Choose someone from this company.')
        return value


class CloseTaskViewSet(TenantViewSet):
    queryset = CloseTask.objects.all()
    serializer_class = CloseTaskSerializer
    write_cap = 'periods.close'


# ─────────────────────────────────────────────────────────────────────────────
# Ledger integrity (hash chain)
# ─────────────────────────────────────────────────────────────────────────────

class IntegrityView(APIView):
    permission_classes = FINANCE_PERMISSIONS

    def get(self, request):
        _require(request, 'reports.view')
        chain.seal_pending(request.tenant)
        return Response(chain.verify(request.tenant))

    def post(self, request):
        _require_any(request, 'audit.manage', 'settings.manage')
        a = chain.anchor(request.tenant, request.user, request.data.get('note', '') or 'Saved by hand')
        audit(request.tenant, request.user, 'ANCHOR', 'LedgerChain', a.seq, f'Fingerprint {a.hash[:12]}…')
        return Response(chain.verify(request.tenant), status=status.HTTP_201_CREATED)


# ─────────────────────────────────────────────────────────────────────────────
# Auditor portal
# ─────────────────────────────────────────────────────────────────────────────

def _engagement(request, pk):
    e = audit_portal.visible_engagements(request.tenant, request.user, access.has(request, 'audit.manage')).filter(pk=pk).first()
    if not e:
        raise ValidationError({'detail': 'Engagement not found, or your access to it has ended.'})
    return e


class EngagementsView(APIView):
    permission_classes = FINANCE_PERMISSIONS

    def get(self, request):
        _require_any(request, 'audit.manage', 'audit.review')
        qs = audit_portal.visible_engagements(request.tenant, request.user, access.has(request, 'audit.manage'))
        return Response({'engagements': [audit_portal.engagement_summary(e) for e in qs],
                         'can_manage': access.has(request, 'audit.manage'), 'can_review': access.has(request, 'audit.review')})

    @transaction.atomic
    def post(self, request):
        _require(request, 'audit.manage')
        d = request.data
        pf, pt = _parse_date(d.get('period_from'), None), _parse_date(d.get('period_to'), None)
        if not (d.get('name') and pf and pt) or pf > pt:
            raise ValidationError({'detail': 'Enter a name and a valid period.'})
        e = AuditEngagement.objects.create(tenant=request.tenant, name=d['name'][:120], period_from=pf, period_to=pt,
                                           access_until=_parse_date(d.get('access_until'), None),
                                           materiality=_dec(d.get('materiality'), 'materiality'), notes=d.get('notes', ''),
                                           created_by=request.user)
        self._auditors(request, e, d)
        audit(request.tenant, request.user, 'CREATE', 'AuditEngagement', e.id, e.name)
        return Response(audit_portal.engagement_summary(e), status=status.HTTP_201_CREATED)

    @staticmethod
    def _auditors(request, e, d):
        ids = [int(x) for x in (d.get('auditors') or []) if str(x).isdigit()]
        users = list(User.objects.filter(id__in=ids, tenantuser__tenant=request.tenant))
        new = d.get('new_auditor') or {}
        if new.get('username'):
            _require(request, 'users.manage')
            if User.objects.filter(username__iexact=new['username'].strip()).exists():
                raise ValidationError({'detail': f'The username "{new["username"]}" is taken.'})
            if len(new.get('password') or '') < 8:
                raise ValidationError({'detail': 'Give the auditor a password of at least 8 characters.'})
            first, _, last = (new.get('full_name') or '').strip().partition(' ')
            u = User.objects.create_user(username=new['username'].strip(), password=new['password'], first_name=first,
                                         last_name=last, email=(new.get('email') or '').strip())
            u.user_permissions.set(Permission.objects.filter(content_type__app_label='finance'))
            TenantUser.objects.create(user=u, tenant=request.tenant, role='employee')
            role = access.ensure_roles(request.tenant)['Auditor']
            FinanceMember.objects.create(tenant=request.tenant, user=u, role=role, access_until=e.access_until)
            audit(request.tenant, request.user, 'CREATE', 'User', u.id, u.username, role='Auditor', engagement=e.name)
            users.append(u)
        if 'auditors' in d or users:
            e.auditors.set(users)


class EngagementDetailView(APIView):
    permission_classes = FINANCE_PERMISSIONS

    def get(self, request, pk):
        _require_any(request, 'audit.manage', 'audit.review')
        e = _engagement(request, pk)
        samples = [{'id': str(s.id), 'name': s.name, 'method': s.method, 'method_label': s.get_method_display(), 'seed': s.seed,
                    'params': s.params, 'population_count': s.population_count, 'population_value': s.population_value,
                    'items': s.items.count(), 'verified': s.items.filter(status='VERIFIED').count(),
                    'exceptions': s.items.filter(status='EXCEPTION').count(), 'created_by': _name(s.created_by),
                    'created_at': s.created_at} for s in e.samples.select_related('created_by')]
        queries = [{'id': str(q.id), 'subject': q.subject, 'question': q.question, 'status': q.status, 'status_label': q.get_status_display(),
                    'answer': q.answer, 'voucher_id': str(q.voucher_id) if q.voucher_id else None,
                    'voucher_number': q.voucher.voucher_number if q.voucher else None, 'raised_by': _name(q.raised_by),
                    'raised_at': q.raised_at, 'answered_by': _name(q.answered_by), 'answered_at': q.answered_at}
                   for q in e.queries.select_related('voucher', 'raised_by', 'answered_by')]
        users = [{'id': tu.user_id, 'username': tu.user.username, 'name': _name(tu.user)}
                 for tu in TenantUser.objects.filter(tenant=request.tenant, is_active=True).select_related('user')]
        return Response({**audit_portal.engagement_summary(e), 'sample_list': samples, 'queries': queries, 'users': users})

    @transaction.atomic
    def patch(self, request, pk):
        _require(request, 'audit.manage')
        e = _engagement(request, pk)
        d = request.data
        for f in ('name', 'notes', 'status'):
            if f in d:
                setattr(e, f, d[f])
        for f in ('period_from', 'period_to', 'access_until'):
            if f in d:
                setattr(e, f, _parse_date(d[f], None) if d[f] else None)
        if 'materiality' in d:
            e.materiality = _dec(d['materiality'], 'materiality')
        e.save()
        EngagementsView._auditors(request, e, d)
        if 'access_until' in d:                            # keep the auditors' own logins in step
            FinanceMember.objects.filter(tenant=request.tenant, user__in=e.auditors.all(), role__name='Auditor').update(access_until=e.access_until)
        audit(request.tenant, request.user, 'UPDATE', 'AuditEngagement', e.id, e.name, fields=sorted(d.keys()))
        return Response(audit_portal.engagement_summary(e))

    def delete(self, request, pk):
        _require(request, 'audit.manage')
        e = _engagement(request, pk)
        audit(request.tenant, request.user, 'DELETE', 'AuditEngagement', e.id, e.name)
        e.delete()
        return Response(status=status.HTTP_204_NO_CONTENT)


class EngagementActionView(APIView):
    permission_classes = FINANCE_PERMISSIONS

    def get(self, request, pk, act):
        _require_any(request, 'audit.manage', 'audit.review')
        e = _engagement(request, pk)
        if act == 'working-paper':
            resp = HttpResponse(audit_portal.working_paper(e), content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')
            safe = ''.join(ch if ch.isalnum() or ch in ' -_' else '_' for ch in e.name)
            resp['Content-Disposition'] = f'attachment; filename="Working paper - {safe}.xlsx"'
            return resp
        raise ValidationError({'detail': 'Unknown action.'})

    def post(self, request, pk, act):
        _require_any(request, 'audit.manage', 'audit.review')
        e = _engagement(request, pk)
        d = request.data
        if act == 'population':
            pop = audit_portal.population(e, d.get('filters'))
            value = sum((v.amount for v in pop), Decimal(0))
            return Response({'count': len(pop), 'value': value,
                             'suggested_size': audit_portal.suggested_size(value, e.materiality, d.get('confidence', '95'),
                                                                           d.get('expected_error_pct', 0))})
        if act == 'samples':
            s = audit_portal.create_sample(e, request.user, d.get('method'), d.get('size') or 25, d.get('seed'), d.get('filters'), d.get('name', ''))
            return Response({'id': str(s.id)}, status=status.HTTP_201_CREATED)
        if act == 'queries':
            if not (d.get('subject') and d.get('question')):
                raise ValidationError({'detail': 'Enter a subject and the question.'})
            v = Voucher.objects.filter(tenant=request.tenant, pk=d.get('voucher')).first() if d.get('voucher') else None
            q = AuditQuery.objects.create(tenant=request.tenant, engagement=e, voucher=v, subject=d['subject'][:150],
                                          question=d['question'], raised_by=request.user)
            audit(request.tenant, request.user, 'QUERY', 'AuditEngagement', e.id, q.subject)
            return Response({'id': str(q.id)}, status=status.HTTP_201_CREATED)
        raise ValidationError({'detail': 'Unknown action.'})


class SampleView(APIView):
    permission_classes = FINANCE_PERMISSIONS

    def _sample(self, request, pk):
        s = AuditSample.objects.filter(tenant=request.tenant, pk=pk).select_related('engagement').first()
        if not s:
            raise ValidationError({'detail': 'Sample not found.'})
        _engagement(request, s.engagement_id)
        return s

    def get(self, request, pk):
        _require_any(request, 'audit.manage', 'audit.review')
        s = self._sample(request, pk)
        return Response({'id': str(s.id), 'name': s.name, 'method': s.get_method_display(), 'seed': s.seed, 'params': s.params,
                         'population_count': s.population_count, 'population_value': s.population_value,
                         'engagement': str(s.engagement_id), 'rows': audit_portal.sample_rows(s)})

    def delete(self, request, pk):
        _require_any(request, 'audit.manage', 'audit.review')
        s = self._sample(request, pk)
        audit(request.tenant, request.user, 'DELETE', 'AuditSample', s.id, s.name)
        s.delete()
        return Response(status=status.HTTP_204_NO_CONTENT)


class SampleItemView(APIView):
    permission_classes = FINANCE_PERMISSIONS

    def patch(self, request, pk):
        _require(request, 'audit.review')
        it = AuditSampleItem.objects.filter(pk=pk, sample__tenant=request.tenant).select_related('sample').first()
        if not it:
            raise ValidationError({'detail': 'Item not found.'})
        _engagement(request, it.sample.engagement_id)
        st = request.data.get('status')
        if st not in dict(AuditSampleItem.STATUS):
            raise ValidationError({'detail': 'Choose Verified, Exception or Not checked.'})
        if st == 'EXCEPTION' and not (request.data.get('note') or '').strip():
            raise ValidationError({'detail': 'Describe the exception.'})
        it.status, it.note = st, (request.data.get('note') or '')[:500]
        it.reviewed_by, it.reviewed_at = (request.user, timezone.now()) if st != 'PENDING' else (None, None)
        it.save()
        return Response({'id': it.id, 'status': it.status})


class QueryView(APIView):
    permission_classes = FINANCE_PERMISSIONS

    def patch(self, request, pk):
        q = AuditQuery.objects.filter(tenant=request.tenant, pk=pk).first()
        if not q:
            raise ValidationError({'detail': 'Query not found.'})
        _engagement(request, q.engagement_id)
        d = request.data
        if 'answer' in d:
            _require(request, 'audit.manage')
            q.answer, q.status, q.answered_by, q.answered_at = d['answer'], 'ANSWERED', request.user, timezone.now()
        if d.get('status') in ('OPEN', 'CLOSED'):
            _require_any(request, 'audit.review', 'audit.manage')
            q.status = d['status']
        q.save()
        audit(request.tenant, request.user, 'UPDATE', 'AuditQuery', q.id, q.subject, status=q.status)
        return Response({'id': str(q.id), 'status': q.status})


# ─────────────────────────────────────────────────────────────────────────────
# Smart collections, interest, credit limits
# ─────────────────────────────────────────────────────────────────────────────

class CollectionsView(APIView):
    permission_classes = FINANCE_PERMISSIONS

    def get(self, request):
        _require(request, 'reports.view')
        return Response(collect.overview(request.tenant))


class CollectionPartyView(APIView):
    permission_classes = FINANCE_PERMISSIONS

    def get(self, request, pk, act):
        _require(request, 'reports.view')
        party = _ledger(request, pk, [LedgerKind.CUSTOMER])
        if act == 'message':
            return Response(collect.draft_message(request.tenant, party, request.query_params.get('tone', 'friendly'),
                                                  request.query_params.get('channel', 'WHATSAPP')))
        if act == 'history':
            return Response([{'id': str(a.id), 'channel': a.get_channel_display(), 'tone': a.tone, 'message': a.message,
                              'amount': a.amount, 'promise_date': a.promise_date, 'status': a.status, 'by': _name(a.created_by),
                              'at': a.created_at} for a in CollectionAction.objects.filter(tenant=request.tenant, party=party)
                             .select_related('created_by')[:50]])
        if act == 'qr':
            amount = _dec(request.query_params.get('amount'), 'amount')
            link = collect.upi_link(request.tenant, amount, f'Dues {party.name}'[:60])
            if not link:
                raise ValidationError({'detail': 'Add the company UPI ID in Finance Settings first.'})
            return HttpResponse(collect.qr_png(link), content_type='image/png')
        raise ValidationError({'detail': 'Unknown action.'})

    def post(self, request, pk, act):
        _require(request, 'collections.manage')
        party = _ledger(request, pk, [LedgerKind.CUSTOMER])
        d = request.data
        promise = _parse_date(d.get('promise_date'), None) if d.get('promise_date') else None
        if act == 'send':
            ch = d.get('channel', 'WHATSAPP')
            if ch not in ('EMAIL', 'WHATSAPP', 'SMS'):
                raise ValidationError({'detail': 'Choose e-mail, WhatsApp or SMS.'})
            return Response(collect.send(request.tenant, request.user, party, ch, d.get('tone', ''), d.get('text', ''),
                                         d.get('subject', ''), promise))
        if act == 'log':
            ch = d.get('channel', 'NOTE')
            if ch not in dict(CollectionAction.CHANNELS):
                raise ValidationError({'detail': 'Invalid channel.'})
            a = collect.log_action(request.tenant, request.user, party, ch, message=d.get('note', ''), promise_date=promise)
            return Response({'id': str(a.id)}, status=status.HTTP_201_CREATED)
        if act == 'limit':
            old = party.credit_limit
            party.credit_limit = _dec(d.get('credit_limit'), 'credit limit') if d.get('credit_limit') not in (None, '') else None
            if party.credit_limit is not None and party.credit_limit < 0:
                raise ValidationError({'detail': 'A credit limit cannot be negative.'})
            party.save(update_fields=['credit_limit', 'updated_at'])
            audit(request.tenant, request.user, 'UPDATE', 'Ledger', party.id, party.name, changed=['credit_limit'],
                  **{'from': {'credit_limit': str(old)}})
            return Response({'credit_limit': party.credit_limit})
        raise ValidationError({'detail': 'Unknown action.'})


class InterestView(APIView):
    permission_classes = FINANCE_PERMISSIONS

    def get(self, request):
        _require(request, 'reports.view')
        as_of = _parse_date(request.query_params.get('as_of'), timezone.localdate())
        return Response(collect.interest_preview(request.tenant, as_of, rate=request.query_params.get('rate')))

    def post(self, request):
        _require(request, 'collections.manage')
        _require(request, 'voucher.create')
        as_of = _parse_date(request.data.get('as_of'), timezone.localdate())
        return Response({'results': collect.charge_interest(request.tenant, request.user, as_of, request.data.get('parties') or [],
                                                            request.data.get('rate'))})


class CreditCheckView(APIView):
    permission_classes = FINANCE_PERMISSIONS

    def get(self, request):
        party = _ledger(request, request.query_params.get('party'), [LedgerKind.CUSTOMER])
        return Response(collect.credit_check(request.tenant, party, _dec(request.query_params.get('amount'), 'amount')))


# ─────────────────────────────────────────────────────────────────────────────
# ITC at risk
# ─────────────────────────────────────────────────────────────────────────────

class ItcView(APIView):
    permission_classes = FINANCE_PERMISSIONS

    def get(self, request):
        if request.query_params.get('party'):
            party = _ledger(request, request.query_params['party'], [LedgerKind.VENDOR])
            on = _parse_date(request.query_params.get('date'), timezone.localdate())
            return Response(itc.payment_check(request.tenant, party, _dec(request.query_params.get('amount'), 'amount'), on))
        _require(request, 'reports.view')
        return Response(itc.at_risk(request.tenant))


# ─────────────────────────────────────────────────────────────────────────────
# Variance, working capital, search
# ─────────────────────────────────────────────────────────────────────────────

class VarianceView(APIView):
    permission_classes = FINANCE_PERMISSIONS

    def get(self, request):
        _require(request, 'reports.view')
        month = _month(request.query_params.get('month') or timezone.localdate().strftime('%Y-%m'))
        compare = request.query_params.get('compare', 'previous')
        if compare not in ('previous', 'last_year', 'budget'):
            raise ValidationError({'detail': 'compare must be previous, last_year or budget.'})
        r = variance.explain(request.tenant, month, compare)
        if request.query_params.get('ai'):
            try:
                r['narrative'] = variance.narrate(request.tenant, r)
            except ai.AIUnavailable as exc:
                r['narrative_error'] = str(exc)
        return Response(r)


class WorkingCapitalView(APIView):
    permission_classes = FINANCE_PERMISSIONS

    def get(self, request):
        _require(request, 'reports.view')
        return Response(wcap.optimiser(request.tenant))


class SearchView(APIView):
    """Ctrl+K palette: vouchers by number / party / narration / amount, and ledgers by name / GSTIN."""
    permission_classes = FINANCE_PERMISSIONS

    def get(self, request):
        q = (request.query_params.get('q') or '').strip()
        if len(q) < 2:
            return Response({'vouchers': [], 'ledgers': []})
        vq = Q(voucher_number__icontains=q) | Q(party_ledger__name__icontains=q) | Q(narration__icontains=q) | Q(reference_number__icontains=q)
        amount = q.replace(',', '').replace('₹', '')
        try:
            vq |= Q(amount=Decimal(amount))
        except ArithmeticError:
            pass
        vouchers = (Voucher.objects.filter(tenant=request.tenant).filter(vq).select_related('party_ledger')
                    .order_by('-voucher_date', '-created_at')[:8])
        ledgers = Ledger.objects.filter(tenant=request.tenant).filter(
            Q(name__icontains=q) | Q(alias__icontains=q) | Q(gstin__icontains=q) | Q(code__iexact=q)).select_related('group')[:8]
        return Response({
            'vouchers': [{'id': str(v.id), 'number': v.voucher_number or 'Draft', 'type': v.voucher_type, 'date': v.voucher_date,
                          'amount': v.amount, 'party': v.party_ledger.name if v.party_ledger else '', 'status': v.status,
                          'narration': v.narration[:80]} for v in vouchers],
            'ledgers': [{'id': str(l.id), 'name': l.name, 'group': l.group.name, 'kind': l.kind} for l in ledgers],
        })
