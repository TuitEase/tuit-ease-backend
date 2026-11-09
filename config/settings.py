"""Django settings for TuitEase, a class and workshop automation platform."""

import os
import dj_database_url
from pathlib import Path

from dotenv import load_dotenv

BASE_DIR = Path(__file__).resolve().parent.parent
load_dotenv(BASE_DIR / ".env")

def env(name, default=""):
    return os.environ.get(name, default)

def get_debug(env: str) -> bool:
    if not env:
        return True
    return True if env == "True" else False 


SECRET_KEY = env("DJANGO_SECRET_KEY", "")
DEBUG = get_debug(env("DJANGO_DEBUG", "True"))
ALLOWED_HOSTS = [h for h in env("DJANGO_ALLOWED_HOSTS", "*").split(",") if h]

INSTALLED_APPS = [
    "django.contrib.admin",
    "django.contrib.auth",
    "django.contrib.contenttypes",
    "django.contrib.sessions",
    "django.contrib.messages",
    "django.contrib.staticfiles",
    "rest_framework",
    "rest_framework.authtoken",
    'corsheaders',
    "hosts",
    "classes",
    "bookings",
    "payments",
    "reminders",
    "admin"
]

MIDDLEWARE = [
    "django.middleware.security.SecurityMiddleware",
    'corsheaders.middleware.CorsMiddleware',
    "django.contrib.sessions.middleware.SessionMiddleware",
    "django.middleware.common.CommonMiddleware",
    "django.middleware.csrf.CsrfViewMiddleware",
    "django.contrib.auth.middleware.AuthenticationMiddleware",
    "django.contrib.messages.middleware.MessageMiddleware",
    "django.middleware.clickjacking.XFrameOptionsMiddleware",
]


CORS_ALLOWED_ORIGINS = [
    "https://tuit-ease-frontend.vercel.app"
]

CORS_ALLOW_METHODS = [
    "DELETE",
    "GET",
    "OPTIONS",
    "PATCH",
    "POST",
    "PUT",
]

CORS_ALLOW_HEADERS = [
    "accept",
    "authorization",
    "content-type",
    "origin",
    "x-csrftoken",
    "x-requested-with",
]

CORS_ALLOW_CREDENTIALS = False


ROOT_URLCONF = "config.urls"

TEMPLATES = [
    {
        "BACKEND": "django.template.backends.django.DjangoTemplates",
        "DIRS": [],
        "APP_DIRS": True,
        "OPTIONS": {
            "context_processors": [
                "django.template.context_processors.request",
                "django.contrib.auth.context_processors.auth",
                "django.contrib.messages.context_processors.messages",
            ],
        },
    },
]

WSGI_APPLICATION = "config.wsgi.application"

# Database: PostgreSQL when DATABASE_URL-style vars are set, SQLite for local dev and tests.
if env("POSTGRES_DB"):
    DATABASES = {
    'default': dj_database_url.config(
        default=os.getenv("POSTGRES_DB"),
        ssl_require=True, conn_max_age=0
    )
}
else:
    DATABASES = {
        "default": {
            "ENGINE": "django.db.backends.sqlite3",
            "NAME": BASE_DIR / "db.sqlite3",
        }
    }

AUTH_PASSWORD_VALIDATORS = [
    {"NAME": "django.contrib.auth.password_validation.UserAttributeSimilarityValidator"},
    {"NAME": "django.contrib.auth.password_validation.MinimumLengthValidator"},
    {"NAME": "django.contrib.auth.password_validation.CommonPasswordValidator"},
    {"NAME": "django.contrib.auth.password_validation.NumericPasswordValidator"},
]

LANGUAGE_CODE = "en-us"
TIME_ZONE = "Africa/Lagos"
USE_I18N = True
USE_TZ = True

STATIC_URL = "static/"
STATIC_ROOT = BASE_DIR / "staticfiles"
DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"

if DEBUG:
    EMAIL_BACKEND = env("EMAIL_BACKEND", "django.core.mail.backends.console.EmailBackend")
    EMAIL_HOST = env("EMAIL_HOST", "localhost")
    EMAIL_PORT = int(env("EMAIL_PORT", "25"))
    EMAIL_HOST_USER = env("EMAIL_HOST_USER")
    EMAIL_HOST_PASSWORD = env("EMAIL_HOST_PASSWORD")
    EMAIL_USE_TLS = env("EMAIL_USE_TLS", "0") == "1"
    EMAIL_USE_SSL = env("EMAIL_USE_SSL", "0") == "1"
    DEFAULT_FROM_EMAIL = env("DEFAULT_FROM_EMAIL", "TuitEase <no-reply@tuitease.app>")
else:
    EMAIL_BACKEND = 'anymail.backends.brevo.EmailBackend'
    FROM_EMAIL = "ogennaisrael@gmail.com"
    ANYMAIL = {
        "BREVO_API_KEY": env("EMAIL_API_KEY")
    }

REST_FRAMEWORK = {
    "DEFAULT_AUTHENTICATION_CLASSES": [
        "rest_framework.authentication.TokenAuthentication",
        # "rest_framework.authentication.SessionAuthentication",
    ],
    "DEFAULT_PERMISSION_CLASSES": ["rest_framework.permissions.IsAuthenticated"],
    "DEFAULT_THROTTLE_CLASSES": ["rest_framework.throttling.ScopedRateThrottle"],
    "DEFAULT_THROTTLE_RATES": {"public_booking": "20/min", "auth": "10/min"},
}

# Celery
CELERY_BROKER_URL = env("REDIS_URL", "redis://localhost:6379/0")
CELERY_RESULT_BACKEND = env("REDIS_URL", "redis://localhost:6379/0")
CELERY_TIMEZONE = TIME_ZONE
CELERY_TASK_ALWAYS_EAGER = env("CELERY_EAGER", "0") == "1"
CELERY_BEAT_SCHEDULE = {
    "dispatch-due-reminders": {
        "task": "reminders.tasks.dispatch_due_reminders",
        "schedule": 60.0,
    },
    "send-host-daily-summaries": {
        "task": "reminders.tasks.send_host_daily_summaries",
        "schedule": 3600.0,  # runs hourly; each host is sent once, at their chosen hour
    },
    "send-installment-reminders": {
        "task": "payments.tasks.send_installment_reminders",
        "schedule": 3600.0,
    },
}

# Paystack
PAYSTACK_SECRET_KEY = env("PAYSTACK_SECRET_KEY", "")
PAYSTACK_BASE_URL = "https://api.paystack.co"
PAYSTACK_CALLBACK_URL = env("PAYSTACK_CALLBACK_URL", "http://localhost:3000/booking/complete")

# Share of each payment kept by the platform when paying hosts out through Paystack subaccounts
PLATFORM_FEE_PERCENT = env("PLATFORM_FEE_PERCENT", "0")

# Google sign-in (OAuth client ID from Google Cloud console)
GOOGLE_CLIENT_ID = env("GOOGLE_CLIENT_ID", "")

# Messaging providers: "console" logs messages (dev/tests); swap for real providers in production.
WHATSAPP_PROVIDER = env("WHATSAPP_PROVIDER", "console")
SMS_PROVIDER = env("SMS_PROVIDER", "console")
WHATSAPP_API_TOKEN = env("WHATSAPP_API_TOKEN", "")
WHATSAPP_PHONE_NUMBER_ID = env("WHATSAPP_PHONE_NUMBER_ID", "")
WHATSAPP_VERIFY_TOKEN = env("WHATSAPP_VERIFY_TOKEN", "")
WHATSAPP_PAYMENT_TEMPLATE_APPROVED = env("WHATSAPP_PAYMENT_TEMPLATE_APPROVED", "0") == "1"
WHATSAPP_PAYMENT_TEMPLATE_NAME = env("WHATSAPP_PAYMENT_TEMPLATE_NAME", "")
WHATSAPP_PAYMENT_TEMPLATE_LANGUAGE = env("WHATSAPP_PAYMENT_TEMPLATE_LANGUAGE", "en")
SMS_API_KEY = env("SMS_API_KEY", "")
SMS_SENDER_ID = env("SMS_SENDER_ID", "TuitEase")

DEFAULT_COUNTRY_CALLING_CODE = "234"

# Where students land to pay or manage a booking (the Next.js app)
FRONTEND_URL = env("FRONTEND_URL", "http://localhost:3000")

# Pending (unpaid) bookings hold a seat for this long before it is released
BOOKING_HOLD_MINUTES = int(env("BOOKING_HOLD_MINUTES", "60"))

MESSAGE_CAP_PER_DAY = int(env("MESSAGE_CAP_PER_DAY", "250"))