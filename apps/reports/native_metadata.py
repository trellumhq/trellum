"""Bounded inert metadata projection from the exact reviewed report manifest."""
import json
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from django.core.serializers.json import DjangoJSONEncoder
from django.utils.dateparse import parse_datetime
from django.utils.timezone import is_aware
from apps.assistant.work import WorkError


def project(config):
    for key, limit in (('name', 300), ('description', 8000), ('category', 200), ('slug', 200), ('author', 200)):
        if key in config and config[key] is not None and (type(config[key]) is not str or len(config[key]) > limit):
            raise WorkError('Report metadata is unsupported.')
    kind = config.get('kind', 'report')
    if kind not in ('report', 'analysis'):
        raise WorkError('Report metadata is unsupported.')
    if kind == 'analysis':
        fmt = config.get('format', 'article')
        if fmt not in ('article', 'presentation'):
            raise WorkError('Analysis format metadata is unsupported.')
        if 'presentation_view' in config and config['presentation_view'] not in ('document', 'slides'):
            raise WorkError('Analysis presentation_view metadata is unsupported.')
    if ('hidden' in config and type(config['hidden']) is not bool
            or type(config.get('tags', [])) is not list or len(config.get('tags', [])) > 64
            or any(type(t) is not str or len(t) > 200 for t in config.get('tags', []))):
        raise WorkError('Report metadata is unsupported.')
    # Store timestamps as ISO text, as the ordinary scan does.
    try:
        config = json.loads(json.dumps(config, cls=DjangoJSONEncoder, allow_nan=False))
    except (TypeError, ValueError):
        raise WorkError('Report metadata is unsupported.') from None
    if len(json.dumps(config).encode()) > 64 * 1024:
        raise WorkError('Report metadata exceeds its bound.')
    expires = config.get('expires_at')
    zone = config.get('expiry_timezone')
    if expires is not None:
        if type(expires) is not str:
            raise WorkError('Report expiry is unsupported.')
        try:
            expires = parse_datetime(expires)
        except ValueError:
            raise WorkError('Report expiry is unsupported.') from None
        if expires is None or not is_aware(expires):
            raise WorkError('Report expiry needs an exact timestamp with timezone.')
    if zone is not None:
        try:
            if type(zone) is not str or len(zone) > 64:
                raise ValueError
            ZoneInfo(zone)
        except (ValueError, ZoneInfoNotFoundError):
            raise WorkError('Report expiry timezone is unsupported.') from None
    display = config.get('display')
    if display is None:
        display = {}
    if type(display) is not dict:
        raise WorkError('Report display metadata is unsupported.')
    try:
        priority = int(display.get('priority'))
    except (TypeError, ValueError):
        priority = 99
    if not -(2 ** 31) <= priority < 2 ** 31:
        raise WorkError('Report priority exceeds its metadata bound.')
    # Only presentation metadata becomes studio data. Query definitions,
    # schedules, source configuration and arbitrary YAML values remain in the
    # encrypted private review and cannot survive built-payload retention here.
    metadata = {key: config[key] for key in ('slug', 'name', 'description', 'category',
        'tags', 'hidden', 'expires_at', 'expiry_timezone') if key in config}
    if kind == 'analysis':
        metadata['kind'] = 'analysis'
        metadata['format'] = config.get('format', 'article')
        if 'presentation_view' in config:
            metadata['presentation_view'] = config['presentation_view']
        if config.get('author') is not None:
            metadata['author'] = config['author']
        metadata['display'] = {'priority': priority}
    else:
        metadata.update(kind='report', display={'priority': priority})
    return metadata, {'expires_at': expires, 'expiry_timezone': zone}
