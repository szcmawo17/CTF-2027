"""Opt-in participant-only WSGI profile. Does not bind a socket or trust proxy headers."""
import os
import re

from django.core.exceptions import ImproperlyConfigured

from .local_settings import *  # noqa: F403


PRIVATE_HOST = os.environ.get("CTF_PRIVATE_HOST", "").lower()
if not re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.(?:test|internal|home\.arpa)", PRIVATE_HOST):
    raise ImproperlyConfigured("Set a single private DNS name such as arena.test, without scheme or port.")
ALLOWED_HOSTS = [PRIVATE_HOST]
MIDDLEWARE = [*MIDDLEWARE, "config.local_access.ParticipantEntry"]
SECURE_PROXY_SSL_HEADER = None
USE_X_FORWARDED_HOST = False
SESSION_COOKIE_NAME = "__Host-private-" + SESSION_COOKIE_NAME
CSRF_COOKIE_NAME = "__Host-private-" + CSRF_COOKIE_NAME
SESSION_COOKIE_SECURE = CSRF_COOKIE_SECURE = True
SECURE_REFERRER_POLICY = "same-origin"
