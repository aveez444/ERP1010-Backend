from .base import *

DEBUG = True

ALLOWED_HOSTS = ["127.0.0.1", "localhost", "*"]

# Keep your local DB as is
# Each developer's own values come from their .env file (DB_NAME, DB_USER,
# DB_PASSWORD, DB_HOST, DB_PORT); the defaults below are used when .env has none.
DATABASES = {
    'default': {
        'ENGINE': 'django.db.backends.postgresql',
        'NAME': config('DB_NAME', default='global_erp_db'),
        'USER': config('DB_USER', default='postgres'),
        'PASSWORD': config('DB_PASSWORD', default='1'),
        'HOST': config('DB_HOST', default='localhost'),
        'PORT': config('DB_PORT', default='5432'),
    }
}

CORS_ALLOW_ALL_ORIGINS = True
X_FRAME_OPTIONS = 'ALLOWALL'
