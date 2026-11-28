"""Portable settings with a fresh database and no deployment configuration."""

import os
import tempfile
from pathlib import Path

_test_directory = tempfile.TemporaryDirectory(prefix="control-tests-")
os.environ["TENON_DATA"] = _test_directory.name
os.environ["DJANGO_SECRET_KEY"] = "test-key"
os.environ["DJANGO_DEBUG"] = "1"
os.environ["TENON_HTTPS"] = "0"
from .base import *  # noqa: E402,F403

DATABASES = {"default": {"ENGINE": "django.db.backends.sqlite3", "NAME": ":memory:"}}
PASSWORD_HASHERS = ["django.contrib.auth.hashers.MD5PasswordHasher"]
TENON_DATASET_ROOT = Path(_test_directory.name) / "datasets"
TENON_DATASET_ROOT.mkdir()

TENON_CLUSTER_CONFIG = {"hosts": {"main": {"roles": ["control", "node"]}}}
