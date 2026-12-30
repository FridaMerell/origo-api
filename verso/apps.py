from django.apps import AppConfig


class VersoConfig(AppConfig):
    default_auto_field = 'django.db.models.BigAutoField'
    name = 'verso'

    def ready(self):
        from verso import signals  # noqa: F401
