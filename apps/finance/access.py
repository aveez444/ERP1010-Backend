# apps/finance/access.py
"""
Who may do what in Finance.

Every user gets a FinanceRole (a named list of capabilities) and optional money
limits. Views call require(request, 'voucher.approve'); services call
check_voucher_limits() and the approval-chain helpers below.

ERP users without a Finance role are mapped automatically (Finance → ERP link can change this):
TenantUser.role 'manager' → Administrator, 'employee' → No Access.
"""

from decimal import Decimal

from django.db import transaction
from rest_framework.exceptions import PermissionDenied

from apps.accounts.models import TenantUser

from .models import ApprovalRule, Voucher, VoucherStatus
from .models_ext import ApprovalLevel, FinanceMember, FinanceRole, VoucherApproval

CAPABILITIES = {
    'voucher.create':     'Enter and edit vouchers',
    'voucher.approve':    'Approve or reject vouchers',
    'voucher.cancel':     'Cancel posted vouchers',
    'masters.manage':     'Create and edit ledgers, groups, cost centres, currencies',
    'reports.view':       'See reports and the dashboard',
    'banking.reconcile':  'Import bank statements and reconcile',
    'assets.manage':      'Fixed-asset register and depreciation',
    'budgets.manage':     'Create and edit budgets',
    'tax.manage':         'GST returns, e-invoice, TDS/TCS challans',
    'schedules.manage':   'Recurring and auto-reversing entries',
    'periods.close':      'Close and reopen months and years',
    'settings.manage':    'Change finance settings and approval rules',
    'users.manage':       'Assign roles and limits to users',
    'data.import':        'Import data from Tally or Excel',
    'data.backup':        'Take and download backups',
    'collections.manage': 'Send payment reminders, charge interest on overdue bills, set credit limits',
    'audit.manage':       'Set up auditor access, answer audit queries, review Guardian findings',
    'audit.review':       'Work as an auditor: pick samples, tick vouchers, raise queries',
    'inventory.manage':   'Stock items, godowns, stock journals and month-end stock valuation',
    'payments.manage':    'Cheque printing, cheque register, supplier payment batches and bank files',
    'consolidation.manage': 'Group consolidation of several companies',
    'integrations.manage': 'API keys, webhooks, bank feeds and the e-invoice connection',
    'reports.schedule':   'Save report views and e-mail them on a schedule',
}

# Added in Phase 2 — migration 0004 gives them to the matching built-in roles once.
PHASE2_ROLE_CAPS = {
    'Administrator': ['collections.manage', 'audit.manage', 'audit.review'],
    'Finance Manager': ['collections.manage', 'audit.manage', 'audit.review'],
    'Accountant': ['collections.manage'],
    'Auditor': ['audit.review'],
}

# Added in Phase 3 — migration 0005 gives them to the matching built-in roles once.
PHASE3_ROLE_CAPS = {
    'Administrator': ['inventory.manage', 'payments.manage', 'consolidation.manage', 'integrations.manage', 'reports.schedule'],
    'Finance Manager': ['inventory.manage', 'payments.manage', 'consolidation.manage', 'integrations.manage', 'reports.schedule'],
    'Accountant': ['inventory.manage', 'payments.manage', 'reports.schedule'],
}

ALL = list(CAPABILITIES)

DEFAULT_ROLES = [
    ('Administrator', 'Full control, including users and backups', ALL),
    ('Finance Manager', 'Everything except managing users',
     [c for c in ALL if c != 'users.manage']),
    ('Accountant', 'Day-to-day accounting; cannot approve, cancel or change settings',
     ['voucher.create', 'masters.manage', 'reports.view', 'banking.reconcile', 'assets.manage',
      'tax.manage', 'schedules.manage', 'collections.manage', 'inventory.manage', 'payments.manage', 'reports.schedule']),
    ('Data Entry', 'Enters vouchers only', ['voucher.create']),
    ('Approver', 'Approves vouchers and reads reports', ['voucher.approve', 'reports.view']),
    ('Auditor', 'Read-only access to everything, plus the auditor portal', ['reports.view', 'audit.review']),
    # ERP: staff of other departments (sales, stores, production …) do not see the books until given a role.
    ('No Access', 'ERP user without Finance access — assign a role to let them in', []),
]

# Pairs of capabilities one person should not hold together (segregation of duties).
SOD_CONFLICTS = [
    ('voucher.create', 'voucher.approve', 'Can enter and approve vouchers (only blocked for their own vouchers)'),
    ('masters.manage', 'voucher.approve', 'Can create a supplier and approve payments to it'),
    ('voucher.create', 'banking.reconcile', 'Can make a payment and also tick it off on the bank statement'),
    ('users.manage', 'voucher.approve', 'Can give themselves more rights and approve vouchers'),
    ('voucher.create', 'periods.close', 'Can post entries and reopen closed months to back-date them'),
]


def ensure_roles(tenant):
    roles = {r.name: r for r in FinanceRole.objects.filter(tenant=tenant)}
    for name, desc, caps in DEFAULT_ROLES:
        if name not in roles:
            roles[name] = FinanceRole.objects.create(tenant=tenant, name=name, description=desc,
                                                     capabilities=caps, is_system=True)
    return roles


@transaction.atomic
def get_member(tenant, user):
    member = FinanceMember.objects.select_related('role').filter(user=user, tenant=tenant).first()
    if member:
        return member
    roles = ensure_roles(tenant)
    tu = TenantUser.objects.filter(user=user, tenant=tenant).first()
    # ERP: managers → Administrator, employees → No Access, unless Finance → ERP link says otherwise.
    from .erp_link import default_role_name
    name = 'Administrator' if user.is_superuser else default_role_name(tenant, tu.role if tu else 'employee')
    role = roles.get(name) or roles['No Access']
    member, _ = FinanceMember.objects.get_or_create(user=user, defaults={'tenant': tenant, 'role': role})
    return member


def access_expired(member):
    from django.utils import timezone
    return bool(member.access_until and timezone.localdate() > member.access_until)


def capabilities(tenant, user):
    if not user or not user.is_authenticated:
        return set()
    member = get_member(tenant, user)
    if access_expired(member):
        return set()
    return set(member.role.capabilities)


def has(request, cap):
    return cap in capabilities(request.tenant, request.user)


def require(request, cap):
    if not has(request, cap):
        member = get_member(request.tenant, request.user) if request.user and request.user.is_authenticated else None
        if member and access_expired(member):
            raise PermissionDenied(f'Your access ended on {member.access_until:%d %b %Y}. Ask an administrator to extend it.')
        raise PermissionDenied(f'Your role does not allow this ({CAPABILITIES.get(cap, cap).lower()}). Ask an administrator.')


def check_voucher_limits(voucher, user):
    """Raises if the user's role or limits do not allow submitting this voucher."""
    if not user:
        return
    member = get_member(voucher.tenant, user)
    if access_expired(member) or 'voucher.create' not in member.role.capabilities:
        raise PermissionDenied('Your role cannot enter vouchers.')
    if member.allowed_voucher_types and voucher.voucher_type not in member.allowed_voucher_types:
        raise PermissionDenied(f'Your role cannot post {voucher.get_voucher_type_display()} vouchers.')
    if member.max_voucher_amount is not None and voucher.amount > member.max_voucher_amount:
        raise PermissionDenied(f'This voucher is above your limit of ₹{member.max_voucher_amount:,.2f}. '
                               'Save it as a draft and ask someone with a higher limit to post it.')


# ─────────────────────────────────────────────────────────────────────────────
# Approval chains
# ─────────────────────────────────────────────────────────────────────────────

def required_levels(voucher):
    """
    [{'level', 'min_amount', 'role_id', 'role_name', 'user_id', 'user_name'}] the voucher must pass,
    in order. Level 1 comes from the ApprovalRule itself; extra levels from ApprovalLevel rows.
    """
    rule = ApprovalRule.objects.filter(tenant=voucher.tenant, voucher_type=voucher.voucher_type).first()
    if not rule or not rule.is_active or voucher.amount < rule.min_amount:
        return []
    levels = [{'level': 1, 'min_amount': rule.min_amount, 'role_id': None, 'role_name': 'Any approver',
               'user_id': None, 'user_name': None}]
    for lv in rule.levels.select_related('approver_role', 'approver_user').all():
        if lv.level <= 1 or voucher.amount < lv.min_amount:
            continue
        levels.append({
            'level': lv.level, 'min_amount': lv.min_amount,
            'role_id': str(lv.approver_role_id) if lv.approver_role_id else None,
            'role_name': lv.approver_role.name if lv.approver_role else 'Any approver',
            'user_id': lv.approver_user_id,
            'user_name': (lv.approver_user.get_full_name() or lv.approver_user.username) if lv.approver_user else None,
        })
    for i, lv in enumerate(levels, start=1):
        lv['step'] = i
    return levels


def assert_can_approve(voucher, user):
    """Returns the level being approved; raises PermissionDenied with a plain reason otherwise."""
    levels = required_levels(voucher)
    step = voucher.approval_level + 1
    if step > len(levels):
        return None
    spec = levels[step - 1]
    member = get_member(voucher.tenant, user)
    if access_expired(member) or 'voucher.approve' not in member.role.capabilities:
        raise PermissionDenied('Your role cannot approve vouchers.')
    if voucher.created_by_id == user.id:
        raise PermissionDenied('You cannot approve a voucher you created. Another approver must approve it.')
    if VoucherApproval.objects.filter(voucher=voucher, user=user, decision='APPROVED', level__lt=spec['level']).exists():
        raise PermissionDenied(f'You already approved an earlier step. Step {step} needs a different person.')
    if spec['role_id'] and str(member.role_id) != spec['role_id']:
        raise PermissionDenied(f'Step {step} must be approved by a {spec["role_name"]}.')
    if spec['user_id'] and spec['user_id'] != user.id:
        raise PermissionDenied(f'Step {step} must be approved by {spec["user_name"]}.')
    if member.max_approval_amount is not None and voucher.amount > member.max_approval_amount:
        raise PermissionDenied(f'This voucher is above your approval limit of ₹{member.max_approval_amount:,.2f}.')
    return spec


def approval_chain(voucher):
    """Levels with who approved each one — for the voucher screen."""
    done = {a.level: a for a in voucher.approvals.select_related('user').filter(decision='APPROVED')}
    chain = []
    for spec in required_levels(voucher):
        a = done.get(spec['level'])
        chain.append({**spec, 'min_amount': str(spec['min_amount']),
                      'approved_by': (a.user.get_full_name() or a.user.username) if a and a.user else None,
                      'approved_at': a.decided_at if a else None})
    return chain


# ─────────────────────────────────────────────────────────────────────────────
# Segregation-of-duties report
# ─────────────────────────────────────────────────────────────────────────────

def sod_report(tenant):
    from django.db.models import F
    from .models import Ledger, LedgerKind
    from .models_ext import BankClearing

    ensure_roles(tenant)
    people = []
    for tu in TenantUser.objects.filter(tenant=tenant, is_active=True).exclude(user__api_key__isnull=False).select_related('user'):
        m = get_member(tenant, tu.user)
        caps = set(m.role.capabilities)
        conflicts = [msg for a, b, msg in SOD_CONFLICTS if a in caps and b in caps]
        people.append({'user_id': tu.user_id, 'username': tu.user.username,
                       'name': tu.user.get_full_name() or tu.user.username, 'role': m.role.name,
                       'conflicts': conflicts})

    # Things that actually happened
    events = []
    for v in (Voucher.objects.filter(tenant=tenant, status=VoucherStatus.POSTED, approved_by__isnull=False,
                                     approved_by=F('created_by')).select_related('created_by')[:20]):
        events.append({'kind': 'self_approval', 'voucher_id': str(v.id), 'voucher_number': v.voucher_number,
                       'text': f'{v.voucher_number} was entered and approved by the same person.'})
    vendors = Ledger.objects.filter(tenant=tenant, kind=LedgerKind.VENDOR, created_by__isnull=False)
    for vendor in vendors:
        paid = (Voucher.objects.filter(tenant=tenant, status=VoucherStatus.POSTED, voucher_type='PAYMENT',
                                       party_ledger=vendor, created_by=vendor.created_by)
                .order_by('voucher_date').first())
        if paid:
            events.append({'kind': 'vendor_and_payment', 'voucher_id': str(paid.id), 'voucher_number': paid.voucher_number,
                           'text': f'{vendor.created_by.username} created supplier "{vendor.name}" and also paid it ({paid.voucher_number}).'})
    same = (BankClearing.objects.filter(tenant=tenant, cleared_by__isnull=False,
                                        cleared_by=F('ledger_entry__voucher__created_by'))
            .select_related('ledger_entry__voucher', 'cleared_by')[:20])
    for c in same:
        v = c.ledger_entry.voucher
        events.append({'kind': 'post_and_reconcile', 'voucher_id': str(v.id), 'voucher_number': v.voucher_number,
                       'text': f'{c.cleared_by.username} entered {v.voucher_number} and also reconciled it with the bank.'})
    return {'people': people, 'events': events[:50], 'rules': [{'a': a, 'b': b, 'text': t} for a, b, t in SOD_CONFLICTS]}
