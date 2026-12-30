"""Permanent quarantine denial at real inbound/run/serving boundaries."""
from pathlib import Path
from unittest.mock import Mock
import uuid

import pytest
from django.core.exceptions import PermissionDenied
from django.core.management import call_command
from django.test import RequestFactory

from apps.assistant.source_review import repository_snapshot
from apps.reports.models import Report, SourceQuarantine
from apps.reports.quarantine import _install_new_target
from apps.reports.scan import sync_studio_registry
from apps.runner.gitsync import StudioGitSync
from apps.runner.models import Run
from apps.studios.models import StudioRepo

pytestmark = pytest.mark.django_db(transaction=True)


def install(studio, repo, slug='fresh', **kwargs):
    snap = repository_snapshot(repo)
    return _install_new_target(studio=studio, slug=slug, repository_identity=snap['identity'],
        configuration_generation=snap['generation'], source_path=f'{repo.path}/{slug}',
        attempt_identity=kwargs.get('attempt', uuid.uuid4()))


def fence(studio, slug):
    return SourceQuarantine.objects.create(studio_identity=studio.pk, slug=slug,
        repository_identity='a' * 64, configuration_generation=1, source_path=f'reports/{slug}', attempt_identity=uuid.uuid4())


def write(root, dirname, alias=None):
    path = Path(root) / dirname
    path.mkdir(parents=True, exist_ok=True)
    (path / 'report.yaml').write_text(f'slug: {alias or dirname}\nname: Synthetic\n')
    (path / 'generator.py').write_text("raise RuntimeError('must never execute')\n")
    return path


@pytest.mark.parametrize('collision', ['registry', 'source', 'output', 'alias', 'run_alias'])
def test_new_target_refuses_existing_identities(studio, report_row, collision):
    repo = StudioRepo.objects.create(studio=studio, repo_url='https://example.invalid/reports.git')
    if collision == 'registry':
        Report.objects.create(studio=studio, slug='fresh', name='Fresh')
    elif collision in ('source', 'output'):
        root = studio.reports_dir if collision == 'source' else studio.output_dir
        (root / 'fresh').mkdir(parents=True)
    elif collision == 'alias':
        write(studio.reports_dir, '_helper', 'fresh')
    else:
        Run.objects.create(report=report_row, studio=studio, slug='fresh')
    with pytest.raises((ValueError, PermissionDenied)):
        install(studio, repo)
    assert not SourceQuarantine.objects.exists()


def test_install_idempotent_and_survives_repo_and_studio_erasure(studio):
    repo = StudioRepo.objects.create(studio=studio, repo_url='https://example.invalid/reports.git')
    attempt = uuid.uuid4()
    row = install(studio, repo, attempt=attempt)
    assert install(studio, repo, attempt=attempt).pk == row.pk
    with pytest.raises(ValueError):
        install(studio, repo)
    repo.delete()
    studio.delete()
    assert SourceQuarantine.objects.filter(pk=row.pk).exists()


@pytest.mark.parametrize('incremental', [False, True])
@pytest.mark.parametrize('dirname,alias', [('fresh', 'other'), ('other', 'fresh'), ('_helper', 'fresh')])
def test_full_incremental_copy_refuses_before_materialization(studio, incremental, dirname, alias):
    repo = StudioRepo.objects.create(studio=studio, repo_url='https://example.invalid/reports.git')
    sync = StudioGitSync(repo)
    write(Path(sync.cache_dir) / repo.path, dirname, alias)
    fence(studio, 'fresh')
    with pytest.raises(PermissionDenied):
        sync._copy_reports({dirname} if incremental else None)
    assert not (studio.reports_dir / dirname).exists()


def test_import_and_direct_scan_alias_gates(studio, tmp_path):
    fence(studio, 'fresh')
    write(tmp_path / 'reports', 'other', 'fresh')
    with pytest.raises(PermissionDenied):
        call_command('import_project', f'{studio.org.slug}/{studio.slug}', str(tmp_path))
    assert not (studio.reports_dir / 'other').exists()
    write(studio.reports_dir, 'other', 'fresh')
    write(studio.reports_dir, 'fresh', 'other')
    write(studio.reports_dir, 'ordinary')
    sync_studio_registry(studio)
    assert set(Report.objects.filter(studio=studio).values_list('slug', flat=True)) == {'ordinary'}


def test_direct_enqueue_claim_start_do_not_reach_side_effects(studio, report_row):
    from apps.runner.services import enqueue
    from apps.runner.executor import Executor
    from apps.runner.management.commands.runworker import Command
    from apps.runner.tests.test_worker import StubExecutor
    fence(studio, report_row.slug)
    with pytest.raises(PermissionDenied):
        enqueue(report_row)
    assert not Run.objects.exists()
    run = Run.objects.create(report=report_row, studio=studio, slug=report_row.slug)
    executor = StubExecutor()
    assert Command()._try_claim(executor, run.pk, Mock()) is False
    assert not executor.started
    # Exercise the direct start bypass with a separate claimed run.
    run = Run.objects.create(report=report_row, studio=studio, slug=report_row.slug, status=Run.STARTING)
    start = Mock()
    assert Executor.start_run(start, run) is False
    start._record_start_failure.assert_called_once()
    assert not studio.output_dir.exists() or not list(studio.output_dir.iterdir())


def test_authenticated_share_and_cdn_denial(studio, report_row, monkeypatch):
    from apps.reports import views
    from apps.reports.models import ShareLink
    from apps.core import cdn, storage
    fence(studio, report_row.slug)
    request = RequestFactory().get('/')
    request.studio = studio
    monkeypatch.setattr(views, '_get_report', lambda *a: report_row)
    link = ShareLink(report=report_row)
    monkeypatch.setattr(views, '_get_share_link', lambda *a: link)
    output = Mock(side_effect=AssertionError('output read reached'))
    monkeypatch.setattr(storage, 'output_root', output)
    monkeypatch.setattr(cdn, 'attach_grant', output)
    for function, args in [(views.report_page, ('o', 's', report_row.slug)),
                           (views.report_asset, ('o', 's', report_row.slug, 'index.html')),
                           (views.share_entry, ('token',)), (views.share_asset, ('token', 'index.html'))]:
        with pytest.raises(PermissionDenied):
            import inspect
            inspect.unwrap(function)(request, *args)
    output.assert_not_called()


def test_recovery_direct_dispatch_cancels_held_destination(report_row):
    from apps.runner.recovery import dispatch_due
    from apps.runner.services import enqueue
    from apps.runner.tests.test_recovery import safe_report, finish, due
    safe_report(report_row)
    enqueue(report_row)
    root = finish(Run.objects.get(report=report_row))
    chain = root.recovery
    due(chain)
    fence(report_row.studio, report_row.slug)
    dispatch_due()
    chain.refresh_from_db()
    assert chain.state == 'cancelled' and chain.reason == 'source_quarantined'
    assert Run.objects.count() == 1


@pytest.mark.heavy
@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize('operation', ['sync', 'claim'])
def test_install_cannot_cross_copy_or_claim_safety_section(studio, report_row, operation):
    """Two real PostgreSQL connections; events bound the contested window."""
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event
    from django.db import close_old_connections
    from apps.reports.quarantine import safety_lock, QuarantineBusy
    from apps.runner.tests.test_worker import StubExecutor
    from apps.runner.management.commands.runworker import Command
    repo = StudioRepo.objects.create(studio=studio, repo_url='https://example.invalid/reports.git')
    entered, release = Event(), Event()
    if operation == 'sync':
        sync = StudioGitSync(repo)
        write(Path(sync.cache_dir) / repo.path, 'fresh')
    else:
        run = Run.objects.create(report=report_row, studio=studio, slug=report_row.slug)

    def owner():
        close_old_connections()
        try:
            with safety_lock(studio.pk):
                entered.set()
                assert release.wait(10)
                if operation == 'sync':
                    StudioGitSync(StudioRepo.objects.get(pk=repo.pk))._copy_reports()
                else:
                    from apps.orgs import quotas
                    assert Command()._try_claim(StubExecutor(), run.pk, quotas)
        finally:
            close_old_connections()

    with ThreadPoolExecutor(max_workers=1) as pool:
        pending = pool.submit(owner)
        try:
            assert entered.wait(10)
            with pytest.raises(QuarantineBusy):
                install(studio, repo, slug='fresh' if operation == 'sync' else report_row.slug)
        finally:
            release.set()
        pending.result(timeout=15)
    with pytest.raises(ValueError):
        install(studio, repo, slug='fresh' if operation == 'sync' else report_row.slug)
    assert not SourceQuarantine.objects.exists()


def test_registry_alias_and_configuration_change_refuse_admission(studio, report_row):
    repo = StudioRepo.objects.create(studio=studio, repo_url='https://example.invalid/reports.git')
    report_row.config = {'slug': 'fresh'}
    report_row.save(update_fields=['config'])
    with pytest.raises(ValueError):
        install(studio, repo)
    snap = repository_snapshot(repo)
    StudioRepo.objects.filter(pk=repo.pk).update(branch='other')
    with pytest.raises(ValueError):
        _install_new_target(studio=studio, slug='unused', repository_identity=snap['identity'],
            configuration_generation=snap['generation'], source_path='reports/unused', attempt_identity=uuid.uuid4())


def test_shared_output_and_grant_interfaces_deny(studio):
    from apps.core import storage, cdn
    fence(studio, 'fresh')
    with pytest.raises(PermissionDenied):
        storage.output_root(studio, 'fresh')
    with pytest.raises(PermissionDenied):
        cdn.attach_grant(Mock(), Mock(), studio, 'fresh')


def test_email_snapshot_denied_before_renderer_or_mail(report_row, monkeypatch):
    from apps.reports import notify
    fence(report_row.studio, report_row.slug)
    render = Mock(side_effect=AssertionError('renderer reached'))
    monkeypatch.setattr(notify, '_try_render', render)
    with pytest.raises(PermissionDenied):
        notify._deliver(report_row, [], attach_pdf=False)
    render.assert_not_called()


def test_remote_collision_evidence_is_fail_closed(studio, settings):
    repo = StudioRepo.objects.create(studio=studio, repo_url='https://example.invalid/reports.git')
    settings.TRELLUM_STORAGE_BACKEND = 's3'
    settings.TRELLUM_REPORTS_BUCKET = 'synthetic'
    with pytest.raises(ValueError, match='remote collision evidence'):
        install(studio, repo)
    assert not SourceQuarantine.objects.exists()


def test_executor_checks_yaml_alias_before_setup(studio, report_row):
    from apps.runner.executor import Executor
    write(studio.reports_dir, report_row.slug, 'fresh')
    fence(studio, 'fresh')
    run = Run.objects.create(report=report_row, studio=studio, slug=report_row.slug, status=Run.STARTING)
    executor = Mock()
    assert Executor.start_run(executor, run) is False
    executor._record_start_failure.assert_called_once()


def test_publish_quarantine_failure_precedes_root_copy_and_shipping(studio, monkeypatch):
    repo = StudioRepo.objects.create(studio=studio, repo_url='https://example.invalid/reports.git')
    sync = StudioGitSync(repo)
    write(Path(sync.cache_dir) / repo.path, 'alias', 'fresh')
    fence(studio, 'fresh')
    monkeypatch.setattr(sync, '_run_git', lambda *a, **k: (0, '', ''))
    side_effect = Mock(side_effect=AssertionError('materialization reached'))
    monkeypatch.setattr(sync, '_copy_root_files', side_effect)
    monkeypatch.setattr(sync, '_ship_declared_files', side_effect)
    assert sync.publish({'to': 'a' * 40, 'initial': True, 'reports': {'added': ['alias']}}) == ([], False)
    side_effect.assert_not_called()
    assert not (studio.reports_dir / 'alias').exists()


def test_declared_source_shipping_cannot_copy_held_source(studio):
    from types import SimpleNamespace
    repo = StudioRepo.objects.create(studio=studio, repo_url='https://example.invalid/reports.git')
    sync = StudioGitSync(repo)
    fence(studio, 'fresh')
    row = SimpleNamespace(config={'path': 'reports/fresh/source.csv'}, present=True, type='file', name='source')
    path, reason, spent = sync._ship_file(row, 'a' * 40, (set(), set()), None)
    assert path == '' and reason == 'declared source is quarantined' and spent == 0


@pytest.mark.heavy
@pytest.mark.django_db(transaction=True)
def test_copy_between_claim_and_start_requeues_without_setup(studio, report_row):
    from concurrent.futures import ThreadPoolExecutor
    from django.db import close_old_connections
    from apps.reports.quarantine import safety_lock
    from apps.runner.executor import Executor
    run = Run.objects.create(report=report_row, studio=studio, slug=report_row.slug,
                             status=Run.STARTING, worker_id='held-start')

    def start():
        close_old_connections()
        try:
            current = Run.objects.select_related('studio', 'report').get(pk=run.pk)
            return Executor('held-start').start_run(current)
        finally:
            close_old_connections()

    with safety_lock(studio.pk):
        with ThreadPoolExecutor(max_workers=1) as pool:
            assert pool.submit(start).result(timeout=10) is False
    run.refresh_from_db()
    assert run.status == Run.QUEUED and run.worker_id == ''


@pytest.mark.heavy
@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize('trigger', ['manual', 'schedule'])
def test_busy_sync_preserves_build_requests_without_starting(studio, report_row, org_admin, trigger):
    from concurrent.futures import ThreadPoolExecutor
    from django.db import close_old_connections, connections
    from django.test import Client
    from apps.orgs import quotas
    from apps.reports.quarantine import safety_lock
    from apps.runner.management.commands.runworker import Command, _enqueue_scheduled
    from apps.runner.tests.test_worker import StubExecutor

    def request_build():
        close_old_connections()
        try:
            if trigger == 'manual':
                client = Client()
                client.force_login(org_admin)
                response = client.post(f'/s/{studio.org.slug}/{studio.slug}/api/reports/{report_row.slug}/run')
                assert response.status_code == 200
                assert response.json()['status'] == 'queued'
            else:
                _enqueue_scheduled(report_row.pk)
            run = Run.objects.get(report=report_row)
            assert run.status == Run.QUEUED and run.trigger == trigger
            executor = StubExecutor()
            assert Command()._try_claim(executor, run.pk, quotas) is False
            assert not executor.started
            return run.pk
        finally:
            connections.close_all()

    with safety_lock(studio.pk):
        with ThreadPoolExecutor(max_workers=1) as pool:
            run_id = pool.submit(request_build).result(timeout=15)
    executor = StubExecutor()
    assert Command()._try_claim(executor, run_id, quotas) is True
    assert len(executor.started) == 1
    assert Run.objects.filter(report=report_row).count() == 1


@pytest.mark.heavy
@pytest.mark.django_db(transaction=True)
def test_busy_studio_recovery_does_not_stop_other_studios(studio, studio2, report_row):
    from concurrent.futures import ThreadPoolExecutor
    from django.db import close_old_connections, connections
    from apps.reports.quarantine import safety_lock
    from apps.runner.recovery import dispatch_due
    from apps.runner.services import enqueue
    from apps.runner.tests.test_recovery import safe_report, finish, due

    other = Report.objects.create(studio=studio2, slug='other', name='Other')
    chains = []
    for report in (report_row, other):
        safe_report(report)
        enqueue(report)
        root = finish(Run.objects.get(report=report))
        due(root.recovery)
        chains.append(root.recovery)

    def dispatch():
        close_old_connections()
        try:
            dispatch_due()
        finally:
            connections.close_all()

    with safety_lock(studio.pk):
        with ThreadPoolExecutor(max_workers=1) as pool:
            pool.submit(dispatch).result(timeout=15)
        chains[0].refresh_from_db()
        chains[1].refresh_from_db()
        assert chains[0].state == 'pending' and chains[0].attempt == 0
        assert chains[1].state == 'running' and chains[1].attempt == 1
        assert not Run.objects.filter(report=report_row, trigger='retry').exists()
        assert Run.objects.filter(report=other, trigger='retry', status=Run.QUEUED).count() == 1
    dispatch_due()
    assert Run.objects.filter(report=report_row, trigger='retry', status=Run.QUEUED).count() == 1
    assert Run.objects.filter(report=other, trigger='retry').count() == 1


@pytest.mark.parametrize('original,current,replace,relative', [
    ('private-reports', 'reports', False, 'private-reports/fresh/payload.csv'),
    ('private-reports', 'reports', True, 'private-reports/fresh/payload.csv'),
    ('project/queries', 'project/queries', False, 'queries/fresh/payload.csv'),
])
def test_shipping_checks_original_repository_source(studio, monkeypatch, original, current, replace, relative):
    from types import SimpleNamespace
    repo = StudioRepo.objects.create(studio=studio, repo_url='https://example.invalid/reports.git', path=original)
    install(studio, repo)
    if replace:
        repo.delete()
        repo = StudioRepo.objects.create(studio=studio, repo_url='https://example.invalid/replacement.git', path=current)
    else:
        repo.path = current
        repo.save(update_fields=['path'])
    sync = StudioGitSync(repo)
    read = Mock(side_effect=AssertionError('Quarantined Git blob read reached'))
    monkeypatch.setattr(sync, '_tree_entry', read)
    monkeypatch.setattr(sync, '_write_blob', read)
    row = SimpleNamespace(config={'path': relative}, present=True, type='file', name='source')
    assert sync._ship_file(row, 'a' * 40, (set(), set()), None) == ('', 'declared source is quarantined', 0)
    read.assert_not_called()


@pytest.mark.parametrize('operation', ['reports', 'root_files'])
def test_new_report_root_cannot_materialize_inside_original_quarantine(studio, operation):
    repo = StudioRepo.objects.create(studio=studio, repo_url='https://example.invalid/reports.git', path='private-reports')
    install(studio, repo)
    repo.path = 'private-reports/fresh/reports'
    repo.save(update_fields=['path'])
    sync = StudioGitSync(repo)
    write(Path(sync.cache_dir) / repo.path, 'ordinary')
    (Path(sync.cache_dir) / 'private-reports/fresh/events.yaml').write_text('events: []\n')
    studio.ensure_dirs()
    with pytest.raises(PermissionDenied):
        if operation == 'reports':
            sync._copy_reports()
        else:
            sync._copy_root_files()
    assert not (studio.reports_dir / 'ordinary').exists()
    assert not (studio.project_root / 'events.yaml').exists()


@pytest.mark.parametrize('incremental', [False, True])
def test_new_report_root_cannot_copy_quarantined_descendant(studio, incremental):
    repo = StudioRepo.objects.create(studio=studio, repo_url='https://example.invalid/reports.git', path='project/queries')
    install(studio, repo)
    repo.path = 'project'
    repo.save(update_fields=['path'])
    sync = StudioGitSync(repo)
    ancestor = write(Path(sync.cache_dir) / repo.path, 'queries')
    write(ancestor, 'fresh')
    last_good = write(studio.reports_dir, 'queries')
    (last_good / 'generator.py').write_text('last good')

    with pytest.raises(PermissionDenied, match='quarantined'):
        sync._copy_reports({'queries'} if incremental else None)

    assert (last_good / 'generator.py').read_text() == 'last good'
    assert not (last_good / 'fresh').exists()


@pytest.mark.parametrize('listing', ['initial', 'full_listing', 'incremental'])
def test_publish_refuses_ancestor_of_quarantined_source_before_copy(studio, monkeypatch, listing):
    repo = StudioRepo.objects.create(studio=studio, repo_url='https://example.invalid/reports.git', path='project/queries')
    install(studio, repo)
    repo.path = 'project'
    repo.save(update_fields=['path'])
    sync = StudioGitSync(repo)
    ancestor = write(Path(sync.cache_dir) / repo.path, 'queries')
    write(ancestor, 'fresh')
    monkeypatch.setattr(sync, '_run_git', lambda *a, **k: (0, '', ''))
    side_effect = Mock(side_effect=AssertionError('materialization reached'))
    for name in ('_copy_reports', '_copy_root_files', '_ship_declared_files'):
        monkeypatch.setattr(sync, name, side_effect)
    pending = {'to': 'a' * 40, 'root_files': True, 'initialization_state': 'legacy',
               'reports': {'modified': ['queries']} if listing == 'incremental' else {}}
    if listing != 'incremental':
        pending[listing] = True

    assert sync.publish(pending) == ([], False)
    assert 'quarantined' in sync.repo.last_error
    side_effect.assert_not_called()
    assert not (studio.reports_dir / 'queries').exists()


def test_ancestor_rejection_preserves_unrelated_incremental_copy(studio):
    repo = StudioRepo.objects.create(studio=studio, repo_url='https://example.invalid/reports.git', path='project/queries')
    install(studio, repo)
    repo.path = 'project'
    repo.save(update_fields=['path'])
    sync = StudioGitSync(repo)
    ancestor = write(Path(sync.cache_dir) / repo.path, 'queries')
    write(ancestor, 'fresh')
    sibling = write(Path(sync.cache_dir) / repo.path, 'queries-other')

    sync._copy_reports({'queries-other'})

    assert (studio.reports_dir / 'queries-other/generator.py').read_bytes() == (sibling / 'generator.py').read_bytes()
    assert not (studio.reports_dir / 'queries').exists()
