"""Settings for an optional authenticated HTTPS entry to the local review."""
from urllib.parse import urlsplit
import re

from django.core.exceptions import ImproperlyConfigured


def https_gateway_settings(origin):
    """Accept one HTTPS origin; the operator supplies TLS and gateway auth."""
    if not origin:
        return {}
    try:
        parsed = urlsplit(origin)
        host = parsed.hostname or ''
        port = parsed.port
        valid_host = (
            len(host) <= 253 and '.' in host
            and all(re.fullmatch(r'[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?', label)
                    for label in host.split('.'))
        )
        if (origin != origin.strip() or any(c in origin for c in '\r\n\t\\')
                or parsed.scheme != 'https' or not valid_host
                or parsed.username is not None or parsed.password is not None
                or parsed.path not in ('', '/') or parsed.query or parsed.fragment
                or (port is not None and port < 1)
                or parsed.netloc.endswith(':')):
            raise ValueError
    except (ValueError, TypeError, AttributeError) as exc:
        raise ImproperlyConfigured('Live review gateway requires one HTTPS origin without credentials or a path.') from exc
    origin = f'https://{host}' + (f':{port}' if port is not None else '')
    return {
        'PORTAL_BASE_URL': origin,
        'ALLOWED_HOSTS': ['127.0.0.1', 'localhost', host],
        'CSRF_TRUSTED_ORIGINS': [origin],
        'SECURE_PROXY_SSL_HEADER': ('HTTP_X_FORWARDED_PROTO', 'https'),
        'SESSION_COOKIE_SECURE': True,
        'CSRF_COOKIE_SECURE': True,
        'SECURE_SSL_REDIRECT': True,
        'SECURE_REDIRECT_EXEMPT': [r'^healthz$'],
    }
