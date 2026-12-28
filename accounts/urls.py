from django.urls import include, path
from rest_framework.authtoken.views import obtain_auth_token
from rest_framework.routers import DefaultRouter

from accounts.views import (
    ActivityView,
    AnnouncementTestView,
    AnnouncementView,
    CSRFTokenView,
    InvitationViewSet,
    LoginView,
    LogoutView,
    MeView,
    NotificationViewSet,
    SelfViewSet,
    UserViewSet,
    WebPushSubscriptionTestView,
    WebPushSubscriptionView,
)

app_name = 'accounts'

router = DefaultRouter()
router.register('users', UserViewSet, basename='user')
router.register('self', SelfViewSet, basename='self')
router.register('notifications', NotificationViewSet, basename='notification')
router.register('invitations', InvitationViewSet, basename='invitation')

urlpatterns = [
    path('csrf/', CSRFTokenView.as_view(), name='csrf'),
    path('login/', LoginView.as_view(), name='login'),
    path('logout/', LogoutView.as_view(), name='logout'),
    path('token/', obtain_auth_token, name='token'),
    path('me/', MeView.as_view(), name='me'),
    path('activity/', ActivityView.as_view(), name='activity'),
    path('announcements/', AnnouncementView.as_view(), name='announcements'),
    path('announcements/test/', AnnouncementTestView.as_view(), name='announcements-test'),
    path(
        'push-subscriptions/',
        WebPushSubscriptionView.as_view(),
        name='push-subscriptions',
    ),
    path(
        'push-subscriptions/test/',
        WebPushSubscriptionTestView.as_view(),
        name='push-subscriptions-test',
    ),
    path('', include(router.urls)),
]
