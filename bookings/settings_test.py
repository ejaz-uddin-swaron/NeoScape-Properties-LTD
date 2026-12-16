"""
Isolated settings for running the test suite.

Usage:
    python manage.py test --settings=bookings.settings_test

Forces an in-memory SQLite database regardless of DB_* variables in the
environment or `.env`, so tests and migrations can never touch the shared
database. Also pins Supabase/JWT settings to local test values.
"""

import os

# Provide a throwaway SECRET_KEY before base settings load if none is set.
os.environ.setdefault('SECRET_KEY', 'test-only-insecure-secret-key')

from .settings import *  # noqa: E402,F401,F403

DEBUG = False

DATABASES = {
    'default': {
        'ENGINE': 'django.db.backends.sqlite3',
        'NAME': ':memory:',
        'TEST': {'NAME': ':memory:'},
    }
}

# Local, deterministic JWT verification for tests (HS256 + shared secret).
SUPABASE_URL = 'https://test-project.supabase.co'
SUPABASE_JWT_SECRET = 'test-supabase-jwt-secret-for-unit-tests-only'
SUPABASE_JWT_AUDIENCE = 'authenticated'
SUPABASE_SERVICE_ROLE_KEY = ''

ACCOUNTS_DEFAULT_ROLE = 'tenant'

# No HTTPS redirect / secure-cookie behaviour inside the test client.
SECURE_SSL_REDIRECT = False
SESSION_COOKIE_SECURE = False
CSRF_COOKIE_SECURE = False

STORAGES = {
    'default': {'BACKEND': 'django.core.files.storage.InMemoryStorage'},
    'staticfiles': {'BACKEND': 'django.contrib.staticfiles.storage.StaticFilesStorage'},
}

EMAIL_BACKEND = 'django.core.mail.backends.locmem.EmailBackend'
PASSWORD_HASHERS = ['django.contrib.auth.hashers.MD5PasswordHasher']

REDIS_URL = ''
CACHES = {
    'default': {
        'BACKEND': 'django.core.cache.backends.locmem.LocMemCache',
        'LOCATION': 'neoscape-test-cache',
    }
}
