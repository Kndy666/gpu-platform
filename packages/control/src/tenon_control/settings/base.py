import yaml
from .database import database_settings
from django.utils.translation import gettext_lazy as tr
import os
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent
DATA_DIR = Path(os.environ.get("TENON_DATA", BASE_DIR.parent / "runtime"))
TENON_DATASET_ROOT = Path(os.environ.get("TENON_DATASET_ROOT", "/srv/tenon/datasets"))
DATA_DIR.mkdir(parents=True, exist_ok=True)
SECRET_KEY = os.environ.get("TENON_SECRET_KEY", "")
DEBUG = os.environ.get("TENON_DEBUG", "0") == "1"
if not SECRET_KEY:
    if not DEBUG and "test" not in __import__("sys").argv:
        raise RuntimeError("TENON_SECRET_KEY must be configured")
    SECRET_KEY = "development-only-do-not-deploy"
ALLOWED_HOSTS = os.environ.get("TENON_ALLOWED_HOSTS", "localhost,127.0.0.1,testserver").split(",")
INSTALLED_APPS = [
    "django.contrib.auth",
    "django.contrib.contenttypes",
    "django.contrib.sessions",
    "tenon_control.core.apps.ControlConfig",
    "tenon_control.core.accounts.apps.AccountsConfig",
    "tenon_control.core.quotas.apps.QuotasConfig",
    "tenon_control.core.requests.apps.RequestsConfig",
    "tenon_control.core.tasks.apps.TasksConfig",
    "tenon_control.core.nodes.apps.NodesConfig",
    "tenon_control.core.retention.apps.RetentionConfig",
    "tenon_control.core.sync.apps.SyncConfig",
    "tenon_control.core.audit.apps.AuditConfig",
    "tenon_control.core.events.apps.EventsConfig",
]
MIDDLEWARE = [
    "django.middleware.security.SecurityMiddleware",
    "django.contrib.sessions.middleware.SessionMiddleware",
    "django.middleware.common.CommonMiddleware",
    "django.middleware.csrf.CsrfViewMiddleware",
    "django.contrib.auth.middleware.AuthenticationMiddleware",
    "tenon_control.core.accounts.middleware.UserLocaleMiddleware",
    "django.middleware.clickjacking.XFrameOptionsMiddleware",
]
ROOT_URLCONF = "tenon_control.urls"
# Django Ninja renders the API documentation with this engine.
TEMPLATES = [{"BACKEND": "django.template.backends.django.DjangoTemplates"}]
WSGI_APPLICATION = "tenon_control.wsgi.application"
_configuration_path = os.environ.get("TENON_CONFIG")
_configuration = yaml.safe_load(Path(_configuration_path).read_text()) if _configuration_path else {}
DATABASES = {"default": database_settings(_configuration.get("control", {}).get("database", {}), DATA_DIR)}

AUTH_PASSWORD_VALIDATORS = [
    {"NAME": "django.contrib.auth.password_validation.MinimumLengthValidator"},
    {"NAME": "django.contrib.auth.password_validation.CommonPasswordValidator"},
]
LANGUAGE_CODE = _configuration.get("cluster", {}).get("default_language", "en")
LANGUAGES = [("en", "English"), ("zh-hans", tr("Simplified Chinese"))]
USE_I18N = True
TIME_ZONE = "Asia/Shanghai"
USE_TZ = True
DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"
LANGUAGE_COOKIE_NAME = "tenon_language"
SESSION_COOKIE_NAME = "tenon_session"
SESSION_COOKIE_HTTPONLY = True
SESSION_COOKIE_SAMESITE = "Lax"
SESSION_COOKIE_SECURE = os.environ.get("TENON_HTTPS", "1") == "1"
CSRF_COOKIE_NAME = "tenon_csrf"
CSRF_COOKIE_SAMESITE = "Lax"
CSRF_COOKIE_SECURE = SESSION_COOKIE_SECURE
CSRF_HEADER_NAME = "HTTP_X_TENON_CSRF_TOKEN"
SECURE_CONTENT_TYPE_NOSNIFF = True
SECURE_PROXY_SSL_HEADER = ("HTTP_X_FORWARDED_PROTO", "https")
CSRF_TRUSTED_ORIGINS = list(filter(None, os.environ.get("TENON_CSRF_TRUSTED_ORIGINS", "").split(",")))
X_FRAME_OPTIONS = "DENY"
FILE_UPLOAD_MAX_MEMORY_SIZE = 1024 * 1024
DATA_UPLOAD_MAX_MEMORY_SIZE = 8 * 1024 * 1024
LOGGING = {
    "version": 1,
    "disable_existing_loggers": False,
    "handlers": {"console": {"class": "logging.StreamHandler"}},
    "root": {"handlers": ["console"], "level": "INFO"},
}
AUTHENTICATION_BACKENDS = ["tenon_control.core.accounts.backend.SlotBackend"]

LOCALE_PATHS = [BASE_DIR / "locale"]

MIGRATION_MODULES = {"tenon_" + domain: None for domain in ["core", "accounts", "quotas", "requests", "tasks", "nodes", "retention", "sync", "audit", "events"]}
TENON_SKILL_DIRECTORY = os.environ.get(
    "TENON_SKILL_DIRECTORY", str(BASE_DIR / "agent-skill/tenon")
)
