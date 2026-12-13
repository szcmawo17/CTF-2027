"""Ordinary persistent installation. No project .env or development database."""
import hashlib
import os

from .local_storage import directory
from .settings import *  # noqa: F403

LOCAL_HOME = directory()
MANAGED_ACCESS = True
DEBUG = False
ALLOWED_HOSTS = ["127.0.0.1", "localhost"]
DATABASES = {"default": {"ENGINE": "django.db.backends.sqlite3", "NAME": LOCAL_HOME / "platform.sqlite3"}}
CHECKER_KEY_FILE = LOCAL_HOME / "checker.key"
_suffix = hashlib.sha256(str(LOCAL_HOME).encode()).hexdigest()[:12]
SESSION_COOKIE_NAME = f"ctf_session_{_suffix}"
CSRF_COOKIE_NAME = f"ctf_csrf_{_suffix}"
SESSION_COOKIE_SAMESITE = "Strict"
CSRF_COOKIE_SAMESITE = "Strict"
DATA_UPLOAD_MAX_MEMORY_SIZE = 128 * 1024
TRAINING_IMAGE = os.environ.get("CTF_TRAINING_IMAGE", "")
