"""Disposable opt-in live OpenAI review on loopback with Docker-sandboxed report authoring."""
import os
from django.core.exceptions import ImproperlyConfigured
from .dev import *  # noqa: F401,F403

PROFILE = 'trellum-chat315-live-review'
if (os.environ.get('TRELLUM_CHAT_LIVE_REVIEW') != PROFILE
        or os.environ.get('TRELLUM_DEMO_PROJECT') != PROFILE
        or os.environ.get('TRELLUM_BIND_ADDRESS') != '127.0.0.1'
        or DATABASES['default']['NAME'] != 'trellum_chat315_live_review'  # noqa: F405
        or DATABASES['default']['HOST'] != 'db'  # noqa: F405
        or str(DATA_DIR) != '/data'):  # noqa: F405
    raise ImproperlyConfigured('Live Chat review requires its dedicated loopback project, database and volume.')
ALLOWED_HOSTS = ['127.0.0.1', 'localhost']
INSTALLED_APPS = [*INSTALLED_APPS, 'apps.core.live_chat_review.apps.LiveChatReviewConfig']  # noqa: F405
EMAIL_BACKEND = 'django.core.mail.backends.locmem.EmailBackend'
TRELLUM_ANALYSIS_ENABLED = True
TRELLUM_ANALYSIS_BACKEND = 'docker'
TRELLUM_PRIVATE_ANALYSIS_IMAGE = os.environ.get('TRELLUM_PRIVATE_ANALYSIS_IMAGE', 'trellum-chat315-live-review:dev')
TRELLUM_PRIVATE_ANALYSIS_MEMORY_MB = 512
TRELLUM_PRIVATE_ANALYSIS_CPUS = 1.0
TRELLUM_PRIVATE_ANALYSIS_TIMEOUT_S = 60
TRELLUM_SANDBOX = 'docker'
TRELLUM_REPORT_SCOPED_ACCESS_READY = True
TRELLUM_CHAT_LIVE_READ_ONLY = False
# Signed-in local settings entry only; keys are never process environment inputs.

# The web listener stays loopback-only. An operator-managed HTTPS gateway must
# authenticate every request before forwarding it and replace proxy headers.
from apps.core.live_chat_review.gateway import https_gateway_settings
globals().update(https_gateway_settings(os.environ.get('TRELLUM_CHAT_LIVE_REVIEW_HTTPS_ORIGIN', '')))
