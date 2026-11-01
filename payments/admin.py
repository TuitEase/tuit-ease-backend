from django.contrib import admin

from .models import Payment, Installment


admin.site.register([Payment, Installment])