from decimal import Decimal

from django.conf import settings
from django.db import migrations


def backfill_platform_percent(apps, schema_editor):
    """Freeze the current rate on classes that were already live before snapshots existed.

    Without this, the first edit to an old published class would lock in whatever
    the rate happens to be on that day instead of the rate it was sold at.
    """
    ClassEvent = apps.get_model("classes", "ClassEvent")
    rate = Decimal(str(getattr(settings, "PLATFORM_FEE_PERCENT", "0")))
    ClassEvent.objects.filter(
        is_published=True, price__gt=0, platform_percent__isnull=True
    ).update(platform_percent=rate)


class Migration(migrations.Migration):
    dependencies = [
        ("classes", "0003_classevent_group_link_classevent_platform_percent"),
    ]

    operations = [
        migrations.RunPython(backfill_platform_percent, migrations.RunPython.noop),
    ]
