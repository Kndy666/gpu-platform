from django.apps import AppConfig


class SyncConfig(AppConfig):
    name = 'tenon_control.core.sync'
    label = 'tenon_sync'
    default_auto_field = 'django.db.models.BigAutoField'
