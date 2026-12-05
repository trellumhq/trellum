"""Fixed portal presentation code for opaque native report documents."""
import base64
from functools import lru_cache
import hashlib
from pathlib import Path
import re

from django.conf import settings


@lru_cache(maxsize=1)
def layout_asset():
    # This is deployed application code, never report content or a caller path.
    source = (Path(__file__).resolve().parents[2] / 'static/native-report-layout.js').read_text()
    digest = base64.b64encode(hashlib.sha256(source.encode()).digest()).decode()
    return {'source': source, 'hash': "'sha256-" + digest + "'"}


def frame_policy(response, scripts):
    """Authorize fixed installed native assets and the host presentation bridge."""
    if settings.CONTENT_SECURITY_POLICY:
        sources = (*scripts, layout_asset()['hash'])
        policy = re.sub(r'(?<![\w-])script-src\s+([^;]+)',
                        lambda match: match.group(0) + ' ' + ' '.join(sources),
                        settings.CONTENT_SECURITY_POLICY)
        header = 'Content-Security-Policy-Report-Only' if settings.CSP_REPORT_ONLY else 'Content-Security-Policy'
        response[header] = policy
    return response
