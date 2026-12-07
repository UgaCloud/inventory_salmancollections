import sys

from .general import *
from decouple import config


DEBUG = False

ALLOWED_HOSTS = [
    "salmancollections.com",
    "www.salmancollections.com",
    "mail.salmancollections.com",
    "127.0.0.1",
    "localhost",
]

SECRET_KEY = config('SECRET_KEY', default='django-insecure-dev-key-change-in-production-!@#$%^&*()')

INTERNAL_IPS = [
    "127.0.0.1",
]

RUNNING_TESTS = len(sys.argv) > 1 and sys.argv[1] == 'test'

def show_toolbar(request):
    return False

DEBUG_TOOLBAR_CONFIG = {
  "SHOW_TOOLBAR_CALLBACK" : show_toolbar,
  # Allow `manage.py test` to run; the toolbar is disabled above during tests
  "IS_RUNNING_TESTS": False,
}

# Database
# https://docs.djangoproject.com/en/4.2/ref/settings/#databases

DATABASES = {
    'default': {
        # 'ENGINE': 'django.db.backends.sqlite3',
        # 'NAME': BASE_DIR / 'db.sqlite3',
        
        'ENGINE': 'django.db.backends.mysql',
        'NAME': 'salmvbej_inventory',
        'USER': 'salmvbej_user',
        'PASSWORD': config('DB_PASSWORD'),
        'HOST': 'localhost',
        'PORT': '3306',
    }
}
