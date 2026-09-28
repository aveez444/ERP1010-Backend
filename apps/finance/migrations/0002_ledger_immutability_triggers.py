# Database-level protection for the general ledger (PostgreSQL only).
#
# The ORM already refuses to update or delete LedgerEntry / FinanceAuditLog rows.
# These triggers make the same guarantee for raw SQL, shells and data migrations,
# and check that every voucher's debits equal its credits when the transaction commits.

from django.db import migrations

FORWARD_SQL = """
CREATE OR REPLACE FUNCTION finance_forbid_change() RETURNS trigger AS $$
BEGIN
    RAISE EXCEPTION 'Finance ledger rows are permanent. Cancel the voucher to reverse them.';
END;
$$ LANGUAGE plpgsql;

DROP TRIGGER IF EXISTS finance_ledgerentry_immutable ON finance_ledgerentry;
CREATE TRIGGER finance_ledgerentry_immutable
    BEFORE UPDATE OR DELETE ON finance_ledgerentry
    FOR EACH ROW EXECUTE FUNCTION finance_forbid_change();

DROP TRIGGER IF EXISTS finance_auditlog_immutable ON finance_financeauditlog;
CREATE TRIGGER finance_auditlog_immutable
    BEFORE UPDATE OR DELETE ON finance_financeauditlog
    FOR EACH ROW EXECUTE FUNCTION finance_forbid_change();

CREATE OR REPLACE FUNCTION finance_check_voucher_balanced() RETURNS trigger AS $$
BEGIN
    IF (SELECT COALESCE(SUM(debit), 0) - COALESCE(SUM(credit), 0)
          FROM finance_ledgerentry WHERE voucher_id = NEW.voucher_id) <> 0 THEN
        RAISE EXCEPTION 'Voucher %% does not balance: debits and credits differ.', NEW.voucher_id;
    END IF;
    RETURN NULL;
END;
$$ LANGUAGE plpgsql;

DROP TRIGGER IF EXISTS finance_ledgerentry_balanced ON finance_ledgerentry;
CREATE CONSTRAINT TRIGGER finance_ledgerentry_balanced
    AFTER INSERT ON finance_ledgerentry
    DEFERRABLE INITIALLY DEFERRED
    FOR EACH ROW EXECUTE FUNCTION finance_check_voucher_balanced();
"""

REVERSE_SQL = """
DROP TRIGGER IF EXISTS finance_ledgerentry_balanced ON finance_ledgerentry;
DROP TRIGGER IF EXISTS finance_ledgerentry_immutable ON finance_ledgerentry;
DROP TRIGGER IF EXISTS finance_auditlog_immutable ON finance_financeauditlog;
DROP FUNCTION IF EXISTS finance_check_voucher_balanced();
DROP FUNCTION IF EXISTS finance_forbid_change();
"""


def forward(apps, schema_editor):
    if schema_editor.connection.vendor == 'postgresql':
        schema_editor.execute(FORWARD_SQL)


def reverse(apps, schema_editor):
    if schema_editor.connection.vendor == 'postgresql':
        schema_editor.execute(REVERSE_SQL)


class Migration(migrations.Migration):

    dependencies = [
        ('finance', '0001_initial'),
    ]

    operations = [
        migrations.RunPython(forward, reverse),
    ]
