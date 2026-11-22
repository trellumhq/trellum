"""Operator-only, fixed synthetic renderer execution check; no Django or DB."""
from __future__ import annotations

import json
import signal

from apps.assistant import preview_process as process
from trellum_portal import __version__


class CheckTimeout(Exception):
    pass


DEADLINE = 35
PROBE = b'{"version":1,"title":"Trusted preview readiness","subtitle":"","datasets":[],"sections":[]}'


def check(*, installation_only=False):
    try:
        installed = process.installation()
    except process.InstallationMissing:
        return {'state': 'installation-missing'}
    except process.PreviewUnavailable:
        return {'state': 'installation-incompatible'}
    identity = {'fingerprint': installed.fingerprint, 'profile': process.PROFILE, 'version': __version__}
    if installation_only:
        return {'state': 'installed', **identity}
    try:
        result = process.render(PROBE, installed, alive=lambda: True)
    except process.NamespaceCreationDenied:
        return {'state': 'profile-unavailable', 'reason': 'namespace-creation-denied', **identity}
    except (process.PreviewUnavailable, OSError):
        return {'state': 'profile-unavailable', **identity}
    if (result['runtime'] != __version__ or result['title'] != 'Trusted preview readiness'
            or 'Content-Security-Policy' not in result['html']
            or 'connect-src &#x27;none&#x27;' not in result['html']):
        return {'state': 'installation-incompatible', **identity}
    return {'state': 'ready', **identity}


def main(*, installation_only=False):
    # Includes installation inspection. Renderer has its own independent
    # deadline and finally kills/reaps its supervisor even when this fires.
    def expired(signum, frame):
        raise CheckTimeout
    previous = signal.signal(signal.SIGALRM, expired)
    signal.setitimer(signal.ITIMER_REAL, DEADLINE)
    try:
        try:
            result = check(installation_only=installation_only)
        except CheckTimeout:
            result = {'state': 'check-timeout'}
        except Exception:
            # No raw filesystem errors, stderr or candidate bytes are exposed.
            result = {'state': 'check-unavailable'}
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, previous)
    print(json.dumps(result, sort_keys=True))
    expected = 'installed' if installation_only else 'ready'
    return 0 if result['state'] == expected else 1


if __name__ == '__main__':
    import argparse
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--installation-only', action='store_true',
                        help='Inspect package identity without testing execution readiness.')
    raise SystemExit(main(installation_only=parser.parse_args().installation_only))
