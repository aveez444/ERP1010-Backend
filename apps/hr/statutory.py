"""
Indian statutory tables: professional tax by state and income tax (new and old regime).

IMPORTANT: rates change every budget / state notification. These defaults are FY 2025-26 / 2026-27 values as known
when this was written; HR can override both in Settings → Payroll (pt_slabs_override / tax_slabs_override).
Ask your CA to check them once a year.
"""
import math
from decimal import Decimal

from .common import D, D0, r0

# ─────────────────────────────────────────────────────────────────────────────
# Professional tax — slabs on the month's gross pay: [(up to and including, amount), …, (None, top amount)]
# half_yearly states deduct the half-year slab amount / 6 every month.
# ─────────────────────────────────────────────────────────────────────────────
PT_RULES = {
    'MH': {'name': 'Maharashtra', 'slabs': [(7500, 0), (10000, 175), (None, 200)],
           'women_slabs': [(25000, 0), (None, 200)], 'special': {2: 300}},
    'KA': {'name': 'Karnataka', 'slabs': [(24999, 0), (None, 200)], 'special': {2: 300}},
    'GJ': {'name': 'Gujarat', 'slabs': [(11999, 0), (None, 200)]},
    'WB': {'name': 'West Bengal', 'slabs': [(10000, 0), (15000, 110), (25000, 130), (40000, 150), (None, 200)]},
    'TG': {'name': 'Telangana', 'slabs': [(15000, 0), (20000, 150), (None, 200)]},
    'AP': {'name': 'Andhra Pradesh', 'slabs': [(15000, 0), (20000, 150), (None, 200)]},
    'MP': {'name': 'Madhya Pradesh', 'slabs': [(18750, 0), (25000, 125), (33333, 167), (None, 208)], 'special': {3: 212}},
    'OD': {'name': 'Odisha', 'slabs': [(13304, 0), (25000, 125), (None, 200)], 'special': {3: 300}},
    'AS': {'name': 'Assam', 'slabs': [(10000, 0), (15000, 150), (25000, 180), (None, 208)]},
    'TN': {'name': 'Tamil Nadu', 'half_yearly': True,
           'slabs': [(21000, 0), (30000, 180), (45000, 430), (60000, 930), (75000, 1025), (None, 1250)]},
    'KL': {'name': 'Kerala', 'half_yearly': True,
           'slabs': [(11999, 0), (17999, 120), (29999, 180), (44999, 300), (59999, 450), (74999, 600), (99999, 750),
                     (124999, 1000), (None, 1250)]},
    'PB': {'name': 'Punjab', 'slabs': [(20833, 0), (None, 200)]},
    'JH': {'name': 'Jharkhand', 'slabs': [(25000, 0), (41666, 100), (66666, 150), (83333, 175), (None, 208)]},
    'BR': {'name': 'Bihar', 'slabs': [(25000, 0), (41666, 83), (83333, 167), (None, 208)]},
    'NONE': {'name': 'No professional tax', 'slabs': [(None, 0)]},
}

STATE_NAMES = {
    'AN': 'Andaman & Nicobar', 'AP': 'Andhra Pradesh', 'AR': 'Arunachal Pradesh', 'AS': 'Assam', 'BR': 'Bihar',
    'CH': 'Chandigarh', 'CT': 'Chhattisgarh', 'DL': 'Delhi', 'GA': 'Goa', 'GJ': 'Gujarat', 'HR': 'Haryana',
    'HP': 'Himachal Pradesh', 'JK': 'Jammu & Kashmir', 'JH': 'Jharkhand', 'KA': 'Karnataka', 'KL': 'Kerala',
    'LA': 'Ladakh', 'MP': 'Madhya Pradesh', 'MH': 'Maharashtra', 'MN': 'Manipur', 'ML': 'Meghalaya', 'MZ': 'Mizoram',
    'NL': 'Nagaland', 'OD': 'Odisha', 'PY': 'Puducherry', 'PB': 'Punjab', 'RJ': 'Rajasthan', 'SK': 'Sikkim',
    'TN': 'Tamil Nadu', 'TG': 'Telangana', 'TR': 'Tripura', 'UP': 'Uttar Pradesh', 'UK': 'Uttarakhand', 'WB': 'West Bengal',
}


def pt_rule(state, override=None):
    if override and state in override:
        return override[state]
    return PT_RULES.get(state) or PT_RULES['NONE']


def _slab(slabs, amount):
    for upto, tax in slabs:
        if upto is None or amount <= upto:
            return tax
    return slabs[-1][1]


def professional_tax(state, gross_month, month, gender='', override=None):
    """Professional tax for one month's gross pay."""
    rule = pt_rule(state, override)
    g = float(gross_month)
    if rule.get('half_yearly'):
        return r0(Decimal(_slab(rule['slabs'], g * 6)) / 6)
    slabs = rule.get('women_slabs') if gender == 'F' and rule.get('women_slabs') else rule['slabs']
    tax = _slab(slabs, g)
    top = slabs[-1][1]
    special = (rule.get('special') or {}).get(month) or (rule.get('special') or {}).get(str(month))
    if special and tax == top and tax > 0:
        tax = special
    return D(tax)


# ─────────────────────────────────────────────────────────────────────────────
# Income tax
# ─────────────────────────────────────────────────────────────────────────────
TAX_RULES = {
    'NEW': {
        'std_deduction': 75000,
        'slabs': [(400000, 0), (800000, 5), (1200000, 10), (1600000, 15), (2000000, 20), (2400000, 25), (None, 30)],
        'rebate_limit': 1200000, 'rebate_max': 60000, 'surcharge_cap': 25,
    },
    'OLD': {
        'std_deduction': 50000,
        'slabs': [(250000, 0), (500000, 5), (1000000, 20), (None, 30)],
        'senior_slabs': [(300000, 0), (500000, 5), (1000000, 20), (None, 30)],
        'super_senior_slabs': [(500000, 0), (1000000, 20), (None, 30)],
        'rebate_limit': 500000, 'rebate_max': 12500, 'surcharge_cap': 37,
    },
}
SURCHARGE = [(5000000, 0), (10000000, 10), (20000000, 15), (50000000, 25), (None, 37)]
CESS_PCT = 4

# Old-regime deduction caps (per year)
CAPS_OLD = {'80C': 150000, '80CCD1B': 50000, '80D_SELF': 25000, '80D_SELF_SENIOR': 50000, '80D_PARENTS': 50000,
            '24B': 200000, '80TTA': 10000}

DECLARATION_FIELDS = [
    ('RENT_MONTHLY', 'Rent paid per month (for HRA)', 'OLD'),
    ('METRO', 'Living in Delhi / Mumbai / Kolkata / Chennai (1 = yes)', 'OLD'),
    ('80C', 'Section 80C — LIC, PPF, ELSS, tuition fees, home-loan principal (PF is added automatically)', 'OLD'),
    ('80CCD1B', 'Section 80CCD(1B) — own NPS contribution', 'OLD'),
    ('80D_SELF', 'Section 80D — health insurance for self / family', 'OLD'),
    ('80D_PARENTS', 'Section 80D — health insurance for parents', 'OLD'),
    ('24B', 'Section 24(b) — home-loan interest', 'OLD'),
    ('80E', 'Section 80E — education-loan interest', 'OLD'),
    ('80G', 'Section 80G — donations (eligible amount)', 'OLD'),
    ('80TTA', 'Section 80TTA — savings-account interest', 'OLD'),
    ('OTHER_INCOME', 'Other income to include (interest, rent …)', 'BOTH'),
    ('PREV_INCOME', 'Salary from a previous employer this year', 'BOTH'),
    ('PREV_TDS', 'Tax already deducted by the previous employer', 'BOTH'),
]


def rules_for(regime, override=None):
    base = dict(TAX_RULES[regime])
    if override and override.get(regime):
        base.update(override[regime])
    return base


def slab_tax(income, slabs):
    tax = 0.0
    lower = 0.0
    for upto, rate in slabs:
        top = float('inf') if upto is None else float(upto)
        if income > lower:
            tax += (min(income, top) - lower) * rate / 100
        lower = top
        if income <= top:
            break
    return tax


def income_tax(taxable, regime='NEW', age=0, override=None):
    """Annual tax on taxable income (after deductions). Returns a dict that explains the number."""
    rules = rules_for(regime, override)
    income = float(max(D(taxable), D0))
    slabs = rules['slabs']
    if regime == 'OLD' and age >= 80:
        slabs = rules.get('super_senior_slabs', slabs)
    elif regime == 'OLD' and age >= 60:
        slabs = rules.get('senior_slabs', slabs)
    base = slab_tax(income, slabs)
    rebate = 0.0
    if income <= rules['rebate_limit']:
        rebate = min(base, rules['rebate_max'])
    elif regime == 'NEW':
        # marginal relief: tax may not exceed the income above the rebate limit
        excess = income - rules['rebate_limit']
        if base > excess:
            rebate = base - excess
    after_rebate = base - rebate
    sc_rate = min(_slab([(u, r) for u, r in SURCHARGE], income), rules['surcharge_cap'])
    surcharge = after_rebate * sc_rate / 100
    cess = (after_rebate + surcharge) * CESS_PCT / 100
    total = after_rebate + surcharge + cess
    return {'taxable': round(income), 'slab_tax': round(base), 'rebate_87a': round(rebate), 'surcharge': round(surcharge),
            'surcharge_rate': sc_rate, 'cess': round(cess), 'total': round(total), 'regime': regime}


def hra_exemption(hra_received, basic_da, rent_paid, metro):
    """Least of: HRA received, rent − 10% of basic, 50% (metro) / 40% of basic."""
    if rent_paid <= 0 or hra_received <= 0:
        return 0.0
    return max(0.0, min(hra_received, rent_paid - 0.10 * basic_da, (0.5 if metro else 0.4) * basic_da))


def ceil_rupee(x):
    return D(math.ceil(float(x) - 1e-9))
