from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("hosts", "0001_initial"),
    ]

    operations = [
        migrations.AddField(
            model_name="host",
            name="payout_bank_code",
            field=models.CharField(blank=True, max_length=16),
        ),
        migrations.AddField(
            model_name="host",
            name="payout_account_last4",
            field=models.CharField(blank=True, max_length=4),
        ),
    ]
