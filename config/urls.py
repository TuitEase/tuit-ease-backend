from django.contrib import admin
from django.urls import include, path
from rest_framework.routers import DefaultRouter

from bookings import views as booking_views
from classes import views as class_views
from payments import views as payment_views
from reminders import views as reminder_views

router = DefaultRouter()
router.register("host/classes", class_views.ClassEventViewSet, basename="host-classes")

urlpatterns = [
    path("admin/", admin.site.urls),
    path("api/", include("hosts.urls")),
    path("api/", include(router.urls)),
    # host: bookings and operations
    path("api/host/classes/<int:pk>/bookings/", booking_views.class_bookings),
    path("api/host/bookings/<int:pk>/mark-paid/", booking_views.mark_paid),
    path("api/host/bookings/<int:pk>/remind/", booking_views.remind_now),
    path("api/host/bookings/<int:pk>/cancel/", booking_views.cancel),
    path("api/host/sessions/<int:session_id>/attendance/", booking_views.mark_attendance),
    path("api/host/dashboard/", booking_views.dashboard),
    path("api/host/messages/summary/", reminder_views.messages_summary),
    path("api/host/messages/issues/", reminder_views.messages_issues),
    path("api/host/messages/activity/", reminder_views.messages_activity),
    path("api/host/messages/previews/", reminder_views.messages_previews),
    path("api/host/messages/<int:pk>/retry/", reminder_views.retry_message),
    path("api/host/messages/<int:pk>/handled/", reminder_views.handle_message),
    path("api/host/classes/<int:pk>/announcement/preview/", reminder_views.announcement_preview),
    path("api/host/students/<int:pk>/", booking_views.student_detail),
    path("api/host/students/<int:pk>/bookings/", booking_views.student_bookings),
    path("api/host/students/<int:pk>/payments/", booking_views.student_payment),
    path("api/host/students/<int:pk>/messages/", booking_views.student_messages),
    path("api/host/remiders/<int:pk>/send/", reminder_views.retry_message),
    path("api/host/reminders/<int:pk>/send/", reminder_views.retry_message),
    path("api/host/reminders/<int:pk>/mark-handled/", reminder_views.handle_message),
    path("api/host/payments/", payment_views.payment_detail),
    path("api/host/payments/classes/", payment_views.payment_detail_cls_by_cls),
    path("api/host/payments/pending/", payment_views.pending_payment_detail),
    path("api/host/payments/stats/", payment_views.stats),
    path("api/host/fee-preview/", payment_views.fee_preview_view),

    # public: pricing
    path("api/public/pricing/", payment_views.pricing_view),

    # public: students
    path("api/public/classes/<slug:slug>/", class_views.public_class),
    path("api/public/classes/<slug:slug>/book/", class_views.public_book),
    path("api/public/bookings/<uuid:reference>/", booking_views.public_booking),
    path("api/public/bookings/<uuid:reference>/pay/", booking_views.public_pay),
    path("api/public/bookings/<uuid:reference>/calendar.ics", booking_views.public_booking_calendar),
    path("api/public/payments/verify/", payment_views.verify_payment),
    # webhooks
    path("api/webhooks/paystack/", payment_views.paystack_webhook),
    path("api/webhooks/whatsapp/", reminder_views.whatsapp_webhook),
]
