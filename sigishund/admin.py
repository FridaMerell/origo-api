from django.contrib import admin

from origo.admin import site
from sigishund.models import Nickname, SiggePhoto


@admin.register(SiggePhoto, site=site)
class SiggePhotoAdmin(admin.ModelAdmin):
    list_display = ("path", "uploaded_by", "created_at", "last_featured_on")


@admin.register(Nickname, site=site)
class NicknameAdmin(admin.ModelAdmin):
    list_display = ("name", "added_by", "created_at")
