from django.urls import include, path
from rest_framework.routers import DefaultRouter

from sigishund.views import NicknameViewSet, SiggePhotoViewSet, photo_of_the_day

app_name = "sigishund"

router = DefaultRouter()
router.register("photos", SiggePhotoViewSet, basename="photo")
router.register("nicknames", NicknameViewSet, basename="nickname")

urlpatterns = [
    path("photo-of-the-day/", photo_of_the_day, name="photo-of-the-day"),
    path("", include(router.urls)),
]
