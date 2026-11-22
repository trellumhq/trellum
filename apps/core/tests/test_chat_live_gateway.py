"""The private review keeps normal cookie, host and CSRF boundaries behind TLS."""
import pytest

from django.core.exceptions import DisallowedHost, ImproperlyConfigured
from django.http import HttpResponse
from django.middleware.csrf import CsrfViewMiddleware, get_token
from django.middleware.security import SecurityMiddleware
from django.test import RequestFactory

from apps.core.live_chat_review.gateway import https_gateway_settings


ORIGIN = 'https://review.example.test:8160'


def configure(settings):
    for key, value in https_gateway_settings(ORIGIN).items():
        setattr(settings, key, value)


@pytest.mark.parametrize('origin', [
    'http://review.example.test', 'https://user:password@review.example.test',
    'https://review.example.test/path', 'https://review.example.test?other=true',
    'https://review.example.test#fragment', 'https://*.example.test',
    'https://review.example.test:0', 'https://review.example.test:65536',
    'https://review.example.test:', 'https://review.example.test\n.attacker.test',
    'https://review.example.test\\@attacker.test',
])
def test_ambiguous_or_insecure_gateway_origin_is_refused(origin):
    with pytest.raises(ImproperlyConfigured):
        https_gateway_settings(origin)


def test_optional_gateway_keeps_loopback_defaults():
    assert https_gateway_settings('') == {}


def test_gateway_limits_host_and_preserves_secure_cookies(settings):
    configure(settings)
    request = RequestFactory().get('/', HTTP_HOST='review.example.test:8160',
                                   HTTP_X_FORWARDED_PROTO='https')
    assert request.is_secure()
    assert request.get_host() == 'review.example.test:8160'
    assert settings.SESSION_COOKIE_SECURE and settings.CSRF_COOKIE_SECURE
    request.META['HTTP_HOST'] = 'attacker.test'
    with pytest.raises(DisallowedHost):
        request.get_host()


@pytest.mark.parametrize('origin,token,accepted', [
    (ORIGIN, True, True), (ORIGIN, False, False),
    ('https://attacker.test', True, False),
    ('http://review.example.test:8160', True, False),
    ('https://review.example.test:8161', True, False),
])
def test_gateway_settings_saves_still_require_csrf(settings, origin, token, accepted):
    configure(settings)
    request = RequestFactory().post('/orgs/demo/settings/assistant',
        HTTP_HOST='review.example.test:8160', HTTP_X_FORWARDED_PROTO='https',
        HTTP_ORIGIN=origin)
    csrf = get_token(request)
    request.COOKIES[settings.CSRF_COOKIE_NAME] = csrf
    if token:
        request.META['HTTP_X_CSRFTOKEN'] = csrf
    middleware = CsrfViewMiddleware(lambda r: HttpResponse())
    middleware.process_request(request)
    result = middleware.process_view(request, lambda r: HttpResponse(), (), {})
    assert (result is None) is accepted
    if not accepted:
        assert result.status_code == 403


def test_gateway_requires_https_except_local_healthcheck(settings):
    configure(settings)
    middleware = SecurityMiddleware(lambda r: HttpResponse())
    request = RequestFactory().get('/login', HTTP_HOST='review.example.test:8160')
    result = middleware.process_request(request)
    assert result.status_code == 301
    assert result['Location'] == ORIGIN + '/login'
    health = RequestFactory().get('/healthz', HTTP_HOST='127.0.0.1')
    assert middleware.process_request(health) is None
