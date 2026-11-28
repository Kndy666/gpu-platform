from django.apps import AppConfig


class RetentionConfig(AppConfig):
    name = 'tenon_control.core.retention'
    label = 'platform_retention'
    default_auto_field = 'django.db.models.BigAutoField'
