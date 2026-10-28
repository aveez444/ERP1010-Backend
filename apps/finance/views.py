# apps/finance/views.py

from datetime import date

from django.db.models import Count, Q
from django.http import HttpResponse
from django.utils import timezone
from rest_framework import status
from rest_framework.decorators import action
from rest_framework.exceptions import PermissionDenied, ValidationError
from rest_framework.parsers import FormParser, JSONParser, MultiPartParser
from rest_framework.permissions import BasePermission, IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView
from rest_framework.viewsets import ModelViewSet, ReadOnlyModelViewSet

from apps.accounts.models import TenantUser
from core.mixins import ModelPermissionMixin
from core.viewsets import TenantModelViewSet

from . import access, insights, reports, services
from .dimensions import scope_from_request
from .models import (
    AccountGroup, AccountingPeriod, ApprovalRule, CostCentre, FinanceAuditLog, FinancialYear,
    Ledger, LedgerKind, Voucher, VoucherStatus,
)
from .serializers import (
    AccountGroupSerializer, AccountingPeriodSerializer, ApprovalRuleSerializer, CostCentreSerializer,
    FinanceAuditLogSerializer, FinanceSettingsSerializer, FinancialYearSerializer, LedgerLookupSerializer,
    LedgerSerializer, VoucherListSerializer, VoucherSerializer,
)


# ─────────────────────────────────────────────────────────────────────────────
# Shared helpers
# ─────────────────────────────────────────────────────────────────────────────

class IsTenantMember(BasePermission):
    """The X-Tenant-ID header must belong to a company this user is an active member of."""
    message = 'You are not a member of this company.'

    def has_permission(self, request, view):
        tenant = getattr(request, 'tenant', None)
        if not (tenant and request.user and request.user.is_authenticated):
            return False
        from .models_p3 import ApiKey
        if isinstance(request.auth, ApiKey):          # a program using this company's API key
            return request.auth.tenant_id == tenant.id
        return TenantUser.objects.filter(user=request.user, tenant=tenant, is_active=True).exists()


FINANCE_PERMISSIONS = [IsAuthenticated, IsTenantMember]


def _get_tenant_user(request):
    return TenantUser.objects.filter(user=request.user, tenant=request.tenant).first()


def _require(request, cap):
    """Role capability check (see access.py)."""
    access.require(request, cap)


def _require_manager(request):
    tu = _get_tenant_user(request)
    if not tu or tu.role != 'manager':
        raise PermissionDenied('Only managers can perform this action.')


def _parse_date(value, default):
    if not value:
        return default
    try:
        return date.fromisoformat(value)
    except ValueError:
        raise ValidationError({'detail': f'"{value}" is not a valid date. Use YYYY-MM-DD.'})


def _date_range(request):
    today = timezone.localdate()
    fy = services.get_financial_year(request.tenant, today, required=False)
    default_from = fy.start_date if fy else services.fy_start_for(today)
    from_date = _parse_date(request.query_params.get('from_date'), default_from)
    to_date = _parse_date(request.query_params.get('to_date'), today)
    if from_date > to_date:
        raise ValidationError({'detail': 'From date must be on or before To date.'})
    return from_date, to_date


# ─────────────────────────────────────────────────────────────────────────────
# Setup & settings
# ─────────────────────────────────────────────────────────────────────────────

class FinanceSetupView(APIView):
    """
    GET  /finance/setup/  → {is_initialized, settings}
    POST /finance/setup/  → seeds groups, system ledgers, financial year, approval rules (manager only)
    """
    permission_classes = FINANCE_PERMISSIONS

    def get(self, request):
        settings = services.get_settings(request.tenant)
        return Response(FinanceSettingsSerializer(settings, context={'request': request}).data)

    def post(self, request):
        _require(request, 'settings.manage')
        books_beginning = _parse_date(request.data.get('books_beginning'), None)
        settings = services.initialize_finance(
            request.tenant, request.user,
            company_state=request.data.get('company_state', ''),
            company_gstin=request.data.get('company_gstin', ''),
            books_beginning=books_beginning,
        )
        from .erp_link import after_setup
        after_setup(request.tenant, request.user)      # ERP: ledgers for every customer / vendor, then waiting documents
        return Response(FinanceSettingsSerializer(settings, context={'request': request}).data, status=status.HTTP_201_CREATED)


class FinanceSettingsView(APIView):
    permission_classes = FINANCE_PERMISSIONS

    def get(self, request):
        return Response(FinanceSettingsSerializer(services.get_settings(request.tenant), context={'request': request}).data)

    def patch(self, request):
        _require(request, 'settings.manage')
        settings = services.get_settings(request.tenant)
        serializer = FinanceSettingsSerializer(settings, data=request.data, partial=True, context={'request': request})
        serializer.is_valid(raise_exception=True)
        serializer.save()
        services.audit(request.tenant, request.user, 'UPDATE', 'FinanceSettings', request.tenant.id, 'Finance settings',
                       fields=sorted(request.data.keys()))
        return Response(serializer.data)


class FinancialYearViewSet(ModelPermissionMixin, TenantModelViewSet):
    serializer_class = FinancialYearSerializer
    permission_classes = FINANCE_PERMISSIONS
    http_method_names = ['get', 'post', 'head', 'options']

    def get_queryset(self):
        return FinancialYear.objects.filter(tenant=self.request.tenant).prefetch_related('periods')

    def create(self, request, *args, **kwargs):
        _require(request, 'periods.close')
        return super().create(request, *args, **kwargs)

    @action(detail=True, methods=['post'])
    def close(self, request, pk=None):
        _require(request, 'periods.close')
        fy = services.close_financial_year(self.get_object(), request.user)
        return Response(FinancialYearSerializer(fy, context={'request': request}).data)

    @action(detail=True, methods=['post'])
    def reopen(self, request, pk=None):
        _require(request, 'periods.close')
        fy = services.reopen_financial_year(self.get_object(), request.user)
        return Response(FinancialYearSerializer(fy, context={'request': request}).data)


class AccountingPeriodViewSet(ModelPermissionMixin, ReadOnlyModelViewSet):
    serializer_class = AccountingPeriodSerializer
    permission_classes = FINANCE_PERMISSIONS

    def get_queryset(self):
        return AccountingPeriod.objects.filter(financial_year__tenant=self.request.tenant).select_related('financial_year')

    @action(detail=True, methods=['post'])
    def close(self, request, pk=None):
        _require(request, 'periods.close')
        return Response(AccountingPeriodSerializer(services.close_period(self.get_object(), request.user)).data)

    @action(detail=True, methods=['post'])
    def reopen(self, request, pk=None):
        _require(request, 'periods.close')
        return Response(AccountingPeriodSerializer(services.reopen_period(self.get_object(), request.user)).data)


class ApprovalRuleViewSet(ModelPermissionMixin, TenantModelViewSet):
    serializer_class = ApprovalRuleSerializer
    permission_classes = FINANCE_PERMISSIONS
    http_method_names = ['get', 'patch', 'head', 'options']
    pagination_class = None

    def get_queryset(self):
        return ApprovalRule.objects.filter(tenant=self.request.tenant)

    def perform_update(self, serializer):
        _require(self.request, 'settings.manage')
        rule = serializer.save()
        services.audit(self.request.tenant, self.request.user, 'UPDATE', 'ApprovalRule', rule.id, rule.voucher_type,
                       min_amount=str(rule.min_amount), is_active=rule.is_active)


# ─────────────────────────────────────────────────────────────────────────────
# Chart of accounts
# ─────────────────────────────────────────────────────────────────────────────

class AccountGroupViewSet(ModelPermissionMixin, TenantModelViewSet):
    serializer_class = AccountGroupSerializer
    permission_classes = FINANCE_PERMISSIONS
    pagination_class = None

    def get_queryset(self):
        # ledger_n: ledger count per group in the same query (the serializer used to count per row)
        return (AccountGroup.objects.filter(tenant=self.request.tenant).select_related('parent')
                .annotate(ledger_n=Count('ledgers', distinct=True))
                .order_by(*AccountGroup._meta.ordering))   # annotate() drops Meta.ordering; keep the usual order

    def perform_create(self, serializer):
        _require(self.request, 'masters.manage')
        super().perform_create(serializer)

    def perform_update(self, serializer):
        _require(self.request, 'masters.manage')
        serializer.save()

    def perform_destroy(self, instance):
        _require(self.request, 'masters.manage')
        if instance.is_reserved:
            raise ValidationError({'detail': f'"{instance.name}" is a reserved group and cannot be deleted.'})
        if instance.children.exists() or instance.ledgers.exists():
            raise ValidationError({'detail': f'"{instance.name}" still has groups or ledgers under it. Move or delete them first.'})
        services.audit(self.request.tenant, self.request.user, 'DELETE', 'AccountGroup', instance.id, instance.name)
        instance.delete()


class LedgerViewSet(ModelPermissionMixin, TenantModelViewSet):
    """
    Filters: ?search= ?group=<id> ?kind=BANK,CASH ?nature= ?is_active=true ?with_balance=1
    """
    serializer_class = LedgerSerializer
    permission_classes = FINANCE_PERMISSIONS

    def get_queryset(self):
        qs = Ledger.objects.filter(tenant=self.request.tenant).select_related('group', 'created_by')
        params = self.request.query_params
        if params.get('search'):
            s = params['search']
            qs = qs.filter(Q(name__icontains=s) | Q(alias__icontains=s) | Q(code__icontains=s) | Q(gstin__icontains=s))
        if params.get('group'):
            qs = qs.filter(group_id=params['group'])
        if params.get('kind'):
            qs = qs.filter(kind__in=[k.strip().upper() for k in params['kind'].split(',')])
        if params.get('nature'):
            qs = qs.filter(nature=params['nature'].upper())
        if params.get('is_active') in ('true', 'false'):
            qs = qs.filter(is_active=params['is_active'] == 'true')
        return qs.order_by('name')

    def get_serializer_context(self):
        ctx = super().get_serializer_context()
        ctx['detail'] = self.action == 'retrieve'
        if self.request.query_params.get('with_balance') or self.action == 'retrieve':
            today = timezone.localdate()
            ctx['balances'] = services.compute_balances(self.request.tenant, today, today)
        return ctx

    def perform_create(self, serializer):
        _require(self.request, 'masters.manage')
        services.require_initialized(self.request.tenant)
        ledger = serializer.save(tenant=self.request.tenant)
        services.audit(self.request.tenant, self.request.user, 'CREATE', 'Ledger', ledger.id, ledger.name)
        from .webhooks import emit
        emit(self.request.tenant, 'ledger.created', ledger=ledger)

    WATCHED_FIELDS = ('name', 'gstin', 'pan', 'bank_name', 'account_number', 'ifsc', 'branch', 'phone', 'email',
                      'credit_limit', 'is_msme', 'tds_section_id', 'opening_balance', 'group_id')

    def perform_update(self, serializer):
        _require(self.request, 'masters.manage')
        before = {f: getattr(serializer.instance, f) for f in self.WATCHED_FIELDS}
        ledger = serializer.save()
        changed = [f.removesuffix('_id') for f in self.WATCHED_FIELDS if getattr(ledger, f) != before[f]]
        services.audit(self.request.tenant, self.request.user, 'UPDATE', 'Ledger', ledger.id, ledger.name,
                       fields=sorted(self.request.data.keys()), changed=changed,
                       **({'from': {f.removesuffix('_id'): str(before[f]) for f in self.WATCHED_FIELDS
                                    if f in ('account_number', 'ifsc', 'gstin', 'pan') and getattr(ledger, f) != before[f]}}))
        if changed:
            from .webhooks import emit
            emit(self.request.tenant, 'ledger.updated', ledger=ledger, changed=changed)

    def perform_destroy(self, instance):
        _require(self.request, 'masters.manage')
        if instance.is_system:
            raise ValidationError({'detail': f'"{instance.name}" is a system ledger and cannot be deleted.'})
        if instance.entries.exists() or instance.voucher_lines.exists():
            raise ValidationError({'detail': f'"{instance.name}" is used in vouchers. Mark it inactive instead.'})
        services.audit(self.request.tenant, self.request.user, 'DELETE', 'Ledger', instance.id, instance.name)
        instance.delete()

    @action(detail=False, methods=['get'])
    def lookup(self, request):
        """GET /finance/ledgers/lookup/ — every active ledger with today's balance, unpaginated, for pickers."""
        qs = self.get_queryset()
        if not request.query_params.get('include_inactive'):
            qs = qs.filter(is_active=True)
        today = timezone.localdate()
        balances = services.compute_balances(request.tenant, today, today, list(qs))
        return Response(LedgerLookupSerializer(qs, many=True, context={'balances': balances}).data)

    @action(detail=True, methods=['get'])
    def statement(self, request, pk=None):
        from_date, to_date = _date_range(request)
        return Response(reports.ledger_statement(self.get_object(), from_date, to_date))

    @action(detail=True, methods=['get'])
    def bills(self, request, pk=None):
        """GET /finance/ledgers/{id}/bills/ — pending bills for the bill-wise panel."""
        ledger = self.get_object()
        bills = services.bill_outstanding(request.tenant, ledger)
        rows = [{'bill_reference': ref, **info, 'side': 'DR' if info['pending'] > 0 else 'CR',
                 'pending_abs': abs(info['pending'])} for ref, info in bills.items()]
        rows.sort(key=lambda r: (r['due_date'] or r['bill_date'] or date.max))
        return Response(rows)


class CostCentreViewSet(ModelPermissionMixin, TenantModelViewSet):
    serializer_class = CostCentreSerializer
    permission_classes = FINANCE_PERMISSIONS
    pagination_class = None

    def get_queryset(self):
        return CostCentre.objects.filter(tenant=self.request.tenant).select_related('parent')

    def perform_create(self, serializer):
        _require(self.request, 'masters.manage')
        super().perform_create(serializer)

    def perform_update(self, serializer):
        _require(self.request, 'masters.manage')
        serializer.save()

    def perform_destroy(self, instance):
        _require(self.request, 'masters.manage')
        if instance.entries.exists() or instance.voucher_lines.exists():
            raise ValidationError({'detail': f'"{instance.name}" is used in vouchers. Mark it inactive instead.'})
        instance.delete()


# ─────────────────────────────────────────────────────────────────────────────
# Vouchers
# ─────────────────────────────────────────────────────────────────────────────

class VoucherViewSet(ModelPermissionMixin, TenantModelViewSet):
    """
    Filters: ?voucher_type=PAYMENT,RECEIPT ?status= ?from_date= ?to_date= ?ledger=<id> ?search= ?mine=1
    Actions: submit · approve · reject · cancel · attachment
    """
    serializer_class = VoucherSerializer
    permission_classes = FINANCE_PERMISSIONS
    parser_classes = [JSONParser, MultiPartParser, FormParser]

    def get_serializer_class(self):
        return VoucherListSerializer if self.action == 'list' else VoucherSerializer

    def create(self, request, *args, **kwargs):
        _require(request, 'voucher.create')
        return super().create(request, *args, **kwargs)

    def update(self, request, *args, **kwargs):
        _require(request, 'voucher.create')
        return super().update(request, *args, **kwargs)

    def get_queryset(self):
        qs = (Voucher.objects.filter(tenant=self.request.tenant)
              .select_related('party_ledger', 'created_by', 'approved_by', 'posted_by', 'cancelled_by',
                              'financial_year', 'reversal_of')
              .prefetch_related('lines__ledger__group', 'lines__cost_centre', 'reversals'))
        params = self.request.query_params
        if params.get('voucher_type'):
            qs = qs.filter(voucher_type__in=[t.strip().upper() for t in params['voucher_type'].split(',')])
        if params.get('status'):
            qs = qs.filter(status__in=[s.strip().upper() for s in params['status'].split(',')])
        if params.get('from_date'):
            qs = qs.filter(voucher_date__gte=_parse_date(params['from_date'], None))
        if params.get('to_date'):
            qs = qs.filter(voucher_date__lte=_parse_date(params['to_date'], None))
        if params.get('ledger'):
            qs = qs.filter(lines__ledger_id=params['ledger']).distinct()
        if params.get('mine'):
            qs = qs.filter(created_by=self.request.user)
        if params.get('search'):
            s = params['search']
            qs = qs.filter(Q(voucher_number__icontains=s) | Q(narration__icontains=s) |
                           Q(reference_number__icontains=s) | Q(party_ledger__name__icontains=s))
        return qs.order_by('-voucher_date', '-created_at')

    def perform_create(self, serializer):
        _require(self.request, 'voucher.create')
        super().perform_create(serializer)

    def perform_update(self, serializer):
        _require(self.request, 'voucher.create')
        serializer.save()

    def perform_destroy(self, instance):
        _require(self.request, 'voucher.create')
        if not instance.is_editable:
            raise ValidationError({'detail': 'Posted vouchers cannot be deleted. Cancel it instead — a reversal entry is recorded.'})
        services.audit(self.request.tenant, self.request.user, 'DELETE', 'Voucher', instance.id,
                       f'{instance.get_voucher_type_display()} draft')
        instance.delete()

    def _respond(self, voucher, code=status.HTTP_200_OK):
        voucher = self.get_queryset().get(pk=voucher.pk)
        return Response(VoucherSerializer(voucher, context={'request': self.request}).data, status=code)

    @action(detail=False, methods=['get'])
    def stats(self, request):
        qs = Voucher.objects.filter(tenant=request.tenant)
        return Response({
            'draft': qs.filter(status__in=[VoucherStatus.DRAFT, VoucherStatus.REJECTED]).count(),
            'pending_approval': qs.filter(status=VoucherStatus.PENDING_APPROVAL).count(),
            'posted': qs.filter(status=VoucherStatus.POSTED).count(),
            'cancelled': qs.filter(status=VoucherStatus.CANCELLED).count(),
        })

    @action(detail=True, methods=['post'])
    def submit(self, request, pk=None):
        """DRAFT/REJECTED → POSTED, or → PENDING_APPROVAL when an approval rule matches."""
        return self._respond(services.submit_voucher(self.get_object(), request.user))

    @action(detail=True, methods=['post'])
    def approve(self, request, pk=None):
        _require(request, 'voucher.approve')
        return self._respond(services.approve_voucher(self.get_object(), request.user))

    @action(detail=True, methods=['post'])
    def reject(self, request, pk=None):
        _require(request, 'voucher.approve')
        return self._respond(services.reject_voucher(self.get_object(), request.user, request.data.get('reason', '')))

    @action(detail=True, methods=['post'])
    def cancel(self, request, pk=None):
        _require(request, 'voucher.cancel')
        voucher, reversal = services.cancel_voucher(self.get_object(), request.user, request.data.get('reason', ''))
        return self._respond(voucher)

    @action(detail=True, methods=['post'], parser_classes=[MultiPartParser, FormParser])
    def attachment(self, request, pk=None):
        voucher = self.get_object()
        if not voucher.is_editable:
            raise ValidationError({'detail': 'Attachments can only be changed on draft or rejected vouchers.'})
        file = request.FILES.get('attachment')
        if not file:
            raise ValidationError({'detail': 'Choose a file to attach.'})
        voucher.attachment = file
        voucher.save(update_fields=['attachment', 'updated_at'])
        return self._respond(voucher)


# ─────────────────────────────────────────────────────────────────────────────
# Reports
# ─────────────────────────────────────────────────────────────────────────────

class FinanceDashboardView(APIView):
    permission_classes = FINANCE_PERMISSIONS

    def get(self, request):
        _require(request, 'reports.view')
        try:
            from . import schedules
            schedules.maybe_run(request.tenant)
        except Exception:                      # never let a schedule problem block the dashboard
            pass
        return Response(insights.command_centre(request.tenant))


class TrialBalanceView(APIView):
    permission_classes = FINANCE_PERMISSIONS

    def get(self, request):
        _require(request, 'reports.view')
        from_date, to_date = _date_range(request)
        include_zero = request.query_params.get('include_zero') in ('1', 'true')
        q, openings, label = scope_from_request(request)
        return Response({**reports.trial_balance(request.tenant, from_date, to_date, include_zero, q, openings), 'scope': label})


class ProfitLossView(APIView):
    permission_classes = FINANCE_PERMISSIONS

    def get(self, request):
        _require(request, 'reports.view')
        from_date, to_date = _date_range(request)
        q, openings, label = scope_from_request(request)
        return Response({**reports.profit_and_loss(request.tenant, from_date, to_date, q, openings), 'scope': label})


class BalanceSheetView(APIView):
    permission_classes = FINANCE_PERMISSIONS

    def get(self, request):
        _require(request, 'reports.view')
        as_of = _parse_date(request.query_params.get('as_of'), timezone.localdate())
        q, openings, label = scope_from_request(request)
        return Response({**reports.balance_sheet(request.tenant, as_of, q, openings), 'scope': label})


class OutstandingView(APIView):
    """GET /finance/reports/outstanding/?kind=receivable|payable&as_of=&ledger="""
    permission_classes = FINANCE_PERMISSIONS

    def get(self, request):
        _require(request, 'reports.view')
        kind = request.query_params.get('kind', 'receivable')
        if kind not in ('receivable', 'payable'):
            raise ValidationError({'detail': 'kind must be receivable or payable.'})
        as_of = _parse_date(request.query_params.get('as_of'), timezone.localdate())
        return Response(reports.outstanding(request.tenant, kind, as_of, request.query_params.get('ledger')))


class FinanceAuditLogViewSet(ModelPermissionMixin, ReadOnlyModelViewSet):
    serializer_class = FinanceAuditLogSerializer
    permission_classes = FINANCE_PERMISSIONS

    def get_queryset(self):
        qs = FinanceAuditLog.objects.filter(tenant=self.request.tenant).select_related('user')
        params = self.request.query_params
        if params.get('entity_id'):
            qs = qs.filter(entity_id=params['entity_id'])
        if params.get('action'):
            qs = qs.filter(action=params['action'].upper())
        return qs


class FinanceExportView(APIView):
    """
    POST /finance/reports/export/  {title, columns:[{key,label,type}], rows:[{...}]}
    → .xlsx file. Keeps finance exports independent of the custom-reports app.
    """
    permission_classes = FINANCE_PERMISSIONS

    def post(self, request):
        from io import BytesIO
        from openpyxl import Workbook
        from openpyxl.styles import Alignment, Font, PatternFill

        title = (request.data.get('title') or 'Finance Report')[:60]
        columns = request.data.get('columns') or []
        rows = request.data.get('rows') or []
        wb = Workbook()
        ws = wb.active
        ws.title = title[:31]
        ws.append([title])
        ws['A1'].font = Font(bold=True, size=13)
        if request.data.get('subtitle'):
            ws.append([request.data['subtitle']])
        ws.append([])
        ws.append([c.get('label', c.get('key')) for c in columns])
        header_row = ws.max_row
        for cell in ws[header_row]:
            cell.font = Font(bold=True, color='FFFFFF')
            cell.fill = PatternFill('solid', fgColor='122C41')
        for row in rows:
            values = []
            for c in columns:
                v = row.get(c['key'], '')
                if c.get('type') == 'amount' and v not in ('', None):
                    try:
                        v = float(v)
                    except (TypeError, ValueError):
                        pass
                values.append(v)
            ws.append(values)
            if row.get('_bold'):
                for cell in ws[ws.max_row]:
                    cell.font = Font(bold=True)
        for i, c in enumerate(columns, start=1):
            letter = ws.cell(row=header_row, column=i).column_letter
            ws.column_dimensions[letter].width = 16 if c.get('type') == 'amount' else 34
            if c.get('type') == 'amount':
                for r in range(header_row + 1, ws.max_row + 1):
                    ws.cell(row=r, column=i).number_format = '#,##,##0.00'
                    ws.cell(row=r, column=i).alignment = Alignment(horizontal='right')
        buf = BytesIO()
        wb.save(buf)
        safe = ''.join(ch if ch.isalnum() or ch in ' -_' else '_' for ch in title).strip() or 'finance'
        response = HttpResponse(buf.getvalue(),
                                content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')
        response['Content-Disposition'] = f'attachment; filename="{safe}.xlsx"'
        return response
