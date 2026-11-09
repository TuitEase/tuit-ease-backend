from hosts.models import Host
from classes.models import ClassEvent
from payments.models import Payment

from django.utils import timezone
from django.db.models import Sum    


def admin_summary(host=None, now=None):
    now = now or timezone.now()
    start_of_month = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    hosts = (
        Host.objects.select_related("user").values_list('id', 'onboarded_at')
    )
    host_ids = set(h[0] for h in hosts)

    payments = Payment.objects.filter(status=Payment.Status.SUCCESS).aggregate(
        collected_from_classes=Sum(
            "amount"
        ),
        platform_revenue=Sum(
            "platform_fee"
        )
    )
    return {
        "total_hosts": hosts.count(),
        "joined_this_month": hosts.filter(onboarded_at__gte=start_of_month).count(),
        "total_live_classes": ClassEvent.objects.filter(host_id__in=host_ids, sessions__starts_at__gt=now).count(),
        "platform_revenue": payments['platform_revenue'],
        "collected_from_classes": payments['collected_from_classes']
    }
