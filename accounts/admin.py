import uuid

from django.contrib import admin, messages
from django.contrib.admin.widgets import AdminTextareaWidget, AdminTextInputWidget
from django.contrib.auth.admin import UserAdmin
from django import forms
from django.core.exceptions import PermissionDenied
from django.http import HttpResponseRedirect
from django.template.response import TemplateResponse
from django.urls import path, reverse
from django.utils import timezone

from accounts.models import CodexToken, Notification, User, WebPushSubscription
from accounts.tasks import queue_announcement, send_announcement
from origo.admin import site

site.register(User, UserAdmin)


class AnnouncementForm(forms.Form):
    domain = forms.ChoiceField(
        label='Avsändare',
        choices=[
            (value, 'Origo (syns i alla appar)' if value == Notification.ORIGO else label)
            for value, label in Notification.DOMAIN_CHOICES
        ],
        help_text='Notisen går till alla aktiva användare, oavsett avsändare.',
    )
    title = forms.CharField(label='Rubrik', max_length=100, widget=AdminTextInputWidget)
    text = forms.CharField(label='Text', widget=AdminTextareaWidget)
    url = forms.URLField(
        label='Länk',
        max_length=500,
        required=False,
        widget=forms.URLInput(attrs={'class': 'vURLField'}),
        help_text='Valfri. Utan länk öppnar notisen avsändarens startsida.',
    )
    send_email = forms.BooleanField(
        label='Mejla dem som inte har push',
        required=False,
    )

    def clean_text(self):
        return self.cleaned_data['text'].replace('\r\n', '\n')


@admin.register(Notification, site=site)
class NotificationAdmin(admin.ModelAdmin):
    list_display = ['user', 'domain', 'message', 'is_read', 'created_at', 'sent_by']
    list_filter = ['domain', 'is_read']
    search_fields = ['message', 'user__username', 'user__email']

    def get_urls(self):
        return [
            path(
                'utskick/',
                self.admin_site.admin_view(self.announce_view),
                name='accounts_notification_announce',
            ),
            *super().get_urls(),
        ]

    def announce_view(self, request):
        """Write an announcement, test it on yourself, confirm it and send it."""
        if not request.user.is_superuser:
            raise PermissionDenied

        form = AnnouncementForm(request.POST or None)
        # The button pressed; "_edit" only shows the filled-in form again.
        step = next((name for name in ('_test', '_confirm', '_send') if name in request.POST), None)
        if step and form.is_valid():
            if step == '_test':
                send_announcement.enqueue(
                    **form.cleaned_data,
                    sent_by_pk=request.user.pk,
                    recipient_pk=request.user.pk,
                )
                messages.success(request, 'Testet är på väg till dig.')
            elif step == '_confirm':
                return self._announce_response(
                    request,
                    'confirm',
                    form,
                    title='Bekräfta utskicket',
                    sender=dict(form.fields['domain'].choices)[form.cleaned_data['domain']],
                    recipient_count=User.objects.filter(is_active=True).count(),
                    key=uuid.uuid4().hex,
                )
            else:
                return self._send_announcement(request, form)
        return self._announce_response(request, 'form', form, title='Nytt utskick')

    def _send_announcement(self, request, form):
        key = request.POST.get('key', '')
        if queue_announcement(key, **form.cleaned_data, sent_by_pk=request.user.pk):
            messages.success(request, 'Utskicket är på väg till alla aktiva användare.')
        else:
            messages.warning(request, 'Utskicket är redan skickat och skickades inte igen.')
        return HttpResponseRedirect(reverse('admin:accounts_notification_changelist'))

    def _announce_response(self, request, template, form, **context):
        return TemplateResponse(
            request,
            f'admin/accounts/notification/announce_{template}.html',
            {
                **self.admin_site.each_context(request),
                'opts': self.opts,
                'form': form,
                **context,
            },
        )


@admin.register(WebPushSubscription, site=site)
class WebPushSubscriptionAdmin(admin.ModelAdmin):
    list_display = ('user', 'tenant', 'is_active', 'created_at')
    list_filter = ('is_active', 'tenant')
    search_fields = ('user__username', 'user__email', 'endpoint')
    readonly_fields = ('created_at', 'last_success_at')


class CodexTokenIssueForm(forms.Form):
    user = forms.ModelChoiceField(queryset=User.objects.all())
    label = forms.CharField(max_length=100, initial='Codex')
    expires_at = forms.DateTimeField(required=False)


@admin.register(CodexToken, site=site)
class CodexTokenAdmin(admin.ModelAdmin):
    list_display = ['label', 'user', 'created_at', 'expires_at', 'revoked_at', 'last_used_at']
    list_filter = ['expires_at', 'revoked_at']
    search_fields = ['label', 'user__username', 'user__email']
    readonly_fields = ['user', 'token_hash', 'created_at', 'revoked_at', 'last_used_at']
    fields = ['user', 'label', 'token_hash', 'created_at', 'expires_at', 'revoked_at', 'last_used_at']
    actions = ['revoke_tokens']

    @admin.action(description='Revoke selected Codex tokens')
    def revoke_tokens(self, request, queryset):
        revoked = queryset.filter(revoked_at__isnull=True).update(revoked_at=timezone.now())
        self.message_user(request, f'Revoked {revoked} token(s).')

    def has_delete_permission(self, request, obj=None):
        return False

    def add_view(self, request, form_url='', extra_context=None):
        if not self.has_add_permission(request):
            raise PermissionDenied

        if request.method == 'POST':
            form = CodexTokenIssueForm(request.POST)
            if form.is_valid():
                token, plaintext_token = CodexToken.issue(
                    form.cleaned_data['user'],
                    label=form.cleaned_data['label'],
                    expires_at=form.cleaned_data['expires_at'],
                )
                self.log_addition(request, token, [])
                response = TemplateResponse(
                    request,
                    'admin/accounts/codextoken/issued.html',
                    {
                        **self.admin_site.each_context(request),
                        'opts': self.opts,
                        'title': 'Codex token issued',
                        'token': token,
                        'plaintext_token': plaintext_token,
                    },
                )
                response['Cache-Control'] = 'no-store'
                return response
        else:
            form = CodexTokenIssueForm()

        context = {
            **self.admin_site.each_context(request),
            'opts': self.opts,
            'title': 'Issue Codex token',
            'form': form,
        }
        return TemplateResponse(request, 'admin/accounts/codextoken/issue_form.html', context)
