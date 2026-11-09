from rest_framework import serializers
from django.contrib.auth import get_user_model, authenticate
from rest_framework.decorators import api_view, permission_classes, throttle_classes
from rest_framework.throttling import ScopedRateThrottle
from rest_framework.permissions import AllowAny, IsAdminUser
from rest_framework.response import Response
from rest_framework.authtoken.models import Token
from django.db.models import Count, Q
from django.utils import timezone

from hosts.models import Host
from bookings.models import Booking
from payments.models import Payment
from reminders.models import Reminder
from bookings.services import paginate_queryset
from .services import admin_summary

User = get_user_model()

class AuthThrottle(ScopedRateThrottle):
    scope = "auth"


class AdminHostSerializer(serializers.ModelSerializer):
    email = serializers.EmailField(source='user.email')
    stats = serializers.SerializerMethodField()
    class Meta:
        model = Host
        fields = [
            'id', "business_name", "email", "whatsapp_number", 
            "host_type", "onboarded_at", "suspended", "stats"
        ]

    def get_stats(self, obj):

        past_week = timezone.now() - timezone.timedelta(days=7)
        require_attention = {}
        if not obj.payout_ready:
            require_attention['bank_details_missions'] = 1
        classes = obj.classes.values_list('pk', flat=True)
        bookings = Booking.objects.filter(class_event__in=classes)
        admin_attention = bookings.aggregate(
            recent_failed_payments=Count(
                "payments",
                filter=Q(payments__status=Payment.Status.FAILED, created_at__gte=past_week)
            ),
            recent_failed_reminders=Count(
                "reminders",
                filter=Q(reminders__status__in=[Reminder.Status.FAILED, Reminder.Status.SKIPPED])
            )
        )
        if admin_attention['recent_failed_payments'] > 0:
            require_attention['payments_failed'] = admin_attention['recent_failed_payments']
        if admin_attention['recent_failed_reminders'] > 0:
            require_attention['message_failed'] = admin_attention["recent_failed_reminders"]

        return {
            "classes": classes.count(),
            "students": bookings.count(),
            "needs_attention": require_attention or None

        }

    
class AdminLoginSerializer(serializers.Serializer):
    email = serializers.EmailField(required=True)
    password =  serializers.CharField(required=True)

    def validate(self, attrs):
        if not User.objects.filter(email=attrs.get("email", ""), is_superuser=True, is_staff=True).exists():
            raise serializers.ValidationError("Invalid email or password")
        return super().validate(attrs)

def _session_paylaod(user):
    token, created = Token.objects.get_or_create(user=user)
    return {
        "token": token.key,
        "is_admin": user.is_superuser and user.is_staff,
        "username": user.username,
        "email": user.email
    }

@api_view(['post'])
@permission_classes([AllowAny])
@throttle_classes([ScopedRateThrottle])
def admin_login(request):
    se = AdminLoginSerializer(data=request.data)
    se.is_valid(raise_exception=True)
    email = se.validated_data.get("email").strip()
    password  = se.validated_data.get("password", "") 
    try:
        user = User.objects.filter(email=email).first()
        if user is None or not user.is_superuser or not user.is_staff:
            return Response({"detail": "Invalid email or password"}, status=400)
        if not user.check_password(password):
            return Response({'detail': "Invalid email or password"})
    except Exception as e:
        return Response({"detail": "Invalid email or password"}, status=400)
    
    return Response(_session_paylaod(user=user))


@api_view(['get'])
@permission_classes([IsAdminUser])
def admin_stats(request):
    summary = admin_summary()
    return Response(summary)

@api_view(['GET'])
@permission_classes([IsAdminUser])
def admin_host_stats(request):
    hosts = (
        Host.objects.select_related("user").prefetch_related("classes") 
    )
    return paginate_queryset(request, AdminHostSerializer, hosts)


@api_view(['patch'])
@permission_classes([IsAdminUser])
def admin_host_suspend(request, pk):
    host = Host.objects.filter(pk=pk).first()
    if not host:
        return Response({"detail": "Host not found"}, status=404)
    host.suspended = not host.suspended
    host.save()
    return Response({"suspended": host.suspended})
    