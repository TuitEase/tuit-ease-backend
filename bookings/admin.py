from django.contrib import admin

from .models import Booking, Student, Attendance

admin.site.register([Booking, Student, Attendance])