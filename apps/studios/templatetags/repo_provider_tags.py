from django import template

from apps.core.impersonation import is_impersonating
from apps.studios.provider_api import LABELS, config

register = template.Library()


@register.simple_tag
def studio_repository_providers(request, write_only=False):
    if (not request.is_secure() or not request.session.session_key
            or getattr(request, "api_key", None) is not None or is_impersonating(request)):
        return {}
    return {
        key: title for key, title in LABELS.items()
        if (provider := config(key)) and (not write_only or provider.get("write", False))
    }
