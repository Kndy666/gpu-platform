from django.apps import AppConfig


class TasksConfig(AppConfig):
    name = 'tenon_control.core.tasks'
    label = 'tenon_tasks'
    default_auto_field = 'django.db.models.BigAutoField'
