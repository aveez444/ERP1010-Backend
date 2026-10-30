# apps/finance/views_ext.py
"""
Phase 1 API: access & roles, banking, recurring entries, budgets, fixed assets, TDS/TCS,
GST, statutory statements, foreign currency, data import and backups.

Business rules live in the matching modules (banking.py, tds.py, gst.py …); these views only
check permissions, parse input and shape responses.
"""

import json
from datetime import date
from decimal import Decimal, InvalidOperation

from django.contrib.auth.models import User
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
from rest_framework.viewsets import ModelViewSet

from apps.accounts.models import TenantUser

from . import access, assets, backup, banking, budgets, forex, gst, importer, schedules, statements, tds
from .models import ApprovalRule, FinancialYear, Ledger, LedgerEntry, LedgerKind, Voucher, VoucherStatus
from .models_ext import (
    ApprovalLevel, AssetCategory, BankRule, BankStatement, BankStatementLine, Budget, Currency, DepreciationRun,
    EInvoice, EwayBill, ExchangeRate, FinanceMember, FinanceRole, FixedAsset, GstReturn, Gstr2bUpload, ImportJob,
    RecurringRun, RecurringVoucher, TdsChallan, TdsEntry, TdsSection,
)
from .views import FINANCE_PERMISSIONS, _parse_date


def _require(request, cap):
    access.require(request, cap)


def _dec(value, field='amount'):
    try:
        return Decimal(str(value if value not in (None, '') else 0))
    except InvalidOperation:
        raise ValidationError({'detail': f'"{value}" is not a valid {field}.'})


def _month(value):
    """'2026-09' or '2026-09-01' → date(2026, 9, 1)."""
    if not value:
        raise ValidationError({'detail': 'Choose a month.'})
    try:
        y, m = str(value)[:7].split('-')
        return date(int(y), int(m), 1)
    except (ValueError, TypeError):
        raise ValidationError({'detail': f'"{value}" is not a month. Use YYYY-MM.'})


def _ledger(request, value, field='ledger'):
    if not value:
        return None
    obj = Ledger.objects.filter(tenant=request.tenant, id=value).first()
    if not obj:
        raise ValidationError({'detail': f'Invalid {field}.'})
    return obj


def _json_download(data, filename):
    resp = HttpResponse(json.dumps(data, indent=2, default=str), content_type='application/json')
    resp['Content-Disposition'] = f'attachment; filename="{filename}"'
    return resp


class TenantViewSet(ModelViewSet):
    """Tenant-scoped CRUD with a capability required for writes."""
    permission_classes = FINANCE_PERMISSIONS
    write_cap = 'settings.manage'
    pagination_class = None

    def get_queryset(self):
        return self.queryset.model.objects.filter(tenant=self.request.tenant)

    def perform_create(self, serializer):
        _require(self.request, self.write_cap)
        serializer.save(tenant=self.request.tenant)

    def perform_update(self, serializer):
        _require(self.request, self.write_cap)
        serializer.save()

    def perform_destroy(self, instance):
        _require(self.request, self.write_cap)
        instance.delete()


class TenantFKMixin:
    """Serializer mixin: every related object must belong to the request's company."""
    def validate(self, attrs):
        tenant = self.context['request'].tenant
        for k, v in attrs.items():
            if hasattr(v, 'tenant_id') and v.tenant_id != tenant.id:
                raise serializers.ValidationError({k: 'Invalid choice.'})
        return attrs


# ─────────────────────────────────────────────────────────────────────────────
# Access: my capabilities, roles, members, approval levels, SoD
# ─────────────────────────────────────────────────────────────────────────────

class MyAccessView(APIView):
    permission_classes = FINANCE_PERMISSIONS

    def get(self, request):
        m = access.get_member(request.tenant, request.user)
        return Response({'role': m.role.name, 'role_id': str(m.role_id), 'capabilities': sorted(access.capabilities(request.tenant, request.user)),
                         'max_voucher_amount': m.max_voucher_amount, 'max_approval_amount': m.max_approval_amount,
                         'allowed_voucher_types': m.allowed_voucher_types, 'all_capabilities': access.CAPABILITIES,
                         'access_until': m.access_until, 'access_expired': access.access_expired(m)})


class FinanceRoleSerializer(serializers.ModelSerializer):
    member_count = serializers.SerializerMethodField()

    class Meta:
        model = FinanceRole
        fields = ('id', 'name', 'description', 'capabilities', 'is_system', 'member_count')
        read_only_fields = ('is_system',)

    def get_member_count(self, obj):
        return obj.members.count()

    def validate_capabilities(self, value):
        bad = [c for c in value if c not in access.CAPABILITIES]
        if bad:
            raise serializers.ValidationError(f'Unknown capabilities: {", ".join(bad)}')
        return sorted(set(value))


class FinanceRoleViewSet(TenantViewSet):
    queryset = FinanceRole.objects.all()
    serializer_class = FinanceRoleSerializer
    write_cap = 'users.manage'

    def get_queryset(self):
        access.ensure_roles(self.request.tenant)
        return FinanceRole.objects.filter(tenant=self.request.tenant)

    def perform_destroy(self, instance):
        _require(self.request, 'users.manage')
        if instance.is_system:
            raise ValidationError({'detail': 'Built-in roles cannot be deleted. Create a copy instead.'})
        if instance.members.exists():
            raise ValidationError({'detail': 'Move the users in this role to another role first.'})
        instance.delete()


class MembersView(APIView):
    """GET list of users with roles; POST add a user; PATCH ?user=<id> change role / limits."""
    permission_classes = FINANCE_PERMISSIONS

    def _row(self, tu):
        m = access.get_member(tu.tenant, tu.user)
        return {'user_id': tu.user_id, 'username': tu.user.username, 'name': tu.user.get_full_name() or tu.user.username,
                'email': tu.user.email, 'is_active': tu.is_active, 'role_id': str(m.role_id), 'role': m.role.name,
                'max_voucher_amount': m.max_voucher_amount, 'max_approval_amount': m.max_approval_amount,
                'allowed_voucher_types': m.allowed_voucher_types, 'last_login': tu.user.last_login,
                'access_until': m.access_until, 'access_expired': access.access_expired(m)}

    def get(self, request):
        return Response([self._row(tu) for tu in TenantUser.objects.filter(tenant=request.tenant).exclude(user__api_key__isnull=False)
                         .select_related('user', 'tenant')
                         .order_by('user__username')])

    @transaction.atomic
    def post(self, request):
        _require(request, 'users.manage')
        d = request.data
        username = (d.get('username') or '').strip()
        password = d.get('password') or ''
        if not username or len(password) < 8:
            raise ValidationError({'detail': 'Enter a username and a password of at least 8 characters.'})
        if User.objects.filter(username__iexact=username).exists():
            raise ValidationError({'detail': f'The username "{username}" is taken.'})
        role = FinanceRole.objects.filter(tenant=request.tenant, id=d.get('role')).first()
        if not role:
            raise ValidationError({'detail': 'Choose a role.'})
        first, _, last = (d.get('full_name') or '').strip().partition(' ')
        user = User.objects.create_user(username=username, password=password, first_name=first, last_name=last,
                                        email=(d.get('email') or '').strip())
        manager_like = 'voucher.approve' in role.capabilities or 'settings.manage' in role.capabilities
        tu = TenantUser.objects.create(user=user, tenant=request.tenant, role='manager' if manager_like else 'employee')
        # Screens also check Django's model permissions; the finance role decides what the person may actually do.
        from django.contrib.auth.models import Permission
        user.user_permissions.set(Permission.objects.filter(content_type__app_label='finance'))
        FinanceMember.objects.create(tenant=request.tenant, user=user, role=role,
                                     access_until=_parse_date(d.get('access_until'), None) if d.get('access_until') else None)
        from .services import audit
        audit(request.tenant, request.user, 'CREATE', 'User', user.id, username, role=role.name)
        return Response(self._row(tu), status=status.HTTP_201_CREATED)

    @transaction.atomic
    def patch(self, request):
        _require(request, 'users.manage')
        tu = TenantUser.objects.filter(tenant=request.tenant, user_id=request.query_params.get('user')).select_related('user', 'tenant').first()
        if not tu:
            raise ValidationError({'detail': 'User not found.'})
        m = access.get_member(request.tenant, tu.user)
        d = request.data
        if 'role' in d:
            role = FinanceRole.objects.filter(tenant=request.tenant, id=d['role']).first()
            if not role:
                raise ValidationError({'detail': 'Invalid role.'})
            if tu.user_id == request.user.id and 'users.manage' not in role.capabilities:
                raise ValidationError({'detail': 'You cannot remove your own right to manage users.'})
            m.role = role
            tu.role = 'manager' if ('voucher.approve' in role.capabilities or 'settings.manage' in role.capabilities) else 'employee'
        for f in ('max_voucher_amount', 'max_approval_amount'):
            if f in d:
                setattr(m, f, _dec(d[f], f) if d[f] not in (None, '') else None)
        if 'allowed_voucher_types' in d:
            m.allowed_voucher_types = list(d['allowed_voucher_types'] or [])
        if 'access_until' in d:
            m.access_until = _parse_date(d['access_until'], None) if d['access_until'] else None
        if 'is_active' in d:
            if tu.user_id == request.user.id and not d['is_active']:
                raise ValidationError({'detail': 'You cannot switch off your own login.'})
            tu.is_active = bool(d['is_active'])
        m.save()
        tu.save()
        from .services import audit
        audit(request.tenant, request.user, 'UPDATE', 'User', tu.user_id, tu.user.username, fields=sorted(d.keys()))
        return Response(self._row(tu))


class ApprovalLevelsView(APIView):
    """GET/PUT /finance/approval-rules/<id>/levels/ — extra approval steps above level 1."""
    permission_classes = FINANCE_PERMISSIONS

    def _rule(self, request, pk):
        rule = ApprovalRule.objects.filter(tenant=request.tenant, pk=pk).first()
        if not rule:
            raise ValidationError({'detail': 'Approval rule not found.'})
        return rule

    def _out(self, rule):
        return [{'level': lv.level, 'min_amount': lv.min_amount, 'approver_role': str(lv.approver_role_id) if lv.approver_role_id else None,
                 'approver_role_name': lv.approver_role.name if lv.approver_role else None, 'approver_user': lv.approver_user_id,
                 'approver_user_name': (lv.approver_user.get_full_name() or lv.approver_user.username) if lv.approver_user else None}
                for lv in rule.levels.select_related('approver_role', 'approver_user')]

    def get(self, request, pk):
        return Response(self._out(self._rule(request, pk)))

    @transaction.atomic
    def put(self, request, pk):
        _require(request, 'settings.manage')
        rule = self._rule(request, pk)
        rows = request.data if isinstance(request.data, list) else request.data.get('levels', [])
        rule.levels.all().delete()
        for i, row in enumerate(rows, start=2):
            role = FinanceRole.objects.filter(tenant=request.tenant, id=row.get('approver_role')).first() if row.get('approver_role') else None
            user = None
            if row.get('approver_user'):
                user = User.objects.filter(id=row['approver_user'], tenantuser__tenant=request.tenant).first()
            ApprovalLevel.objects.create(rule=rule, level=i, min_amount=_dec(row.get('min_amount')), approver_role=role, approver_user=user)
        from .services import audit
        audit(request.tenant, request.user, 'UPDATE', 'ApprovalRule', rule.id, f'{rule.voucher_type} levels', levels=len(rows) + 1)
        return Response(self._out(rule))


class SodView(APIView):
    permission_classes = FINANCE_PERMISSIONS

    def get(self, request):
        _require(request, 'reports.view')
        return Response(access.sod_report(request.tenant))


# ─────────────────────────────────────────────────────────────────────────────
# Banking
# ─────────────────────────────────────────────────────────────────────────────

class BankSummaryView(APIView):
    permission_classes = FINANCE_PERMISSIONS

    def get(self, request):
        return Response(banking.summary(request.tenant))


class BankImportView(APIView):
    permission_classes = FINANCE_PERMISSIONS
    parser_classes = [MultiPartParser, FormParser]

    def post(self, request):
        _require(request, 'banking.reconcile')
        bank = _ledger(request, request.data.get('bank_ledger'), 'bank account')
        if not bank or not request.FILES.get('file'):
            raise ValidationError({'detail': 'Choose the bank account and the statement file.'})
        stmt, matched = banking.import_statement(request.tenant, bank, request.FILES['file'], request.user,
                                                 password=request.data.get('password') or '')
        return Response({'statement_id': str(stmt.id), 'lines': stmt.line_count, 'duplicates_skipped': stmt.duplicates_skipped,
                         'auto_matched': matched, 'period_from': stmt.period_from, 'period_to': stmt.period_to},
                        status=status.HTTP_201_CREATED)


def _line_row(l):
    return {'id': str(l.id), 'txn_date': l.txn_date, 'value_date': l.value_date, 'description': l.description,
            'reference': l.reference, 'withdrawal': l.withdrawal, 'deposit': l.deposit, 'balance': l.balance,
            'status': l.status, 'created_voucher': str(l.created_voucher_id) if l.created_voucher_id else None,
            'matched': [{'entry_id': str(c.ledger_entry_id), 'voucher_id': str(c.ledger_entry.voucher_id),
                         'voucher_number': c.ledger_entry.voucher.voucher_number, 'method': c.method, 'confidence': c.confidence}
                        for c in l.clearings.all()]}


def _entry_row(e):
    v = e.voucher
    c = getattr(e, 'clearing', None) if hasattr(e, 'clearing') else None
    return {'id': str(e.id), 'date': e.entry_date, 'voucher_id': str(v.id), 'voucher_number': v.voucher_number,
            'voucher_type': v.voucher_type, 'party': v.party_ledger.name if v.party_ledger else '', 'narration': v.narration[:160],
            'instrument': v.instrument_number, 'debit': e.debit, 'credit': e.credit,
            'bank_date': c.bank_date if c else None, 'method': c.method if c else None}


class BankWorkspaceView(APIView):
    """GET /finance/banking/<ledger_id>/workspace/?status=UNMATCHED&from=&to= → statement lines + uncleared book entries."""
    permission_classes = FINANCE_PERMISSIONS

    def get(self, request, pk):
        bank = _ledger(request, pk, 'bank account')
        if bank.kind != LedgerKind.BANK:
            raise ValidationError({'detail': 'Not a bank ledger.'})
        p = request.query_params
        lines = (BankStatementLine.objects.filter(tenant=request.tenant, bank_ledger=bank)
                 .prefetch_related('clearings__ledger_entry__voucher').order_by('-txn_date', '-line_no'))
        if p.get('status'):
            lines = lines.filter(status__in=p['status'].upper().split(','))
        if p.get('from'):
            lines = lines.filter(txn_date__gte=_parse_date(p['from'], None))
        if p.get('to'):
            lines = lines.filter(txn_date__lte=_parse_date(p['to'], None))
        entries = banking.uncleared_entries(request.tenant, bank)
        cleared = (LedgerEntry.objects.filter(tenant=request.tenant, ledger=bank, clearing__isnull=False)
                   .select_related('voucher', 'voucher__party_ledger', 'clearing').order_by('-clearing__bank_date')[:100])
        counts = {s: BankStatementLine.objects.filter(tenant=request.tenant, bank_ledger=bank, status=s).count()
                  for s in ('UNMATCHED', 'MATCHED', 'IGNORED')}
        return Response({
            'bank': {'id': str(bank.id), 'name': bank.name, 'account_number': bank.account_number},
            'counts': counts, 'lines': [_line_row(l) for l in lines[:500]],
            'uncleared': [_entry_row(e) for e in entries[:500]], 'uncleared_count': entries.count(),
            'recently_cleared': [_entry_row(e) for e in cleared],
            'statements': [{'id': str(s.id), 'file_name': s.file_name, 'period_from': s.period_from, 'period_to': s.period_to,
                            'lines': s.line_count, 'uploaded_at': s.uploaded_at, 'closing_balance': s.closing_balance}
                           for s in BankStatement.objects.filter(tenant=request.tenant, bank_ledger=bank)[:20]],
        })


class BankLineActionView(APIView):
    """POST /finance/banking/lines/<id>/<action>/  action = match | unmatch | ignore | restore | book ;  GET …/suggestions/"""
    permission_classes = FINANCE_PERMISSIONS

    def _line(self, request, pk):
        line = BankStatementLine.objects.filter(tenant=request.tenant, pk=pk).select_related('bank_ledger').first()
        if not line:
            raise ValidationError({'detail': 'Statement line not found.'})
        return line

    def get(self, request, pk, act):
        line = self._line(request, pk)
        if act != 'suggestions':
            raise ValidationError({'detail': 'Unknown action.'})
        rule = banking.rule_for(request.tenant, line)
        return Response({'suggestions': banking.suggestions(request.tenant, line),
                         'rule': {'id': str(rule.id), 'name': rule.name, 'ledger': str(rule.ledger_id), 'ledger_name': rule.ledger.name,
                                  'narration': rule.narration} if rule else None})

    def post(self, request, pk, act):
        _require(request, 'banking.reconcile')
        line = self._line(request, pk)
        if act == 'match':
            banking.match(request.tenant, line, request.data.get('entry_ids') or [], request.user)
        elif act == 'unmatch':
            banking.unmatch(request.tenant, line, request.user)
        elif act in ('ignore', 'restore'):
            banking.ignore_line(request.tenant, line, request.user, act == 'ignore')
        elif act == 'book':
            _require(request, 'voucher.create')
            ledger = _ledger(request, request.data.get('ledger'))
            if not ledger:
                raise ValidationError({'detail': 'Choose the ledger to book this line to.'})
            v = banking.create_voucher_from_line(request.tenant, line, ledger, request.user,
                                                 request.data.get('narration', ''), request.data.get('bill_reference', ''))
            line.refresh_from_db()
            return Response({'line': _line_row(line), 'voucher_id': str(v.id), 'voucher_number': v.voucher_number, 'status': v.status})
        else:
            raise ValidationError({'detail': 'Unknown action.'})
        line.refresh_from_db()
        return Response(_line_row(line))


class BankAutoMatchView(APIView):
    permission_classes = FINANCE_PERMISSIONS

    def post(self, request):
        _require(request, 'banking.reconcile')
        bank = _ledger(request, request.data.get('bank_ledger'), 'bank account')
        return Response({'matched': banking.auto_match(request.tenant, bank, request.user)})


class BankDateView(APIView):
    """POST /finance/banking/entries/<entry_id>/bank-date/ {bank_date: 'YYYY-MM-DD' | null}"""
    permission_classes = FINANCE_PERMISSIONS

    def post(self, request, pk):
        _require(request, 'banking.reconcile')
        entry = LedgerEntry.objects.filter(tenant=request.tenant, pk=pk).select_related('ledger', 'voucher').first()
        if not entry:
            raise ValidationError({'detail': 'Entry not found.'})
        banking.set_bank_date(request.tenant, entry, _parse_date(request.data.get('bank_date'), None), request.user)
        return Response({'ok': True})


class BankStatementDeleteView(APIView):
    permission_classes = FINANCE_PERMISSIONS

    def delete(self, request, pk):
        _require(request, 'banking.reconcile')
        stmt = BankStatement.objects.filter(tenant=request.tenant, pk=pk).first()
        if not stmt:
            raise ValidationError({'detail': 'Statement not found.'})
        if stmt.lines.filter(status='MATCHED').exists():
            raise ValidationError({'detail': 'Some lines of this statement are matched. Unmatch them first.'})
        stmt.delete()
        return Response(status=status.HTTP_204_NO_CONTENT)


class BrsView(APIView):
    permission_classes = FINANCE_PERMISSIONS

    def get(self, request):
        bank = _ledger(request, request.query_params.get('bank_ledger'), 'bank account')
        if not bank:
            raise ValidationError({'detail': 'Choose a bank account.'})
        return Response(banking.brs(request.tenant, bank, _parse_date(request.query_params.get('as_of'), timezone.localdate())))


class BankRuleSerializer(TenantFKMixin, serializers.ModelSerializer):
    ledger_name = serializers.CharField(source='ledger.name', read_only=True)
    bank_ledger_name = serializers.CharField(source='bank_ledger.name', read_only=True, default=None)

    class Meta:
        model = BankRule
        fields = ('id', 'name', 'bank_ledger', 'bank_ledger_name', 'contains', 'direction', 'ledger', 'ledger_name',
                  'narration', 'priority', 'is_active', 'times_used')
        read_only_fields = ('times_used',)


class BankRuleViewSet(TenantViewSet):
    queryset = BankRule.objects.all()
    serializer_class = BankRuleSerializer
    write_cap = 'banking.reconcile'


# ─────────────────────────────────────────────────────────────────────────────
# Recurring entries
# ─────────────────────────────────────────────────────────────────────────────

class RecurringSerializer(serializers.ModelSerializer):
    amount = serializers.SerializerMethodField()
    created_by_name = serializers.SerializerMethodField()
    last_run = serializers.SerializerMethodField()

    class Meta:
        model = RecurringVoucher
        fields = ('id', 'name', 'voucher_type', 'frequency', 'day_of_month', 'start_date', 'end_date', 'next_run_date',
                  'narration', 'lines', 'auto_post', 'reverse_next_period', 'is_active', 'run_count', 'last_run_date',
                  'amount', 'created_by_name', 'last_run', 'created_at')
        read_only_fields = ('next_run_date', 'run_count', 'last_run_date', 'created_at')

    def get_amount(self, obj):
        return str(sum((Decimal(str(l['amount'])) for l in obj.lines if l.get('side') == 'DR'), Decimal('0')))

    def get_created_by_name(self, obj):
        return (obj.created_by.get_full_name() or obj.created_by.username) if obj.created_by else None

    def get_last_run(self, obj):
        r = obj.runs.first()
        return {'date': r.run_date, 'status': r.status, 'message': r.message, 'voucher_id': str(r.voucher_id) if r.voucher_id else None} if r else None

    def validate(self, attrs):
        tenant = self.context['request'].tenant
        if 'lines' in attrs:
            schedules.validate_lines(tenant, attrs['lines'])
        d = attrs.get('day_of_month', getattr(self.instance, 'day_of_month', 1))
        if not (1 <= d <= 28 or d == 31):
            raise serializers.ValidationError({'day_of_month': 'Use a day from 1 to 28, or 31 for the last day of the month.'})
        return attrs

    def create(self, validated):
        validated['next_run_date'] = schedules.first_date(validated['frequency'], validated.get('day_of_month', 1), validated['start_date'])
        validated['created_by'] = self.context['request'].user
        return super().create(validated)

    def update(self, instance, validated):
        obj = super().update(instance, validated)
        if {'start_date', 'frequency', 'day_of_month'} & set(validated) and not obj.run_count:
            obj.next_run_date = schedules.first_date(obj.frequency, obj.day_of_month, obj.start_date)
            obj.save(update_fields=['next_run_date'])
        return obj


class RecurringViewSet(TenantViewSet):
    queryset = RecurringVoucher.objects.all()
    serializer_class = RecurringSerializer
    write_cap = 'schedules.manage'

    def get_queryset(self):
        return RecurringVoucher.objects.filter(tenant=self.request.tenant).select_related('created_by').prefetch_related('runs')

    @action(detail=False, methods=['post'])
    def run(self, request):
        _require(request, 'schedules.manage')
        return Response(schedules.run_due(request.tenant, user=request.user))

    @action(detail=False, methods=['get'])
    def upcoming(self, request):
        return Response(schedules.upcoming(request.tenant, int(request.query_params.get('days', 45))))

    @action(detail=False, methods=['post'], url_path='from-voucher')
    def from_voucher(self, request):
        _require(request, 'schedules.manage')
        d = request.data
        v = Voucher.objects.filter(tenant=request.tenant, pk=d.get('voucher')).first()
        if not v:
            raise ValidationError({'detail': 'Voucher not found.'})
        s = schedules.create_from_voucher(
            v, request.user, d.get('name', ''), d.get('frequency', 'MONTHLY'), int(d.get('day_of_month') or 1),
            _parse_date(d.get('start_date'), timezone.localdate()), _parse_date(d.get('end_date'), None),
            bool(d.get('auto_post', True)), bool(d.get('reverse_next_period', False)))
        return Response(RecurringSerializer(s, context={'request': request}).data, status=status.HTTP_201_CREATED)

    @action(detail=True, methods=['get'])
    def runs(self, request, pk=None):
        return Response([{'id': str(r.id), 'run_date': r.run_date, 'status': r.status, 'message': r.message,
                          'voucher_id': str(r.voucher_id) if r.voucher_id else None,
                          'voucher_number': r.voucher.voucher_number if r.voucher else None}
                         for r in self.get_object().runs.select_related('voucher')[:60]])


# ─────────────────────────────────────────────────────────────────────────────
# Budgets
# ─────────────────────────────────────────────────────────────────────────────

class BudgetSerializer(TenantFKMixin, serializers.ModelSerializer):
    financial_year_name = serializers.CharField(source='financial_year.name', read_only=True)
    cost_centre_name = serializers.CharField(source='cost_centre.name', read_only=True, default=None)
    line_count = serializers.SerializerMethodField()
    total = serializers.SerializerMethodField()

    class Meta:
        model = Budget
        fields = ('id', 'name', 'financial_year', 'financial_year_name', 'cost_centre', 'cost_centre_name', 'is_active',
                  'notes', 'line_count', 'total', 'created_at', 'updated_at')

    def get_line_count(self, obj):
        return obj.lines.count()

    def get_total(self, obj):
        exp = sum((sum(Decimal(str(a or 0)) for a in l.amounts) for l in obj.lines.select_related('ledger') if l.ledger.nature == 'EXPENSE'), Decimal('0'))
        inc = sum((sum(Decimal(str(a or 0)) for a in l.amounts) for l in obj.lines.select_related('ledger') if l.ledger.nature == 'INCOME'), Decimal('0'))
        return {'expense': str(exp), 'income': str(inc)}


class BudgetViewSet(TenantViewSet):
    queryset = Budget.objects.all()
    serializer_class = BudgetSerializer
    write_cap = 'budgets.manage'

    def perform_create(self, serializer):
        _require(self.request, 'budgets.manage')
        serializer.save(tenant=self.request.tenant, created_by=self.request.user)

    @action(detail=True, methods=['get', 'put'])
    def lines(self, request, pk=None):
        budget = self.get_object()
        if request.method == 'PUT':
            _require(request, 'budgets.manage')
            budgets.save_lines(budget, request.data.get('lines') or [])
        return Response({'months': [m.strftime('%b %y') for m in budgets.month_starts(budget.financial_year)],
                         'lines': [{'ledger': str(l.ledger_id), 'ledger_name': l.ledger.name, 'group': l.ledger.group.name,
                                    'nature': l.ledger.nature, 'amounts': l.amounts}
                                   for l in budget.lines.select_related('ledger__group').order_by('ledger__nature', 'ledger__name')]})

    @action(detail=True, methods=['get'])
    def report(self, request, pk=None):
        _require(request, 'reports.view')
        upto = request.query_params.get('upto')
        return Response(budgets.report(self.get_object(), int(upto) if upto not in (None, '') else None))

    @action(detail=True, methods=['get'])
    def suggest(self, request, pk=None):
        return Response(budgets.from_last_year(self.get_object(), request.query_params.get('uplift', 0)))


# ─────────────────────────────────────────────────────────────────────────────
# Fixed assets
# ─────────────────────────────────────────────────────────────────────────────

class AssetCategorySerializer(TenantFKMixin, serializers.ModelSerializer):
    asset_count = serializers.SerializerMethodField()
    asset_ledger_name = serializers.CharField(source='asset_ledger.name', read_only=True)
    accum_dep_ledger_name = serializers.CharField(source='accum_dep_ledger.name', read_only=True)
    dep_expense_ledger_name = serializers.CharField(source='dep_expense_ledger.name', read_only=True)

    class Meta:
        model = AssetCategory
        fields = ('id', 'name', 'asset_ledger', 'asset_ledger_name', 'accum_dep_ledger', 'accum_dep_ledger_name',
                  'dep_expense_ledger', 'dep_expense_ledger_name', 'method', 'useful_life_years', 'wdv_rate',
                  'residual_pct', 'it_block_rate', 'asset_count')

    def get_asset_count(self, obj):
        return obj.assets.count()


class AssetCategoryViewSet(TenantViewSet):
    queryset = AssetCategory.objects.all()
    serializer_class = AssetCategorySerializer
    write_cap = 'assets.manage'

    @action(detail=False, methods=['post'])
    def defaults(self, request):
        _require(request, 'assets.manage')
        made = assets.setup_default_categories(request.tenant)
        return Response({'created': len(made)})

    def perform_destroy(self, instance):
        _require(self.request, 'assets.manage')
        if instance.assets.exists():
            raise ValidationError({'detail': 'This category has assets. Move or delete them first.'})
        instance.delete()


class FixedAssetSerializer(TenantFKMixin, serializers.ModelSerializer):
    category_name = serializers.CharField(source='category.name', read_only=True)
    cost_centre_name = serializers.CharField(source='cost_centre.name', read_only=True, default=None)
    accumulated = serializers.SerializerMethodField()
    wdv = serializers.SerializerMethodField()

    class Meta:
        model = FixedAsset
        fields = ('id', 'code', 'name', 'category', 'category_name', 'description', 'location', 'cost_centre', 'cost_centre_name',
                  'purchase_date', 'put_to_use_date', 'cost', 'residual_value', 'opening_accum_dep', 'purchase_voucher',
                  'supplier', 'invoice_number', 'status', 'disposal_date', 'disposal_amount', 'disposal_voucher',
                  'accumulated', 'wdv', 'created_at')
        read_only_fields = ('code', 'status', 'disposal_date', 'disposal_amount', 'disposal_voucher', 'created_at')

    def get_accumulated(self, obj):
        return str(assets.charged(obj))

    def get_wdv(self, obj):
        return str(obj.cost - assets.charged(obj))

    def validate(self, attrs):
        attrs = super().validate(attrs)
        cost = attrs.get('cost', getattr(self.instance, 'cost', 0))
        if cost is None or cost <= 0:
            raise serializers.ValidationError({'cost': 'Enter the cost of the asset.'})
        ptu = attrs.get('put_to_use_date', getattr(self.instance, 'put_to_use_date', None))
        pd = attrs.get('purchase_date', getattr(self.instance, 'purchase_date', None))
        if ptu and pd and ptu < pd:
            raise serializers.ValidationError({'put_to_use_date': 'An asset cannot be used before it was bought.'})
        if 'residual_value' not in attrs and not self.instance:
            cat = attrs.get('category')
            attrs['residual_value'] = (cost * Decimal(cat.residual_pct) / 100).quantize(Decimal('0.01')) if cat else 0
        if self.instance and self.instance.depreciation.exists() and any(
                k in attrs and attrs[k] != getattr(self.instance, k) for k in ('cost', 'category', 'put_to_use_date', 'residual_value')):
            raise serializers.ValidationError({'detail': 'Depreciation has been charged on this asset — cost, category and dates can no longer change.'})
        return attrs


class FixedAssetViewSet(TenantViewSet):
    queryset = FixedAsset.objects.all()
    serializer_class = FixedAssetSerializer
    write_cap = 'assets.manage'

    def get_queryset(self):
        return FixedAsset.objects.filter(tenant=self.request.tenant).select_related('category', 'cost_centre')

    def perform_create(self, serializer):
        _require(self.request, 'assets.manage')
        serializer.save(tenant=self.request.tenant, created_by=self.request.user)

    def perform_destroy(self, instance):
        _require(self.request, 'assets.manage')
        if instance.depreciation.exists() or instance.status == 'DISPOSED':
            raise ValidationError({'detail': 'Depreciation has been charged on this asset — dispose of it instead of deleting.'})
        instance.delete()

    @action(detail=False, methods=['get'])
    def register(self, request):
        return Response(assets.register(request.tenant, _parse_date(request.query_params.get('as_of'), timezone.localdate())))

    def _fy(self, request):
        fid = request.query_params.get('fy')
        fy = FinancialYear.objects.filter(tenant=request.tenant, id=fid).first() if fid else None
        if not fy:
            from .services import get_financial_year
            fy = get_financial_year(request.tenant, timezone.localdate())
        return fy

    @action(detail=False, methods=['get'])
    def schedule(self, request):
        return Response(assets.schedule(request.tenant, self._fy(request)))

    @action(detail=False, methods=['get'], url_path='income-tax')
    def income_tax(self, request):
        return Response(assets.income_tax_blocks(request.tenant, self._fy(request)))

    @action(detail=False, methods=['get'], url_path='depreciation-preview')
    def depreciation_preview(self, request):
        return Response(assets.preview(request.tenant, _parse_date(request.query_params.get('period_end'), timezone.localdate())))

    @action(detail=False, methods=['post'], url_path='run-depreciation')
    def run_depreciation(self, request):
        _require(request, 'assets.manage')
        run = assets.run_depreciation(request.tenant, _parse_date(request.data.get('period_end'), None) or timezone.localdate(), request.user)
        return Response({'id': str(run.id), 'total': run.total, 'voucher_id': str(run.voucher_id),
                         'voucher_status': run.voucher.status, 'voucher_number': run.voucher.voucher_number})

    @action(detail=False, methods=['get'])
    def runs(self, request):
        return Response([{'id': str(r.id), 'period_end': r.period_end, 'total': r.total, 'assets': r.lines.count(),
                          'voucher_id': str(r.voucher_id) if r.voucher_id else None,
                          'voucher_number': r.voucher.voucher_number if r.voucher else None,
                          'voucher_status': r.voucher.status if r.voucher else None, 'created_at': r.created_at}
                         for r in DepreciationRun.objects.filter(tenant=request.tenant).select_related('voucher')[:36]])

    @action(detail=False, methods=['post'], url_path=r'runs/(?P<run_id>[^/.]+)/undo')
    def undo(self, request, run_id=None):
        _require(request, 'assets.manage')
        run = DepreciationRun.objects.filter(tenant=request.tenant, pk=run_id).first()
        if not run:
            raise ValidationError({'detail': 'Run not found.'})
        assets.undo_run(run, request.user)
        return Response({'ok': True})

    @action(detail=True, methods=['post'])
    def dispose(self, request, pk=None):
        _require(request, 'assets.manage')
        asset = self.get_object()
        d = request.data
        _, v, result = assets.dispose(asset, _parse_date(d.get('date'), timezone.localdate()), _dec(d.get('sale_amount')),
                                      _ledger(request, d.get('proceeds_ledger'), 'proceeds ledger'), request.user)
        return Response({'voucher_id': str(v.id), 'voucher_number': v.voucher_number, 'status': v.status, 'profit_or_loss': result})

    @action(detail=True, methods=['get'])
    def plan(self, request, pk=None):
        asset = self.get_object()
        upto = _parse_date(request.query_params.get('upto'), None) or assets.month_end(date(timezone.localdate().year + 1, 3, 1))
        return Response({'charged': assets.charged(asset), 'rows': assets.plan(asset, upto),
                         'history': [{'period_end': l.run.period_end, 'amount': l.amount, 'closing_wdv': l.closing_wdv}
                                     for l in asset.depreciation.select_related('run').order_by('run__period_end')]})


# ─────────────────────────────────────────────────────────────────────────────
# TDS / TCS
# ─────────────────────────────────────────────────────────────────────────────

class TdsSectionSerializer(TenantFKMixin, serializers.ModelSerializer):
    payable_ledger_name = serializers.CharField(source='payable_ledger.name', read_only=True, default=None)

    class Meta:
        model = TdsSection
        fields = ('id', 'code', 'nature', 'description', 'rate_company', 'rate_individual', 'rate_no_pan',
                  'threshold_single', 'threshold_annual', 'payable_ledger', 'payable_ledger_name', 'is_active')


class TdsSectionViewSet(TenantViewSet):
    queryset = TdsSection.objects.all()
    serializer_class = TdsSectionSerializer
    write_cap = 'tax.manage'

    def get_queryset(self):
        tds.ensure_tcs_ledger(self.request.tenant)
        tds.ensure_sections(self.request.tenant)
        return TdsSection.objects.filter(tenant=self.request.tenant).select_related('payable_ledger')

    def perform_destroy(self, instance):
        _require(self.request, 'tax.manage')
        if instance.entries.exists():
            raise ValidationError({'detail': 'This section has deductions recorded. Switch it off instead.'})
        instance.delete()


class TdsView(APIView):
    """GET /finance/tds/<what>/  what = compute | pending | entries | challans | return | certificate | untracked ; POST challans"""
    permission_classes = FINANCE_PERMISSIONS

    def get(self, request, what):
        p = request.query_params
        nature = (p.get('nature') or 'TDS').upper()
        if what == 'compute':
            party = _ledger(request, p.get('party'), 'party')
            section = TdsSection.objects.filter(tenant=request.tenant, id=p.get('section')).first() or (party.tds_section if party else None)
            if not party or not section:
                return Response({'applicable': False, 'reason': 'Choose the party and TDS section.'})
            return Response({**tds.compute(request.tenant, party, section, _dec(p.get('amount')),
                                           _parse_date(p.get('date'), timezone.localdate()), p.get('voucher') or None),
                             'section': str(section.id), 'section_code': section.code})
        if what == 'pending':
            return Response(tds.pending_by_month(request.tenant, nature))
        if what == 'entries':
            qs = TdsEntry.objects.filter(tenant=request.tenant, nature=nature).select_related('section', 'party', 'voucher', 'challan')
            if p.get('from'):
                qs = qs.filter(deducted_on__gte=_parse_date(p['from'], None))
            if p.get('to'):
                qs = qs.filter(deducted_on__lte=_parse_date(p['to'], None))
            if p.get('party'):
                qs = qs.filter(party_id=p['party'])
            return Response([{'id': str(e.id), 'date': e.deducted_on, 'section': e.section.code, 'party': e.party.name,
                              'party_id': str(e.party_id), 'pan': e.pan, 'base_amount': e.base_amount, 'rate': e.rate,
                              'amount': e.amount, 'voucher_id': str(e.voucher_id), 'voucher_number': e.voucher.voucher_number,
                              'challan': e.challan.challan_number if e.challan else None, 'deposited': bool(e.challan_id),
                              'is_cancelled': e.is_cancelled} for e in qs[:1000]])
        if what == 'challans':
            return Response([{'id': str(c.id), 'nature': c.nature, 'month': c.period_month, 'tax': c.tax_amount, 'interest': c.interest,
                              'late_fee': c.late_fee, 'total': c.total, 'challan_number': c.challan_number, 'bsr_code': c.bsr_code,
                              'deposit_date': c.deposit_date, 'entries': c.entries.count(),
                              'voucher_id': str(c.payment_voucher_id) if c.payment_voucher_id else None,
                              'voucher_number': c.payment_voucher.voucher_number if c.payment_voucher else None}
                             for c in TdsChallan.objects.filter(tenant=request.tenant, nature=nature).select_related('payment_voucher')])
        if what in ('return', 'certificate'):
            fy_year = int(p.get('fy') or (timezone.localdate().year if timezone.localdate().month >= 4 else timezone.localdate().year - 1))
            quarter = int(p.get('quarter') or 1)
            if what == 'certificate':
                party = _ledger(request, p.get('party'), 'party')
                return Response(tds.certificate_data(request.tenant, party, nature, fy_year, quarter))
            data = tds.quarterly_return(request.tenant, nature, fy_year, quarter)
            if p.get('format') == 'xlsx':
                return self._xlsx(data)
            return Response(data)
        if what == 'untracked':
            from .services import fy_start_for
            return Response([{'voucher_id': str(e.voucher_id), 'voucher_number': e.voucher.voucher_number, 'date': e.entry_date,
                              'ledger': e.ledger.name, 'amount': e.credit}
                             for e in tds.untracked_lines(request.tenant, fy_start_for(timezone.localdate()))])
        raise ValidationError({'detail': 'Unknown TDS report.'})

    def _xlsx(self, data):
        from io import BytesIO
        from openpyxl import Workbook
        from openpyxl.styles import Font, PatternFill
        wb = Workbook()
        ws = wb.active
        ws.title = f'{data["form"]} {data["quarter"]}'
        cols = ['Deductee code', 'PAN', 'Name', 'Section', 'Date of payment/credit', 'Amount paid/credited', 'Rate %',
                'Tax deducted', 'Date of deduction', 'Challan BSR code', 'Challan date', 'Challan serial no', 'Voucher']
        ws.append(cols)
        for c in ws[1]:
            c.font = Font(bold=True, color='FFFFFF')
            c.fill = PatternFill('solid', fgColor='122C41')
        for r in data['rows']:
            ws.append([r['deductee_code'], r['pan'], r['name'], r['section'], r['date_of_payment'], float(r['amount_paid']),
                       float(r['rate']), float(r['tax_deducted']), r['date_of_deduction'], r['challan_bsr'], r['challan_date'],
                       r['challan_serial'], r['voucher_number']])
        for col in ws.columns:
            ws.column_dimensions[col[0].column_letter].width = 18
        buf = BytesIO()
        wb.save(buf)
        resp = HttpResponse(buf.getvalue(), content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')
        resp['Content-Disposition'] = f'attachment; filename="{data["form"]}-{data["quarter"]}.xlsx"'
        return resp

    def post(self, request, what):
        _require(request, 'tax.manage')
        if what == 'backfill':
            return Response(tds.backfill(request.tenant))
        if what != 'challans':
            raise ValidationError({'detail': 'Unknown action.'})
        d = request.data
        challan = tds.create_challan(
            request.tenant, request.user, (d.get('nature') or 'TDS').upper(), _month(d.get('month')),
            _parse_date(d.get('deposit_date'), timezone.localdate()), d.get('challan_number', ''), d.get('bsr_code', ''),
            _dec(d.get('late_fee')), _ledger(request, d.get('bank_ledger'), 'bank'), _ledger(request, d.get('interest_ledger'), 'interest ledger'),
            d.get('entry_ids') or None)
        return Response({'id': str(challan.id), 'total': challan.total, 'interest': challan.interest,
                         'voucher_id': str(challan.payment_voucher_id) if challan.payment_voucher_id else None},
                        status=status.HTTP_201_CREATED)


# ─────────────────────────────────────────────────────────────────────────────
# GST
# ─────────────────────────────────────────────────────────────────────────────

def _gstin_key(tenant, gstin):
    """Saved returns and 2B uploads keep '' for the head-office GSTIN."""
    home = (gst._settings(tenant).company_gstin or '').upper()
    return '' if not gstin or gstin.upper() == home else gstin.upper()


class GstReturnView(APIView):
    """GET /finance/gst/<GSTR1|GSTR3B>/?period=YYYY-MM[&download=1] ; POST … saves a snapshot"""
    permission_classes = FINANCE_PERMISSIONS

    def get(self, request, kind):
        _require(request, 'reports.view')
        period = _month(request.query_params.get('period'))
        kind = kind.upper()
        gstin = request.query_params.get('gstin') or None
        data = gst.gstr1(request.tenant, period, gstin) if kind == 'GSTR1' else gst.gstr3b(request.tenant, period, gstin)
        if request.query_params.get('download'):
            return _json_download(data['payload'], f'{kind}_{data["summary"].get("gstin") or ""}_{period:%m%Y}.json')
        key = _gstin_key(request.tenant, data['summary'].get('gstin'))
        saved = GstReturn.objects.filter(tenant=request.tenant, return_type=kind, period=period, gstin=key).first()
        data['gstins'] = gst.gstins(request.tenant)
        data['saved'] = {'id': str(saved.id), 'is_filed': saved.is_filed, 'arn': saved.arn, 'filed_on': saved.filed_on,
                         'generated_at': saved.generated_at} if saved else None
        return Response(data)

    def post(self, request, kind):
        _require(request, 'tax.manage')
        obj, _ = gst.save_return(request.tenant, request.user, kind.upper(), _month(request.data.get('period')),
                                 request.data.get('gstin') or None)
        d = request.data
        if 'is_filed' in d:
            obj.is_filed = bool(d['is_filed'])
            obj.arn = (d.get('arn') or '')[:30]
            obj.filed_on = _parse_date(d.get('filed_on'), timezone.localdate()) if obj.is_filed else None
            obj.save(update_fields=['is_filed', 'arn', 'filed_on'])
        return Response({'id': str(obj.id), 'is_filed': obj.is_filed, 'arn': obj.arn, 'filed_on': obj.filed_on})


class GstReturnListView(APIView):
    permission_classes = FINANCE_PERMISSIONS

    def get(self, request):
        return Response([{'id': str(r.id), 'return_type': r.return_type, 'period': r.period, 'is_filed': r.is_filed, 'arn': r.arn, 'gstin': r.gstin,
                          'filed_on': r.filed_on, 'summary': r.summary, 'generated_at': r.generated_at}
                         for r in GstReturn.objects.filter(tenant=request.tenant)[:48]])


class Gstr2bView(APIView):
    permission_classes = FINANCE_PERMISSIONS
    parser_classes = [MultiPartParser, FormParser, JSONParser]

    def get(self, request):
        p = request.query_params
        uploads = Gstr2bUpload.objects.filter(tenant=request.tenant, gstin=_gstin_key(request.tenant, p.get('gstin')))
        upload = uploads.filter(period=_month(p['period'])).first() if p.get('period') else uploads.first()
        return Response({'uploads': [{'id': str(u.id), 'period': u.period, 'file_name': u.file_name, 'uploaded_at': u.uploaded_at}
                                     for u in uploads[:24]], 'gstins': gst.gstins(request.tenant),
                         'report': gst.report_2b(upload) if upload else None})

    def post(self, request):
        _require(request, 'tax.manage')
        if request.data.get('rematch'):
            upload = Gstr2bUpload.objects.filter(tenant=request.tenant, id=request.data['rematch']).first()
            if not upload:
                raise ValidationError({'detail': 'Upload not found.'})
            return Response(gst.report_2b(gst.match_2b(upload)))
        if not request.FILES.get('file'):
            raise ValidationError({'detail': 'Choose the GSTR-2B file (JSON or Excel from the GST portal).'})
        upload = gst.import_2b(request.tenant, request.user, _month(request.data.get('period')), request.FILES['file'],
                               request.data.get('gstin') or None)
        return Response(gst.report_2b(upload), status=status.HTTP_201_CREATED)


class GstInvoicesView(APIView):
    """Sales documents of a month with their e-invoice / e-way bill status."""
    permission_classes = FINANCE_PERMISSIONS

    def get(self, request):
        start, end = gst.month_bounds(_month(request.query_params.get('period')))
        # Debit notes only when one was e-invoiced before this was blocked, so its IRN can still be seen and cancelled.
        types = Q(voucher_type__in=list(gst.EINVOICE_DOC_TYPES)) | Q(voucher_type='DEBIT_NOTE', einvoice__isnull=False)
        qs = (Voucher.objects.filter(types, tenant=request.tenant,
                                     status=VoucherStatus.POSTED, reversal_of__isnull=True, voucher_date__gte=start, voucher_date__lte=end)
              .select_related('party_ledger').order_by('voucher_date'))
        ein = {e.voucher_id: e for e in EInvoice.objects.filter(voucher__in=qs)}
        ewb = {e.voucher_id: e for e in EwayBill.objects.filter(voucher__in=qs)}
        return Response([{'id': str(v.id), 'voucher_number': v.voucher_number, 'voucher_type': v.voucher_type, 'date': v.voucher_date,
                          'number': v.reference_number or v.voucher_number, 'party': v.party_ledger.name if v.party_ledger else '',
                          'gstin': v.party_ledger.gstin if v.party_ledger else '', 'amount': v.amount,
                          'irn': ein[v.id].irn if v.id in ein else '', 'ewb_number': ewb[v.id].ewb_number if v.id in ewb else ''}
                         for v in qs])


class EDocView(APIView):
    """GET/POST /finance/gst/<einvoice|ewaybill>/<voucher_id>/"""
    permission_classes = FINANCE_PERMISSIONS

    def _voucher(self, request, pk):
        v = Voucher.objects.filter(tenant=request.tenant, pk=pk, status=VoucherStatus.POSTED).select_related('party_ledger').first()
        if not v:
            raise ValidationError({'detail': 'Posted voucher not found.'})
        return v

    def get(self, request, kind, pk):
        v = self._voucher(request, pk)
        if kind == 'einvoice':
            payload, errors = gst.einvoice_json(v)
            saved = EInvoice.objects.filter(voucher=v).first()
            if request.query_params.get('download'):
                if not gst.einvoiceable(v):
                    raise ValidationError({'detail': errors[0]})
                return _json_download([payload], f'einvoice_{payload["DocDtls"]["No"].replace("/", "-")}.json')
            return Response({'payload': payload, 'errors': errors,
                             'saved': {'irn': saved.irn, 'ack_number': saved.ack_number, 'ack_date': saved.ack_date,
                                       'signed_qr': saved.signed_qr, 'is_cancelled': saved.is_cancelled} if saved else None})
        saved = EwayBill.objects.filter(voucher=v).first()
        transport = {k: request.query_params.get(k) or (getattr(saved, k) if saved else '') for k in
                     ('transport_mode', 'distance_km', 'transporter_id', 'transporter_name', 'vehicle_number')}
        payload, errors = gst.ewaybill_json(v, transport)
        if request.query_params.get('download'):
            return _json_download(payload, f'ewaybill_{v.voucher_number.replace("/", "-")}.json')
        return Response({'payload': payload, 'errors': errors, 'transport': transport,
                         'saved': {'ewb_number': saved.ewb_number, 'ewb_date': saved.ewb_date, 'valid_upto': saved.valid_upto} if saved else None})

    def post(self, request, kind, pk):
        _require(request, 'tax.manage')
        v = self._voucher(request, pk)
        from .gsp import _not_erp
        _not_erp(v)                      # ERP invoices: IRN / e-way bill belong to Logistics
        d = request.data
        from .services import audit
        if kind == 'einvoice':
            payload, errors = gst.einvoice_json(v)
            if gst.einvoiceable(v):
                obj, _ = EInvoice.objects.get_or_create(tenant=request.tenant, voucher=v, defaults={'created_by': request.user})
                obj.payload = payload
            else:                        # an old debit-note e-invoice: its IRN can still be recorded as cancelled
                obj = EInvoice.objects.filter(voucher=v).first()
                if not obj:
                    raise ValidationError({'detail': errors[0]})
            for f in ('irn', 'ack_number', 'signed_qr'):
                if f in d:
                    setattr(obj, f, (d.get(f) or '').strip())
            if d.get('ack_date'):
                obj.ack_date = d['ack_date']
            obj.is_cancelled = bool(d.get('is_cancelled', obj.is_cancelled))
            obj.save()
            audit(request.tenant, request.user, 'UPDATE', 'EInvoice', v.id, v.voucher_number, irn=obj.irn[:20])
            return Response({'irn': obj.irn, 'ack_number': obj.ack_number})
        obj, _ = EwayBill.objects.get_or_create(tenant=request.tenant, voucher=v, defaults={'created_by': request.user})
        for f in ('transport_mode', 'transporter_id', 'transporter_name', 'vehicle_number', 'ewb_number'):
            if f in d:
                setattr(obj, f, (str(d.get(f) or '')).strip())
        if 'distance_km' in d:
            obj.distance_km = int(d.get('distance_km') or 0)
        for f in ('ewb_date', 'valid_upto'):
            if d.get(f):
                setattr(obj, f, d[f])
        obj.payload, _ = gst.ewaybill_json(v, {k: getattr(obj, k) for k in ('transport_mode', 'distance_km', 'transporter_id', 'transporter_name', 'vehicle_number')})
        obj.save()
        audit(request.tenant, request.user, 'UPDATE', 'EwayBill', v.id, v.voucher_number, ewb=obj.ewb_number)
        return Response({'ewb_number': obj.ewb_number})


# ─────────────────────────────────────────────────────────────────────────────
# Statutory statements
# ─────────────────────────────────────────────────────────────────────────────

class CashFlowView(APIView):
    permission_classes = FINANCE_PERMISSIONS

    def get(self, request):
        _require(request, 'reports.view')
        from .views import _date_range
        f, t = _date_range(request)
        return Response(statements.cash_flow(request.tenant, f, t))


class ScheduleIIIView(APIView):
    permission_classes = FINANCE_PERMISSIONS

    def get(self, request):
        _require(request, 'reports.view')
        return Response(statements.schedule3(request.tenant, _parse_date(request.query_params.get('as_of'), timezone.localdate())))

    def post(self, request):
        """{ledger | group, head} — re-map a line (blank head = automatic)."""
        _require(request, 'settings.manage')
        from .models import AccountGroup
        head = (request.data.get('head') or '').strip()
        valid = {h['key'] for h in statements.schedule3(request.tenant, timezone.localdate())['heads']}
        if head and head not in valid:
            raise ValidationError({'detail': 'Unknown Schedule III line.'})
        if request.data.get('ledger'):
            Ledger.objects.filter(tenant=request.tenant, id=request.data['ledger']).update(schedule3_head=head)
        elif request.data.get('group'):
            AccountGroup.objects.filter(tenant=request.tenant, id=request.data['group']).update(schedule3_head=head)
        else:
            raise ValidationError({'detail': 'Say which ledger or group to move.'})
        return Response({'ok': True})


# ─────────────────────────────────────────────────────────────────────────────
# Foreign currency
# ─────────────────────────────────────────────────────────────────────────────

class CurrencySerializer(serializers.ModelSerializer):
    latest_rate = serializers.SerializerMethodField()

    class Meta:
        model = Currency
        fields = ('id', 'code', 'name', 'symbol', 'decimals', 'is_base', 'is_active', 'latest_rate')
        read_only_fields = ('is_base',)

    def get_latest_rate(self, obj):
        r = obj.rates.first()
        return {'rate': r.rate, 'date': r.rate_date} if r else None


class CurrencyViewSet(TenantViewSet):
    queryset = Currency.objects.all()
    serializer_class = CurrencySerializer
    write_cap = 'masters.manage'

    def get_queryset(self):
        forex.ensure_currencies(self.request.tenant)
        return Currency.objects.filter(tenant=self.request.tenant).prefetch_related('rates')

    @action(detail=True, methods=['get', 'post'])
    def rates(self, request, pk=None):
        cur = self.get_object()
        if request.method == 'POST':
            _require(request, 'masters.manage')
            if cur.is_base:
                raise ValidationError({'detail': 'The rupee is the base currency; it has no rate.'})
            d = _parse_date(request.data.get('rate_date'), timezone.localdate())
            rate = _dec(request.data.get('rate'), 'rate')
            if rate <= 0:
                raise ValidationError({'detail': 'Rate must be above zero.'})
            ExchangeRate.objects.update_or_create(tenant=request.tenant, currency=cur, rate_date=d, defaults={'rate': rate})
        return Response([{'date': r.rate_date, 'rate': r.rate} for r in cur.rates.all()[:120]])


class ForexView(APIView):
    """GET /finance/forex/revaluation/?as_of= ; POST /finance/forex/revalue/ {as_of, rates} ; GET /finance/forex/settlement/"""
    permission_classes = FINANCE_PERMISSIONS

    def get(self, request, what):
        p = request.query_params
        if what == 'revaluation':
            rates = json.loads(p['rates']) if p.get('rates') else None
            return Response(forex.revaluation_preview(request.tenant, _parse_date(p.get('as_of'), timezone.localdate()), rates))
        if what == 'settlement':
            party = _ledger(request, p.get('party'), 'party')
            r = forex.settlement_gain(party, p.get('bill', ''), _dec(p.get('fc_amount')), _dec(p.get('rate'), 'rate'))
            return Response(r or {'detail': 'This bill has no foreign-currency amount.'})
        if what == 'rate':
            cur = Currency.objects.filter(tenant=request.tenant, id=p.get('currency')).first()
            if not cur:
                raise ValidationError({'detail': 'Currency not found.'})
            rate, on = forex.rate_on(cur, _parse_date(p.get('date'), timezone.localdate()))
            return Response({'rate': rate, 'date': on})
        raise ValidationError({'detail': 'Unknown request.'})

    def post(self, request, what):
        if what != 'revalue':
            raise ValidationError({'detail': 'Unknown request.'})
        _require(request, 'voucher.approve')
        v, pv = forex.revalue(request.tenant, _parse_date(request.data.get('as_of'), timezone.localdate()), request.user,
                              request.data.get('rates') or None)
        return Response({'voucher_id': str(v.id), 'voucher_number': v.voucher_number, 'net_gain': pv['net_gain']})


# ─────────────────────────────────────────────────────────────────────────────
# Import & backups
# ─────────────────────────────────────────────────────────────────────────────

class ImportView(APIView):
    permission_classes = FINANCE_PERMISSIONS
    parser_classes = [MultiPartParser, FormParser, JSONParser]

    def _row(self, j):
        return {'id': str(j.id), 'source': j.source, 'source_label': j.get_source_display(), 'file_name': j.file_name, 'status': j.status,
                'summary': j.summary, 'problems': j.problems, 'created_at': j.created_at, 'completed_at': j.completed_at}

    def get(self, request):
        kind = request.query_params.get('template')
        if kind in ('ledgers', 'vouchers'):
            resp = HttpResponse(importer.template(kind), content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')
            resp['Content-Disposition'] = f'attachment; filename="ApoCorp_{kind}_template.xlsx"'
            return resp
        return Response([self._row(j) for j in ImportJob.objects.filter(tenant=request.tenant)[:20]])

    def post(self, request):
        _require(request, 'data.import')
        if request.data.get('commit'):
            job = ImportJob.objects.filter(tenant=request.tenant, id=request.data['commit'], status='PREVIEW').first()
            if not job:
                raise ValidationError({'detail': 'This import was already committed or does not exist.'})
            return Response(self._row(importer.commit(job, request.user)))
        f = request.FILES.get('file')
        source = request.data.get('source')
        if not f or source not in dict(ImportJob.SOURCES):
            raise ValidationError({'detail': 'Choose what you are importing and the file.'})
        job = ImportJob.objects.create(tenant=request.tenant, source=source, file=f, file_name=f.name[:200], created_by=request.user)
        try:
            importer.preview(job)
        except Exception as exc:
            job.status, job.problems = 'FAILED', [f'Could not read the file: {exc}']
            job.save(update_fields=['status', 'problems'])
        return Response(self._row(job), status=status.HTTP_201_CREATED)


def _require_backup(request):
    """
    ERP: the database holds every company and every module, so a backup is the whole ERP.
    Only the platform administrator (a superuser) may take or download one.
    """
    _require(request, 'data.backup')
    if not request.user.is_superuser:
        raise PermissionDenied('Backups contain the whole ERP database, so only the system administrator can take or '
                               'download them. Ask your ERP administrator.')


class BackupView(APIView):
    permission_classes = FINANCE_PERMISSIONS

    def get(self, request):
        _require_backup(request)
        name = request.query_params.get('download')
        if name:
            path = backup.path_for(name)
            if not path:
                raise ValidationError({'detail': 'Backup not found.'})
            return FileResponse(open(path, 'rb'), as_attachment=True, filename=path.name)
        from django.db import connection
        return Response({'engine': connection.vendor, 'folder': str(backup.backup_dir()), 'keep': backup.KEEP,
                         'backups': backup.list_backups()})

    def post(self, request):
        _require_backup(request)
        path = backup.create_backup('manual')
        from .services import audit
        audit(request.tenant, request.user, 'BACKUP', 'Backup', path.name, path.name)
        return Response({'name': path.name, 'size': path.stat().st_size}, status=status.HTTP_201_CREATED)
