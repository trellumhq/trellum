"""Synthetic artifacts with real OpenAI transport and Docker-sandboxed private authoring."""
from pathlib import Path
import os
import socket
import sys

from django.conf import settings
from django.core.exceptions import ImproperlyConfigured, PermissionDenied
from django.db import connection

PROFILE = 'trellum-chat315-live-review'
MARKER = 'disposable-synthetic-live-readonly-315'
READS = frozenset({'list_reports', 'get_report_details', 'query_report_data'})


def allowed_tools():
    from apps.assistant.authoring_tools import AUTHORING_NAMES
    from apps.assistant.source_tools import SOURCE_NAMES
    return READS | SOURCE_NAMES | AUTHORING_NAMES


def profile_guard():
    if (settings.SETTINGS_MODULE != 'trellum_portal.settings.chat_live_review'
            or os.environ.get('TRELLUM_CHAT_LIVE_REVIEW') != PROFILE
            or os.environ.get('TRELLUM_DEMO_PROJECT') != PROFILE
            or os.environ.get('TRELLUM_BIND_ADDRESS') != '127.0.0.1'
            or connection.settings_dict['NAME'] != 'trellum_chat315_live_review'
            or connection.settings_dict['HOST'] != 'db'
            or settings.DATA_DIR != Path('/data')):
        raise ImproperlyConfigured('Live Chat review requires its dedicated loopback profile, database and volume.')


def guard():
    profile_guard()
    try:
        marked = (settings.DATA_DIR / '.chat-live-review315').read_text() == MARKER
    except OSError:
        marked = False
    if not marked:
        raise PermissionDenied('The disposable live review volume is not marked.')
    with connection.cursor() as cursor:
        cursor.execute('SELECT marker FROM chat_live_review315_marker')
        if cursor.fetchall() != [(MARKER,)]:
            raise PermissionDenied('The disposable live review database is not marked.')


def validate_config(config):
    from apps.assistant.provider_registry import effective_base_url
    from apps.assistant.transport import TransportError
    if (config.provider != 'openai' or config.base_url != effective_base_url('openai')
            or config.auth_mode != 'api_key'):
        raise TransportError('unsupported', 'This review supports only direct OpenAI with API-key authentication.')
    guard()


def install():
    profile_guard()
    from apps.assistant import tools, llm
    original_allowed = tools.AssistantToolbox.allowed
    original_reports = tools.AssistantToolbox.reports
    original_execute = tools.AssistantToolbox.execute
    original_validate = llm._validate_credentials
    permitted = allowed_tools()

    def allowed(self, schema):
        return schema.get('name') in permitted and original_allowed(self, schema)

    def reports(self):
        return [r for r in original_reports(self) if r.get('slug') == 'synthetic-sales']

    def execute(self, name, args):
        guard()
        if name not in permitted or self.actor is None:
            self.provenance = None
            return 'Error: This tool is not enabled in the live review.'
        if name in READS:
            if self._access_error((args or {}).get('slug')):
                self.provenance = None
                return 'Error: Access to this report is unavailable.'
            if name != 'list_reports' and (args or {}).get('slug') != 'synthetic-sales':
                return 'Error: Only the fixed synthetic-sales report is available.'
        if self.studio.org.slug != 'demo' or self.studio.slug != 'demo':
            raise PermissionDenied('Only the seeded review studio is available.')
        return original_execute(self, name, args)

    def validate(config):
        validate_config(config)
        original_validate(config)

    def client(config, timeout=None):
        import httpx
        import openai
        validate(config)
        # Ignore HTTP(S)_PROXY/ALL_PROXY from the host/container. The dedicated
        # CONNECT proxy admits only api.openai.com:443, without TLS interception.
        return openai.OpenAI(api_key=config.api_key, base_url='https://api.openai.com/v1', max_retries=0,
            http_client=httpx.Client(proxy='http://model-egress:8080', trust_env=False, follow_redirects=False))

    tools.AssistantToolbox.allowed = allowed
    tools.AssistantToolbox.execute = execute
    tools.AssistantToolbox.reports = reports
    llm._validate_credentials = validate
    llm._openai_client = client
    # Web stays strictly isolated from Docker/subprocesses/other hosts; only
    # the dedicated worker process talks to Docker, bwrap and the local warehouse.
    if os.environ.get('TRELLUM_CHAT_LIVE_ROLE') != 'worker':
        install_socket_guard()


def socket_guard(db_addresses, proxy_addresses):
    def audit(event, args):
        if event == 'socket.getaddrinfo' and args[0] not in {'db', 'model-egress'}:
            raise PermissionDenied('Only the review database and official-model proxy can be resolved.')
        if event == 'socket.connect':
            target = args[1]
            if not (isinstance(target, tuple) and len(target) >= 2 and
                    (target[1] == 5432 and target[0] in db_addresses or target[1] == 8080 and target[0] in proxy_addresses)):
                raise PermissionDenied('External connections must use the official-model proxy.')
        if event in {'subprocess.Popen', 'os.system', 'os.exec', 'os.posix_spawn', 'os.fork', 'pty.spawn'}:
            raise PermissionDenied('Code execution and publication processes are disabled in the web process.')
    return audit


def install_socket_guard():
    db_addresses = {entry[4][0] for entry in socket.getaddrinfo('db', 5432, type=socket.SOCK_STREAM)}
    proxy_addresses = {entry[4][0] for entry in socket.getaddrinfo('model-egress', 8080, type=socket.SOCK_STREAM)}
    sys.addaudithook(socket_guard(db_addresses, proxy_addresses))
