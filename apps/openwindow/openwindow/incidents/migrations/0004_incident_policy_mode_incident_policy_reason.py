# Generated for the sentinel-ops-v3 change.

from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('incidents', '0003_incident_raw_log_incident_roi'),
    ]

    operations = [
        migrations.AddField(
            model_name='incident',
            name='policy_mode',
            field=models.CharField(
                blank=True,
                choices=[
                    ('AUTO', 'Auto'),
                    ('APPROVAL_REQUIRED', 'Approval Required'),
                    ('MANUAL_REVIEW', 'Manual Review'),
                ],
                help_text=(
                    "The policy gate's decision at ingest time "
                    "(sentinel-ops-v3): AUTO / APPROVAL_REQUIRED / "
                    "MANUAL_REVIEW; null for incidents ingested before v3"
                ),
                max_length=20,
                null=True,
            ),
        ),
        migrations.AddField(
            model_name='incident',
            name='policy_reason',
            field=models.TextField(
                blank=True,
                help_text=(
                    "The gate's reason text for the decision "
                    "(sentinel-ops-v3); null when the ingest payload "
                    "carried none"
                ),
                null=True,
            ),
        ),
    ]