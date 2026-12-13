from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        (
            "categorization",
            "0003_remove_merchantalias_merchant_alias_user_alias_card_unique_and_more",
        ),
    ]

    operations = [
        migrations.AddField(
            model_name="category",
            name="monthly_budget_encrypted",
            field=models.TextField(blank=True),
        ),
    ]
