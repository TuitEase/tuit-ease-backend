from django.contrib import admin

from .models import ClassEvent, Session

admin.site.register([ClassEvent, Session])