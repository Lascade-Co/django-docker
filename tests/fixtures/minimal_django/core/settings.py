"""Smallest Django project for image smoke tests. Synthetic values only."""
SECRET_KEY = 'synthetic-smoke-key-not-secret'
DEBUG = False
ALLOWED_HOSTS = ['*']
ROOT_URLCONF = 'core.urls'
INSTALLED_APPS = []
MIDDLEWARE = ['django.middleware.common.CommonMiddleware']
DATABASES = {}
USE_TZ = True
