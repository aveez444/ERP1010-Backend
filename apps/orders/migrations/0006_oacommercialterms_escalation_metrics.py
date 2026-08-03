from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('orders', '0005_oacommercialterms_cost_over_run_and_more'),
    ]

    operations = [
        migrations.AddField(
            model_name='oacommercialterms',
            name='escalation_metrics',
            field=models.JSONField(blank=True, default=list),
        ),
    ]
