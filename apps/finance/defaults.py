# apps/finance/defaults.py
"""
Seed data for a new tenant: Tally's 28 reserved groups, the system ledgers
the entry screens rely on, and default approval rules.
"""

# (name, parent_name, nature, affects_gross_profit, system_code, sequence)
RESERVED_GROUPS = [
    # ── Primary groups ──
    ('Capital Account',       None, 'LIABILITY', False, 'CAPITAL',          10),
    ('Loans (Liability)',     None, 'LIABILITY', False, 'LOANS_LIABILITY',  20),
    ('Current Liabilities',   None, 'LIABILITY', False, 'CURRENT_LIABILITIES', 30),
    ('Branch / Divisions',    None, 'LIABILITY', False, 'BRANCH_DIVISIONS', 40),
    ('Suspense A/c',          None, 'LIABILITY', False, 'SUSPENSE',         50),
    ('Fixed Assets',          None, 'ASSET',     False, 'FIXED_ASSETS',     60),
    ('Investments',           None, 'ASSET',     False, 'INVESTMENTS',      70),
    ('Current Assets',        None, 'ASSET',     False, 'CURRENT_ASSETS',   80),
    ('Misc. Expenses (Asset)', None, 'ASSET',    False, 'MISC_EXPENSES_ASSET', 90),
    ('Sales Accounts',        None, 'INCOME',    True,  'SALES_ACCOUNTS',   110),
    ('Direct Incomes',        None, 'INCOME',    True,  'DIRECT_INCOMES',   120),
    ('Indirect Incomes',      None, 'INCOME',    False, 'INDIRECT_INCOMES', 130),
    ('Purchase Accounts',     None, 'EXPENSE',   True,  'PURCHASE_ACCOUNTS', 140),
    ('Direct Expenses',       None, 'EXPENSE',   True,  'DIRECT_EXPENSES',  150),
    ('Indirect Expenses',     None, 'EXPENSE',   False, 'INDIRECT_EXPENSES', 160),
    # ── Sub-groups ──
    ('Reserves & Surplus',        'Capital Account',     None, None, 'RESERVES_SURPLUS', 11),
    ('Bank OD A/c',               'Loans (Liability)',   None, None, 'BANK_OD',          21),
    ('Secured Loans',             'Loans (Liability)',   None, None, 'SECURED_LOANS',    22),
    ('Unsecured Loans',           'Loans (Liability)',   None, None, 'UNSECURED_LOANS',  23),
    ('Duties & Taxes',            'Current Liabilities', None, None, 'DUTIES_TAXES',     31),
    ('Provisions',                'Current Liabilities', None, None, 'PROVISIONS',       32),
    ('Sundry Creditors',          'Current Liabilities', None, None, 'SUNDRY_CREDITORS', 33),
    ('Bank Accounts',             'Current Assets',      None, None, 'BANK_ACCOUNTS',    81),
    ('Cash-in-Hand',              'Current Assets',      None, None, 'CASH_IN_HAND',     82),
    ('Deposits (Asset)',          'Current Assets',      None, None, 'DEPOSITS_ASSET',   83),
    ('Loans & Advances (Asset)',  'Current Assets',      None, None, 'LOANS_ADVANCES_ASSET', 84),
    ('Stock-in-Hand',             'Current Assets',      None, None, 'STOCK_IN_HAND',    85),
    ('Sundry Debtors',            'Current Assets',      None, None, 'SUNDRY_DEBTORS',   86),
]

# (key, name, group_name, tax_type, tax_rate)
SYSTEM_LEDGERS = [
    ('cash',        'Cash',                'Cash-in-Hand',       '',     0),
    ('profit_loss', 'Profit & Loss A/c',   'Reserves & Surplus', '',     0),
    ('round_off',   'Round Off',           'Indirect Expenses',  '',     0),
    ('input_cgst',  'Input CGST',          'Duties & Taxes',     'CGST', 0),
    ('input_sgst',  'Input SGST',          'Duties & Taxes',     'SGST', 0),
    ('input_igst',  'Input IGST',          'Duties & Taxes',     'IGST', 0),
    ('output_cgst', 'Output CGST',         'Duties & Taxes',     'CGST', 0),
    ('output_sgst', 'Output SGST',         'Duties & Taxes',     'SGST', 0),
    ('output_igst', 'Output IGST',         'Duties & Taxes',     'IGST', 0),
    ('tds_payable', 'TDS Payable',         'Duties & Taxes',     'TDS',  0),
    ('purchase',    'Purchase Account',    'Purchase Accounts',  '',     0),
    ('sales',       'Sales Account',       'Sales Accounts',     '',     0),
    ('bank_charges', 'Bank Charges',       'Indirect Expenses',  '',     0),
]

# Starter ledgers that are ordinary (deletable, editable) but save typing on day one.
STARTER_LEDGERS = [
    ('TDS Receivable',            'Loans & Advances (Asset)'),
    ('Salaries & Wages',          'Indirect Expenses'),
    ('Rent',                      'Indirect Expenses'),
    ('Electricity Charges',       'Indirect Expenses'),
    ('Repairs & Maintenance',     'Indirect Expenses'),
    ('Travelling & Conveyance',   'Indirect Expenses'),
    ('Printing & Stationery',     'Indirect Expenses'),
    ('Telephone & Internet',      'Indirect Expenses'),
    ('Freight Inward',            'Direct Expenses'),
    ('Interest Received',         'Indirect Incomes'),
    ('Depreciation',              'Indirect Expenses'),
    ('Petty Cash',                'Cash-in-Hand'),
]

# voucher_type → (is_active, min_amount)
DEFAULT_APPROVAL_RULES = {
    'JOURNAL':     (True, 0),
    'PAYMENT':     (True, 50000),
    'EXPENSE':     (True, 10000),
    'CONTRA':      (False, 0),
    'RECEIPT':     (False, 0),
    'PURCHASE':    (False, 0),
    'SALES':       (False, 0),
    'DEBIT_NOTE':  (True, 0),
    'CREDIT_NOTE': (True, 0),
}
