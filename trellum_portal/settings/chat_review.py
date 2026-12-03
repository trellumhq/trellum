"""Explicit disposable Chat UI simulation; never an execution qualification."""
import ipaddress
import os
from django.core.exceptions import ImproperlyConfigured
from apps.core.demo_chat.identity import PROFILE_DATABASES
from .dev import *  # noqa: F401,F403

PROFILE = os.environ.get('TRELLUM_CHAT_REVIEW', '')
bind = os.environ.get('TRELLUM_BIND_ADDRESS', '')
try:
    address = ipaddress.ip_address(bind)
    allowed = address.version == 4 and (address.is_loopback or address in ipaddress.ip_network('192.168.0.0/16') or address in ipaddress.ip_network('10.0.0.0/8') or address in ipaddress.ip_network('172.16.0.0/12'))
except ValueError:
    allowed = False
if (PROFILE not in PROFILE_DATABASES
        or os.environ.get('TRELLUM_DEMO_PROJECT') != PROFILE or not allowed
        or DATABASES['default']['NAME'] != PROFILE_DATABASES.get(PROFILE)  # noqa: F405
        or DATABASES['default']['HOST'] != 'db'  # noqa: F405
        or str(DATA_DIR) != '/data'):  # noqa: F405
    raise ImproperlyConfigured('Chat simulation requires its dedicated demo project, private binding, database and volume.')
ALLOWED_HOSTS = [bind, 'localhost', '127.0.0.1']
INSTALLED_APPS = [*INSTALLED_APPS, 'apps.core.demo_chat.apps.ChatReviewConfig']  # noqa: F405
EMAIL_BACKEND = 'django.core.mail.backends.locmem.EmailBackend'
TRELLUM_ANALYSIS_ENABLED = False
TRELLUM_SANDBOX = 'docker'  # No general worker/socket exists in this profile.
# Exercise the existing native artifact audience contract in this disposable DB.
TRELLUM_REPORT_SCOPED_ACCESS_READY = True
