"""Used by demo.py with a fresh private directory and an ephemeral Django key."""
import os
import hashlib
from pathlib import Path

from .settings import *  # noqa: F403

DEMO_DIR = Path(os.environ["CTF_DEMO_DIR"]).resolve(strict=True)
if not DEMO_DIR.is_dir() or DEMO_DIR.is_relative_to(BASE_DIR):
    raise ValueError("Demo storage must be outside the repository")
DATABASES = {"default": {"ENGINE": "django.db.backends.sqlite3", "NAME": DEMO_DIR / "demo.sqlite3"}}
_cookie_suffix = hashlib.sha256(str(DEMO_DIR).encode()).hexdigest()[:12]
SESSION_COOKIE_NAME = f"ctf_demo_session_{_cookie_suffix}"
CSRF_COOKIE_NAME = f"ctf_demo_csrf_{_cookie_suffix}"
CHECKER_KEY_FILE = DEMO_DIR / "checker.key"
DEBUG = False
ALLOWED_HOSTS = ["127.0.0.1", "localhost", "testserver"]
