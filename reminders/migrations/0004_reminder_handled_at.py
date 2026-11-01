from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("reminders", "0003_reminder_message_body_alter_reminder_booking"),
    ]

    operations = [
        migrations.AddField(
            model_name="reminder",
            name="handled_at",
            field=models.DateTimeField(blank=True, null=True),
        ),
    ]
