"""Give purchases already accepted with an installment count the plan they imply."""

from django.db import migrations


def create_plans(apps, schema_editor):
    Observation = apps.get_model("observations", "ImportedObservation")
    Plan = apps.get_model("reconciliation", "InstallmentPlan")
    database = schema_editor.connection.alias
    rows = (
        Observation.objects.using(database)
        .filter(
            installment_months__gt=1,
            canonical_transaction__transaction_type="purchase",
            canonical_transaction__payment_instrument__isnull=False,
            canonical_transaction__financial_account__account_type="credit_card_liability",
        )
        .exclude(canonical_transaction__status="voided")
        .order_by("created_at")
    )
    for row in rows.iterator():
        Plan.objects.using(database).get_or_create(
            purchase_id=row.canonical_transaction_id,
            defaults={"user_id": row.user_id, "months": min(row.installment_months, 60)},
        )


class Migration(migrations.Migration):
    dependencies = [
        ("reconciliation", "0003_installment_plans"),
        ("observations", "0008_card_statement"),
        ("financial_accounts", "0003_financialaccount_identifier_blind_index_and_more"),
    ]

    operations = [migrations.RunPython(create_plans, migrations.RunPython.noop)]
