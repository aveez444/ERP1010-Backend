from django.apps import AppConfig


class FieldServiceConfig(AppConfig):
    default_auto_field = 'django.db.models.BigAutoField'
    name = 'apps.field_service'
    verbose_name = 'Field Service Tracking'

    def ready(self):
        import apps.field_service.signals  # noqa: F401
