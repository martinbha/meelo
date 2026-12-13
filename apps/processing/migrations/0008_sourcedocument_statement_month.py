from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("processing", "0007_single_flight_document_jobs"),
    ]

    operations = [
        migrations.AddField(
            model_name="sourcedocument",
            name="statement_month",
            field=models.DateField(blank=True, null=True),
        ),
    ]
