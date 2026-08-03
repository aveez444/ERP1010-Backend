from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('quotations', '0003_quotationterms_cost_over_run_and_more'),
    ]

    operations = [
        migrations.AddField(
            model_name='quotationterms',
            name='escalation_metrics',
            field=models.JSONField(blank=True, default=list),
        ),
    ]
