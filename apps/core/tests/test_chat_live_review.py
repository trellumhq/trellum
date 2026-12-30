"""Offline profile/authorization/topology checks; never contact a live provider."""
import importlib.util
import json
from pathlib import Path

import pytest
from django.core.exceptions import ImproperlyConfigured, PermissionDenied

from apps.core.live_chat_review import profile

ROOT = Path(__file__).resolve().parents[3]


def test_ordinary_settings_cannot_enable_live_profile(settings):
    with pytest.raises(ImproperlyConfigured):
        profile.profile_guard()
    assert 'apps.core.live_chat_review.apps.LiveChatReviewConfig' not in settings.INSTALLED_APPS
    from apps.assistant import llm
    assert llm._openai_client.__module__ == 'apps.assistant.llm'


def test_topology_limits_egress_loopback_and_isolates_worker():
    import yaml
    c = yaml.safe_load((ROOT / 'scripts/demo/compose.chat-live-review.yml').read_text())
    assert set(c['services']) == {'db', 'web', 'migrate', 'model-egress', 'worker', 'warehouse'}
    assert c['networks']['review']['internal']
    assert c['networks']['ingress']['driver_opts']['com.docker.network.bridge.enable_ip_masquerade'] == 'false'
    assert c['services']['web']['ports'] == ['127.0.0.1:${TRELLUM_PORT}:8050']
    assert c['services']['model-egress']['networks'] == ['review', 'model-outbound']
    assert not c['services']['model-egress'].get('env_file')
    assert c['services']['worker']['networks'] == ['review']
    assert c['services']['warehouse']['network_mode'] == 'service:worker'
    for name, service in c['services'].items():
        assert not service.get('privileged')
        if name != 'web':
            assert not service.get('ports')
        if name != 'worker':
            assert 'docker.sock' not in json.dumps(service)
    assert '8157' not in json.dumps(c)


def test_socket_and_process_guard():
    audit = profile.socket_guard({'172.20.0.2'}, {'172.20.0.3'})
    audit('socket.connect', (None, ('172.20.0.2', 5432)))
    audit('socket.connect', (None, ('172.20.0.3', 8080)))
    audit('socket.getaddrinfo', ('model-egress', 8080))
    for event, args in [('socket.connect', (None, ('1.1.1.1', 443))),
                        ('socket.connect', (None, ('172.20.0.2', 80))),
                        ('socket.connect', (None, '/var/run/docker.sock')),
                        ('socket.getaddrinfo', ('api.openai.com', 443)),
                        ('subprocess.Popen', ('python',)), ('os.system', ('anything',))]:
        with pytest.raises(PermissionDenied):
            audit(event, args)


def test_proxy_destination_is_exact_without_prefix_or_port_inference():
    spec = importlib.util.spec_from_file_location('review_proxy', ROOT / 'scripts/demo/openai-egress.py')
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    assert module.destination(b'CONNECT api.openai.com:443 HTTP/1.1')
    for bad in [b'CONNECT api.openai.com.evil.test:443 HTTP/1.1', b'CONNECT api.openai.com:80 HTTP/1.1',
                b'GET https://api.openai.com/v1/models HTTP/1.1', b'CONNECT openrouter.ai:443 HTTP/1.1',
                b'CONNECT 127.0.0.1:5432 HTTP/1.1']:
        assert not module.destination(bad)


@pytest.fixture
def seeded(db, settings, monkeypatch, tmp_path):
    from apps.core.live_chat_review.management.commands import chat_live_review
    settings.DATA_DIR = tmp_path
    monkeypatch.setattr(profile, 'profile_guard', lambda: None)
    monkeypatch.setattr(chat_live_review, 'profile_guard', lambda: None)
    chat_live_review.Command().handle()
    from apps.studios.models import Studio
    return Studio.objects.select_related('org').get(slug='demo')


@pytest.mark.django_db
def test_seed_is_synthetic_keyless_disabled_and_idempotent(seeded, settings):
    from apps.core.live_chat_review.management.commands import chat_live_review
    from apps.orgs.models import OrgAssistantConfig
    from apps.studios.models import StudioRepo
    from apps.reports.models import Report
    from apps.datasources.models import DataSource
    from apps.assistant.source_models import SourceReadGrant
    cfg = OrgAssistantConfig.objects.get(org=seeded.org)
    assert not cfg.enabled and not cfg.api_key and cfg.actions_enabled
    assert not cfg.share_report_source and cfg.openai_api == 'responses'
    assert cfg.monthly_budget_usd == 2 and cfg.per_user_budget_usd == 1
    assert not StudioRepo.objects.exists()
    assert Report.objects.get(studio=seeded).slug == 'synthetic-sales'
    ds = DataSource.objects.get(studio=seeded, name='synthetic_warehouse')
    assert ds.type == 'postgres' and ds.config['host'] == '127.0.0.1' and ds.config['port'] == 5544
    grant = SourceReadGrant.objects.get(studio=seeded, datasource=ds)
    assert grant.enabled and grant.relations == ['public.sales']
    data = json.loads((seeded.output_dir / 'synthetic-sales/data.json').read_text())['_ds_sales']
    assert len(data['_data']) == 3600
    assert sum(r[data['_cols'].index('revenue')] for r in data['_data']) == 864420
    assert (seeded.output_dir / 'synthetic-sales/index.html').read_text().startswith('<!DOCTYPE html>')
    cfg.api_key = 'synthetic-test-key'
    cfg.save()
    chat_live_review.Command().handle()
    cfg.refresh_from_db()
    assert cfg.api_key == 'synthetic-test-key'
    profile.guard()
    (settings.DATA_DIR / '.chat-live-review315').write_text('wrong')
    with pytest.raises(PermissionDenied):
        profile.guard()


@pytest.mark.django_db
def test_seed_refuses_existing_unmarked_tenant(org, settings, monkeypatch, tmp_path):
    from django.core.management.base import CommandError
    from apps.core.live_chat_review.management.commands import chat_live_review
    settings.DATA_DIR = tmp_path
    monkeypatch.setattr(chat_live_review, 'profile_guard', lambda: None)
    with pytest.raises(CommandError, match='unmarked'):
        chat_live_review.Command().handle()


@pytest.mark.django_db
@pytest.mark.parametrize('purpose', ['workspace', 'report_qa', 'portal'])
def test_real_tools_enforce_scope_and_current_authorization(seeded, monkeypatch, purpose):
    from apps.assistant import tools, llm, private_runtime
    monkeypatch.setattr(private_runtime, 'get_runtime', lambda: object())
    from apps.assistant.authoring_tools import AUTHORING_NAMES
    from apps.assistant.source_tools import SOURCE_NAMES
    from apps.assistant.models import AssistantSession
    from apps.accounts.models import User
    from apps.orgs.models import OrgAssistantConfig
    from apps.studios.models import StudioMembership
    for obj, name in [(tools.AssistantToolbox, 'allowed'), (tools.AssistantToolbox, 'execute'),
                      (tools.AssistantToolbox, 'reports'), (llm, '_validate_credentials'), (llm, '_openai_client')]:
        monkeypatch.setattr(obj, name, getattr(obj, name))
    monkeypatch.setattr(profile, 'install_socket_guard', lambda: None)
    profile.install()
    cfg = OrgAssistantConfig.objects.get(org=seeded.org)
    cfg.enabled = True
    cfg.api_key = 'synthetic-test-key'
    cfg.actions_enabled = True
    cfg.save()
    user = User.objects.get(email='dev-developer-demo-demo@dev.local')
    if purpose == 'workspace':
        from apps.assistant.tests.repository_fixtures import ready_repo
        ready_repo(seeded)
    from apps.reports.models import Report
    report = Report.objects.get(studio=seeded) if purpose == 'report_qa' else None
    session = AssistantSession.objects.create(studio=seeded, org=seeded.org, user=user,
        purpose=purpose, scope='report' if report else 'full', report=report)
    box = tools.AssistantToolbox(seeded, actor=user, role='developer', may_write=True, session=session,
        scope=session.scope, report=report)
    names = {s['name'] for s in box.schemas}
    if purpose == 'workspace':
        assert profile.READS <= names
        assert SOURCE_NAMES & names == SOURCE_NAMES
        assert AUTHORING_NAMES & names == AUTHORING_NAMES - {'save_private_table_report'}
        with monkeypatch.context() as pilot:
            pilot.setattr(box, 'grounded_chat_enabled', True, raising=False)
            pilot.setattr(box, 'workspace_source_first', True, raising=False)
            assert (SOURCE_NAMES | AUTHORING_NAMES) <= {schema['name'] for schema in box.schemas}
    else:
        assert names == profile.READS
        assert not (SOURCE_NAMES & names)
        assert not (AUTHORING_NAMES & names)
    assert 'synthetic-sales' in box.execute('list_reports', {})
    assert box.execute('read_doc', {}).startswith('Error:')
    assert box.execute('query_report_data', {'slug': 'other'}).startswith('Error:')
    first = box.execute('query_report_data', {'slug': 'synthetic-sales', 'dataset_id': 'sales',
        'filters': {'region': ['North']}, 'metrics': [{'column': 'revenue', 'agg': 'sum'}]})
    assert '189120' in first and box.provenance['rows'] == [[189120]]
    config = llm.LLMConfig.from_config(cfg)
    llm._validate_credentials(config)
    from dataclasses import replace
    from apps.assistant.transport import TransportError
    for bad in [replace(config, provider='custom'), replace(config, base_url='https://example.com/v1')]:
        with pytest.raises(TransportError):
            llm._validate_credentials(bad)
    StudioMembership.objects.filter(studio=seeded, user=user).delete()
    assert box.execute('query_report_data', {'slug': 'synthetic-sales', 'dataset_id': 'sales'}).startswith('Error:')


@pytest.mark.django_db
def test_live_form_rejects_endpoint_actions_and_source_sharing(org, settings):
    from apps.orgs.forms import AssistantConfigForm
    settings.TRELLUM_CHAT_LIVE_READ_ONLY = True
    form = AssistantConfigForm({'enabled': False, 'provider': 'custom', 'auth_mode': 'api_key',
        'base_url': 'https://example.com/v1', 'actions_enabled': True, 'share_report_source': True}, org=org)
    assert not form.is_valid()
    assert {'provider', 'actions_enabled', 'share_report_source'} <= set(form.errors)
