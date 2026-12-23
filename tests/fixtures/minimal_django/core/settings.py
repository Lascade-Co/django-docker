"""Smallest Django project for image smoke tests. Synthetic values only."""
SECRET_KEY = 'synthetic-smoke-key-not-secret'
DEBUG = False
ALLOWED_HOSTS = ['*']
ROOT_URLCONF = 'core.urls'
INSTALLED_APPS = []
MIDDLEWARE = ['django.middleware.common.CommonMiddleware']
DATABASES = {}
# Real projects do this through a package __init__ or a helper: something imported here reads the settings while they are
# still loading. Django replaces that partial object once loading ends.
from django.conf import settings as _early  # noqa: E402

_early.DEBUG
USE_TZ = True
LATE_SETTING = 'set after something read the settings'
