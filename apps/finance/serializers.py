# apps/finance/serializers.py

from django.db import transaction
from rest_framework import serializers

from .models import (
    AccountGroup, AccountingPeriod, ApprovalRule, BillType, CostCentre, FinanceAuditLog,
    FinanceSettings, FinancialYear, Ledger, LedgerKind, Nature, Side, Voucher, VoucherLine,
)
from . import services


def _user_name(user):
    if not user:
        return None
    return user.get_full_name() or user.username


# ─────────────────────────────────────────────────────────────────────────────
# Financial year / periods
# ─────────────────────────────────────────────────────────────────────────────

class AccountingPeriodSerializer(serializers.ModelSerializer):
    closed_by_name = serializers.SerializerMethodField()

    class Meta:
        model = AccountingPeriod
        fields = ('id', 'name', 'start_date', 'end_date', 'status', 'closed_by_name', 'closed_at')
        read_only_fields = fields

    def get_closed_by_name(self, obj):
        return _user_name(obj.closed_by)


class FinancialYearSerializer(serializers.ModelSerializer):
    periods        = AccountingPeriodSerializer(many=True, read_only=True)
    closed_by_name = serializers.SerializerMethodField()
    voucher_count  = serializers.SerializerMethodField()

    class Meta:
        model = FinancialYear
        fields = ('id', 'name', 'start_date', 'end_date', 'is_closed', 'closed_by_name', 'closed_at',
                  'voucher_count', 'periods')
        read_only_fields = ('id', 'name', 'end_date', 'is_closed', 'closed_by_name', 'closed_at', 'voucher_count', 'periods')

    def get_closed_by_name(self, obj):
        return _user_name(obj.closed_by)

    def get_voucher_count(self, obj):
        return obj.vouchers.filter(status='POSTED').count()

    def create(self, validated_data):
        request = self.context['request']
        return services.create_financial_year(request.tenant, validated_data['start_date'], request.user)


# ─────────────────────────────────────────────────────────────────────────────
# Chart of accounts
# ─────────────────────────────────────────────────────────────────────────────

class AccountGroupSerializer(serializers.ModelSerializer):
    parent_name   = serializers.CharField(source='parent.name', read_only=True, default=None)
    ledger_count  = serializers.SerializerMethodField()

    class Meta:
        model = AccountGroup
        fields = ('id', 'name', 'parent', 'parent_name', 'nature', 'affects_gross_profit',
                  'system_code', 'is_reserved', 'sequence', 'ledger_count')
        read_only_fields = ('system_code', 'is_reserved', 'ledger_count')

    def get_ledger_count(self, obj):
        n = getattr(obj, 'ledger_n', None)   # annotated by the list query
        return n if n is not None else obj.ledgers.count()

    def validate(self, attrs):
        instance = self.instance
        if instance and instance.is_reserved:
            raise serializers.ValidationError({'detail': f'"{instance.name}" is a reserved group and cannot be changed.'})
        parent = attrs.get('parent', getattr(instance, 'parent', None))
        if not parent:
            raise serializers.ValidationError({'parent': 'Choose the group this new group sits under.'})
        request = self.context['request']
        if parent.tenant_id != request.tenant.id:
            raise serializers.ValidationError({'parent': 'Invalid parent group.'})
        if instance and parent:
            node = parent
            while node:
                if node.pk == instance.pk:
                    raise serializers.ValidationError({'parent': 'A group cannot sit under itself.'})
                node = node.parent
        name = attrs.get('name', getattr(instance, 'name', ''))
        qs = AccountGroup.objects.filter(tenant=request.tenant, name__iexact=name.strip())
        if instance:
            qs = qs.exclude(pk=instance.pk)
        if qs.exists():
            raise serializers.ValidationError({'name': f'A group named "{name}" already exists.'})
        attrs['name'] = name.strip()
        return attrs


class LedgerSerializer(serializers.ModelSerializer):
    group_name     = serializers.CharField(source='group.name', read_only=True)
    currency_code  = serializers.CharField(source='currency.code', read_only=True, default=None)
    tds_section_code = serializers.CharField(source='tds_section.code', read_only=True, default=None)
    created_by_name = serializers.SerializerMethodField()
    balance        = serializers.SerializerMethodField()
    has_entries    = serializers.SerializerMethodField()

    class Meta:
        model = Ledger
        fields = (
            'id', 'code', 'name', 'alias', 'group', 'group_name', 'kind', 'nature',
            'opening_balance', 'opening_side', 'is_bill_wise', 'credit_days',
            'gstin', 'pan', 'state', 'contact_person', 'email', 'phone', 'address',
            'bank_name', 'account_number', 'ifsc', 'branch', 'tax_type', 'tax_rate',
            'pincode', 'currency', 'currency_code', 'tds_section', 'tds_section_code', 'deductee_type',
            'ldc_rate', 'ldc_certificate', 'ldc_valid_to', 'schedule3_head', 'credit_limit', 'is_msme',
            'cost_centre_required', 'is_system', 'is_active', 'balance', 'has_entries',
            'created_by_name', 'created_at', 'updated_at',
        )
        read_only_fields = ('code', 'kind', 'nature', 'is_system', 'balance', 'has_entries',
                            'created_by_name', 'created_at', 'updated_at')

    def get_created_by_name(self, obj):
        return _user_name(obj.created_by)

    def get_balance(self, obj):
        balances = self.context.get('balances')
        if balances is None:
            return None
        b = balances.get(obj.id)
        return str(b['closing']) if b else '0.00'

    def get_has_entries(self, obj):
        if not self.context.get('detail'):
            return None
        return obj.entries.exists()

    def validate(self, attrs):
        request = self.context['request']
        instance = self.instance
        group = attrs.get('group', getattr(instance, 'group', None))
        if group and group.tenant_id != request.tenant.id:
            raise serializers.ValidationError({'group': 'Invalid group.'})
        if instance and instance.is_system and group and group.pk != instance.group_id:
            raise serializers.ValidationError({'group': f'"{instance.name}" is a system ledger; its group cannot change.'})
        if instance and instance.is_system and 'name' in attrs and attrs['name'].strip() != instance.name:
            raise serializers.ValidationError({'name': 'System ledgers cannot be renamed.'})

        name = attrs.get('name', getattr(instance, 'name', '')).strip()
        qs = Ledger.objects.filter(tenant=request.tenant, name__iexact=name)
        if instance:
            qs = qs.exclude(pk=instance.pk)
        if qs.exists():
            raise serializers.ValidationError({'name': f'A ledger named "{name}" already exists.'})

        if group and group.nature in (Nature.INCOME, Nature.EXPENSE) and services.money(attrs.get('opening_balance', 0)) != 0:
            raise serializers.ValidationError({'opening_balance': 'Income and expense ledgers start every year at zero; they cannot have an opening balance.'})
        gstin = (attrs.get('gstin') or '').strip()
        if gstin and len(gstin) != 15:
            raise serializers.ValidationError({'gstin': 'GSTIN must be 15 characters.'})
        for f in ('currency', 'tds_section'):
            obj = attrs.get(f)
            if obj and obj.tenant_id != request.tenant.id:
                raise serializers.ValidationError({f: 'Invalid choice.'})
        pin = (attrs.get('pincode') or '').strip()
        if pin and (len(pin) != 6 or not pin.isdigit()):
            raise serializers.ValidationError({'pincode': 'PIN code must be 6 digits.'})
        return attrs

    def create(self, validated_data):
        request = self.context['request']
        validated_data['created_by'] = request.user
        return super().create(validated_data)


class LedgerLookupSerializer(serializers.ModelSerializer):
    group_name = serializers.CharField(source='group.name', read_only=True)
    currency_code = serializers.CharField(source='currency.code', read_only=True, default=None)
    balance    = serializers.SerializerMethodField()

    class Meta:
        model = Ledger
        fields = ('id', 'code', 'name', 'alias', 'group', 'group_name', 'kind', 'nature', 'is_bill_wise',
                  'credit_days', 'state', 'gstin', 'pan', 'phone', 'tax_type', 'tax_rate', 'cost_centre_required',
                  'currency', 'currency_code', 'tds_section', 'deductee_type', 'is_system', 'is_active', 'balance',
                  'credit_limit', 'is_msme')

    def get_balance(self, obj):
        b = (self.context.get('balances') or {}).get(obj.id)
        return str(b['closing']) if b else '0.00'


class CostCentreSerializer(serializers.ModelSerializer):
    parent_name = serializers.CharField(source='parent.name', read_only=True, default=None)

    class Meta:
        model = CostCentre
        fields = ('id', 'code', 'name', 'parent', 'parent_name', 'is_active', 'created_at')
        read_only_fields = ('code', 'created_at')


# ─────────────────────────────────────────────────────────────────────────────
# Vouchers
# ─────────────────────────────────────────────────────────────────────────────

class VoucherLineSerializer(serializers.ModelSerializer):
    ledger_name      = serializers.CharField(source='ledger.name', read_only=True)
    ledger_kind      = serializers.CharField(source='ledger.kind', read_only=True)
    ledger_group     = serializers.CharField(source='ledger.group.name', read_only=True)
    is_bill_wise     = serializers.BooleanField(source='ledger.is_bill_wise', read_only=True)
    cost_centre_name = serializers.CharField(source='cost_centre.name', read_only=True, default=None)

    class Meta:
        model = VoucherLine
        fields = ('id', 'line_no', 'ledger', 'ledger_name', 'ledger_kind', 'ledger_group', 'is_bill_wise',
                  'side', 'amount', 'cost_centre', 'cost_centre_name', 'narration',
                  'bill_type', 'bill_reference', 'bill_due_date', 'fc_amount', 'tags')
        read_only_fields = ('id',)

    def validate_amount(self, value):
        value = services.money(value)
        if value <= 0:
            raise serializers.ValidationError('Amount must be greater than zero.')
        return value


class VoucherListSerializer(serializers.ModelSerializer):
    party_name        = serializers.CharField(source='party_ledger.name', read_only=True, default=None)
    voucher_type_label = serializers.CharField(source='get_voucher_type_display', read_only=True)
    status_label      = serializers.CharField(source='get_status_display', read_only=True)
    created_by_name   = serializers.SerializerMethodField()
    particulars       = serializers.SerializerMethodField()

    class Meta:
        model = Voucher
        fields = ('id', 'voucher_type', 'voucher_type_label', 'voucher_number', 'voucher_date', 'status',
                  'status_label', 'amount', 'party_ledger', 'party_name', 'particulars', 'narration',
                  'reference_number', 'reversal_of', 'created_by', 'created_by_name', 'created_at', 'posted_at',
                  'branch', 'branch_code')

    branch_code = serializers.CharField(source='branch.code', read_only=True, default=None)

    def get_created_by_name(self, obj):
        return _user_name(obj.created_by)

    def get_particulars(self, obj):
        if obj.party_ledger_id:
            return obj.party_ledger.name
        lines = list(obj.lines.all())
        dr = [l.ledger.name for l in lines if l.side == Side.DR]
        return dr[0] + (f' (+{len(dr) - 1})' if len(dr) > 1 else '') if dr else ''


class VoucherSerializer(serializers.ModelSerializer):
    lines              = VoucherLineSerializer(many=True)
    voucher_type_label = serializers.CharField(source='get_voucher_type_display', read_only=True)
    status_label       = serializers.CharField(source='get_status_display', read_only=True)
    party_name         = serializers.CharField(source='party_ledger.name', read_only=True, default=None)
    financial_year_name = serializers.CharField(source='financial_year.name', read_only=True, default=None)
    created_by_name    = serializers.SerializerMethodField()
    approved_by_name   = serializers.SerializerMethodField()
    posted_by_name     = serializers.SerializerMethodField()
    cancelled_by_name  = serializers.SerializerMethodField()
    reversal_of_number = serializers.CharField(source='reversal_of.voucher_number', read_only=True, default=None)
    reversals          = serializers.SerializerMethodField()
    needs_approval     = serializers.SerializerMethodField()
    is_editable        = serializers.BooleanField(read_only=True)
    currency_code      = serializers.CharField(source='currency.code', read_only=True, default=None)
    approval_chain     = serializers.SerializerMethodField()
    auto_reversals     = serializers.SerializerMethodField()
    auto_reverse_of_number = serializers.CharField(source='auto_reverse_of.voucher_number', read_only=True, default=None)
    recurring_name     = serializers.CharField(source='recurring.name', read_only=True, default=None)
    tds_entries        = serializers.SerializerMethodField()
    einvoice           = serializers.SerializerMethodField()
    branch_name        = serializers.CharField(source='branch.name', read_only=True, default=None)
    tag_labels         = serializers.SerializerMethodField()
    cheques            = serializers.SerializerMethodField()

    class Meta:
        model = Voucher
        fields = (
            'id', 'voucher_type', 'voucher_type_label', 'voucher_number', 'voucher_date',
            'financial_year', 'financial_year_name', 'status', 'status_label',
            'party_ledger', 'party_name', 'amount', 'narration', 'reference_number', 'reference_date',
            'payment_mode', 'instrument_number', 'instrument_date', 'attachment',
            'entry_mode', 'entry_meta', 'lines',
            'reversal_of', 'reversal_of_number', 'reversals', 'cancel_reason', 'reject_reason',
            'needs_approval', 'is_editable', 'currency', 'currency_code', 'exchange_rate',
            'auto_reverse_date', 'auto_reverse_of', 'auto_reverse_of_number', 'auto_reversals', 'recurring', 'recurring_name',
            'approval_level', 'approval_chain', 'tds_entries', 'einvoice', 'branch', 'branch_name', 'tags', 'tag_labels',
            'cheques', 'created_by', 'created_by_name', 'submitted_at', 'approved_by_name', 'approved_at',
            'posted_by_name', 'posted_at', 'cancelled_by_name', 'cancelled_at', 'created_at', 'updated_at',
        )
        read_only_fields = (
            'voucher_number', 'financial_year', 'status', 'party_ledger', 'amount', 'attachment',
            'reversal_of', 'cancel_reason', 'reject_reason', 'created_by', 'submitted_at',
            'approved_at', 'posted_at', 'cancelled_at', 'created_at', 'updated_at',
            'auto_reverse_of', 'recurring', 'approval_level',
        )

    def get_created_by_name(self, obj):
        return _user_name(obj.created_by)

    def get_approved_by_name(self, obj):
        return _user_name(obj.approved_by)

    def get_posted_by_name(self, obj):
        return _user_name(obj.posted_by)

    def get_cancelled_by_name(self, obj):
        return _user_name(obj.cancelled_by)

    def get_reversals(self, obj):
        return [{'id': str(r.id), 'voucher_number': r.voucher_number, 'voucher_date': r.voucher_date}
                for r in obj.reversals.all()]

    def get_needs_approval(self, obj):
        return services.needs_approval(obj) if obj.is_editable else None

    def get_approval_chain(self, obj):
        if obj.status != 'PENDING_APPROVAL' and not obj.approvals.exists():
            return []
        from .access import approval_chain
        return approval_chain(obj)

    def get_auto_reversals(self, obj):
        return [{'id': str(r.id), 'voucher_number': r.voucher_number, 'voucher_date': r.voucher_date}
                for r in obj.auto_reversals.all()]

    def get_tds_entries(self, obj):
        return [{'id': str(e.id), 'section': e.section.code, 'nature': e.nature, 'base_amount': str(e.base_amount),
                 'rate': str(e.rate), 'amount': str(e.amount), 'deposited': bool(e.challan_id), 'is_cancelled': e.is_cancelled}
                for e in obj.tds_entries.select_related('section')]

    def get_tag_labels(self, obj):
        from .dimensions import tag_labels
        return tag_labels(obj.tenant, obj.tags)

    def get_cheques(self, obj):
        return [{'id': str(c.id), 'number': c.number, 'status': c.status, 'bank': c.bank_ledger.name}
                for c in obj.cheques.select_related('bank_ledger')]

    def get_einvoice(self, obj):
        e = getattr(obj, 'einvoice', None) if hasattr(obj, 'einvoice') else None
        return {'irn': e.irn, 'ack_number': e.ack_number, 'ack_date': e.ack_date} if e and e.irn else None

    def validate(self, attrs):
        request = self.context['request']
        if self.instance and not self.instance.is_editable:
            raise serializers.ValidationError({'detail': f'This voucher is {self.instance.get_status_display().lower()} and can no longer be edited.'})
        services.require_initialized(request.tenant)

        lines = attrs.get('lines')
        if lines is not None:
            if len(lines) < 2:
                raise serializers.ValidationError({'detail': 'Add at least one debit line and one credit line.'})
            for i, line in enumerate(lines, start=1):
                ledger = line['ledger']
                if ledger.tenant_id != request.tenant.id:
                    raise serializers.ValidationError({'detail': f'Line {i}: invalid ledger.'})
                cc = line.get('cost_centre')
                if cc and cc.tenant_id != request.tenant.id:
                    raise serializers.ValidationError({'detail': f'Line {i}: invalid cost centre.'})
                if not ledger.is_bill_wise:
                    line['bill_type'], line['bill_reference'], line['bill_due_date'] = '', '', None
                elif not line.get('bill_type'):
                    line['bill_type'] = BillType.ON_ACCOUNT
        branch = attrs.get('branch')
        if branch and (branch.tenant_id != request.tenant.id or not branch.is_active):
            raise serializers.ValidationError({'branch': 'Choose an active branch of this company.'})
        from .dimensions import clean_tags
        if 'tags' in attrs:
            attrs['tags'] = clean_tags(request.tenant, attrs['tags'])
        for line in (lines or []):
            line['tags'] = clean_tags(request.tenant, line.get('tags'))
        currency = attrs.get('currency', getattr(self.instance, 'currency', None))
        if currency and currency.tenant_id != request.tenant.id:
            raise serializers.ValidationError({'currency': 'Invalid currency.'})
        if currency and not currency.is_base:
            rate = attrs.get('exchange_rate', getattr(self.instance, 'exchange_rate', None))
            if not rate or rate <= 0:
                raise serializers.ValidationError({'exchange_rate': f'Enter the {currency.code} exchange rate (rupees per 1 {currency.code}).'})
        elif currency and currency.is_base:
            attrs['currency'], attrs['exchange_rate'] = None, None
        rev = attrs.get('auto_reverse_date')
        vdate = attrs.get('voucher_date', getattr(self.instance, 'voucher_date', None))
        if rev and vdate and rev <= vdate:
            raise serializers.ValidationError({'auto_reverse_date': 'The reversal date must be after the voucher date.'})
        return attrs

    def _write_lines(self, voucher, lines):
        voucher.lines.all().delete()
        VoucherLine.objects.bulk_create([
            VoucherLine(voucher=voucher, line_no=i, **line) for i, line in enumerate(lines, start=1)
        ])

    @transaction.atomic
    def create(self, validated_data):
        request = self.context['request']
        lines = validated_data.pop('lines')
        voucher = Voucher.objects.create(created_by=request.user, **validated_data)
        self._write_lines(voucher, lines)
        services.refresh_totals(voucher)
        services.audit(request.tenant, request.user, 'CREATE', 'Voucher', voucher.id,
                       f'{voucher.get_voucher_type_display()} draft', amount=str(voucher.amount))
        return voucher

    @transaction.atomic
    def update(self, instance, validated_data):
        request = self.context['request']
        lines = validated_data.pop('lines', None)
        for attr, value in validated_data.items():
            setattr(instance, attr, value)
        if instance.status == 'REJECTED':
            instance.status = 'DRAFT'
        instance.save()
        if lines is not None:
            self._write_lines(instance, lines)
        services.refresh_totals(instance)
        services.audit(request.tenant, request.user, 'UPDATE', 'Voucher', instance.id,
                       f'{instance.get_voucher_type_display()} draft', amount=str(instance.amount))
        return instance


# ─────────────────────────────────────────────────────────────────────────────
# Controls
# ─────────────────────────────────────────────────────────────────────────────

class ApprovalRuleSerializer(serializers.ModelSerializer):
    voucher_type_label = serializers.CharField(source='get_voucher_type_display', read_only=True)

    class Meta:
        model = ApprovalRule
        fields = ('id', 'voucher_type', 'voucher_type_label', 'min_amount', 'is_active')
        read_only_fields = ('voucher_type',)


class FinanceSettingsSerializer(serializers.ModelSerializer):
    LEDGER_FIELDS = ('profit_loss_ledger', 'round_off_ledger', 'input_cgst_ledger', 'input_sgst_ledger',
                     'input_igst_ledger', 'output_cgst_ledger', 'output_sgst_ledger', 'output_igst_ledger',
                     'tds_payable_ledger', 'tcs_payable_ledger', 'forex_gain_loss_ledger', 'interest_ledger',
                     'stock_ledger', 'stock_change_ledger')
    MODES = {'itc_hold_mode': ('OFF', 'WARN', 'HOLD'), 'credit_limit_mode': ('OFF', 'WARN', 'BLOCK'),
             'negative_stock_mode': ('OFF', 'WARN', 'BLOCK'), 'require_2fa': ('OFF', 'ADMINS', 'ALL'),
             'gsp_mode': ('OFF', 'SANDBOX', 'LIVE')}
    current_financial_year = serializers.SerializerMethodField()
    ledger_names = serializers.SerializerMethodField()

    class Meta:
        model = FinanceSettings
        fields = ('is_initialized', 'books_beginning', 'company_state', 'company_gstin',
                  'cash_payment_limit', 'cash_receipt_limit', 'block_negative_cash',
                  'profit_loss_ledger', 'round_off_ledger', 'input_cgst_ledger', 'input_sgst_ledger',
                  'input_igst_ledger', 'output_cgst_ledger', 'output_sgst_ledger', 'output_igst_ledger',
                  'tds_payable_ledger', 'tcs_payable_ledger', 'forex_gain_loss_ledger',
                  'legal_name', 'address_line1', 'address_line2', 'city', 'pincode', 'phone', 'email', 'pan', 'tan',
                  'last_schedule_run', 'ledger_names', 'current_financial_year', 'updated_at',
                  'ai_enabled', 'itc_hold_mode', 'credit_limit_mode', 'overdue_interest_rate', 'interest_ledger',
                  'upi_id', 'upi_name', 'inventory_enabled', 'negative_stock_mode', 'stock_ledger', 'stock_change_ledger',
                  'require_2fa', 'gsp_mode')
        read_only_fields = ('is_initialized', 'books_beginning', 'profit_loss_ledger', 'ledger_names',
                            'current_financial_year', 'updated_at', 'last_schedule_run')

    def get_current_financial_year(self, obj):
        from django.utils import timezone
        fy = services.get_financial_year(obj.tenant, timezone.localdate(), required=False)
        return {'id': str(fy.id), 'name': fy.name, 'start_date': fy.start_date, 'end_date': fy.end_date} if fy else None

    def get_ledger_names(self, obj):
        return {f: getattr(getattr(obj, f), 'name', None) for f in self.LEDGER_FIELDS}

    def validate(self, attrs):
        tenant = self.context['request'].tenant
        for field in self.LEDGER_FIELDS:
            ledger = attrs.get(field)
            if ledger and ledger.tenant_id != tenant.id:
                raise serializers.ValidationError({field: 'Invalid ledger.'})
        for field, allowed in self.MODES.items():
            if field in attrs and attrs[field] not in allowed:
                raise serializers.ValidationError({field: f'Choose one of {", ".join(allowed)}.'})
        rate = attrs.get('overdue_interest_rate')
        if rate is not None and not (0 <= rate <= 60):
            raise serializers.ValidationError({'overdue_interest_rate': 'Enter a yearly rate between 0 and 60.'})
        return attrs


class FinanceAuditLogSerializer(serializers.ModelSerializer):
    user_name = serializers.SerializerMethodField()

    class Meta:
        model = FinanceAuditLog
        fields = ('id', 'action', 'entity_type', 'entity_id', 'entity_label', 'details', 'user_name', 'created_at')
        read_only_fields = fields

    def get_user_name(self, obj):
        return _user_name(obj.user)
