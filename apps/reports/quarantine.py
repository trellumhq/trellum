"""Permanent legacy-path prohibition. No disclosure or publication authority.

Lock order: optional gitsync lock -> studio safety lock -> report -> run.
The safety lock is nonblocking and session scoped for filesystem operations;
DB-only admissions take a shared transaction-scoped lock. No transaction is
held across a copy or process setup. New-target installation rejects *all*
registry collisions and active runs, including denormalized aliases, so a
committed starting claim prevents installation after the short claim lock ends.
"""
import re
from contextlib import contextmanager
from functools import wraps
from pathlib import PurePosixPath

from django.core.exceptions import PermissionDenied
from django.db import connection, transaction
from django.db.models import Q

NAMESPACE = 0x51554152
DENIED = 'This destination is quarantined from legacy report delivery.'


class QuarantineBusy(ValueError):
    pass


def normalize_slug(value):
    if not isinstance(value, str) or not re.fullmatch(r'[a-z0-9][a-z0-9-]{0,199}', value):
        raise ValueError('Use a normalized report slug.')
    return value


@contextmanager
def safety_lock(studio_id):
    if connection.vendor != 'postgresql':
        raise QuarantineBusy('Destination safety requires PostgreSQL.')
    with connection.cursor() as cursor:
        cursor.execute('SELECT pg_try_advisory_lock(%s, %s)', [NAMESPACE, int(studio_id)])
        acquired = cursor.fetchone()[0]
    if not acquired:
        raise QuarantineBusy('Destination safety operation is busy; retry later.')
    try:
        yield
    finally:
        with connection.cursor() as cursor:
            cursor.execute('SELECT pg_advisory_unlock(%s, %s)', [NAMESPACE, int(studio_id)])


@contextmanager
def installation_lock(studio):
    # Clone/fetch owns the existing synchronization lock too. Participate in it
    # before examining cache paths, then exclude every materialization/claim.
    from apps.runner.gitsync import studio_sync_lock
    with studio_sync_lock(studio.pk) as locked:
        if not locked:
            raise QuarantineBusy('Studio synchronization is busy; retry later.')
        with safety_lock(studio.pk):
            yield


def admission_lock(studio_id):
    if connection.vendor != 'postgresql' or not connection.in_atomic_block:
        raise QuarantineBusy('Destination admission requires a PostgreSQL transaction.')
    with connection.cursor() as cursor:
        cursor.execute('SELECT pg_try_advisory_xact_lock_shared(%s, %s)', [NAMESPACE, int(studio_id)])
        if not cursor.fetchone()[0]:
            raise QuarantineBusy('Destination safety operation is busy; retry later.')


def serialized_studio(function):
    @wraps(function)
    def wrapped(studio, *args, **kwargs):
        with safety_lock(studio.pk):
            return function(studio, *args, **kwargs)
    return wrapped


def serialized_sync(function):
    @wraps(function)
    def wrapped(self, *args, **kwargs):
        with safety_lock(self.studio.pk):
            return function(self, *args, **kwargs)
    return wrapped


def held_destinations(studio):
    from .models import SourceQuarantine
    rows = list(SourceQuarantine.objects.filter(studio_identity=studio.pk).values_list('slug', 'source_path')[:1025])
    if len(rows) > 1024:
        raise QuarantineBusy('Destination safety capacity exceeded.')
    return dict(rows)


def held_slugs(studio):
    return set(held_destinations(studio))


def check_repository_source(studio, source, report_root, *, held=None, recursive=False):
    """Check Git source paths, including held descendants of recursive copies."""
    held = held_destinations(studio) if held is None else held
    path, root = PurePosixPath(source), PurePosixPath(report_root)
    for slug, original in held.items():
        for blocked in (PurePosixPath(original), root / slug):
            if path.is_relative_to(blocked) or (recursive and blocked.is_relative_to(path)):
                raise PermissionDenied(DENIED)


def held_report_sources(studio, slugs):
    """Check both the materialized project path and its configured Git path in bulk."""
    from apps.studios.models import StudioRepo

    held = held_destinations(studio)
    if not held:
        return set()
    repo_path = StudioRepo.objects.filter(studio_id=studio.pk).values_list('path', flat=True).first() or 'reports'
    slugs = set(slugs)
    blocked = slugs.intersection(held)
    origins = [PurePosixPath(source) for source in held.values()]
    for root in {PurePosixPath('reports'), PurePosixPath(repo_path)}:
        for source in origins:
            if root.is_relative_to(source):
                return slugs
            if source.is_relative_to(root):
                directory = source.relative_to(root).parts[0]
                if directory in slugs:
                    blocked.add(directory)
    return blocked


def deny(studio, *slugs):
    from .models import SourceQuarantine
    # Both directory identity and YAML/registry/run alias are independent gates.
    if SourceQuarantine.objects.filter(studio_identity=studio.pk, slug__in=slugs).exists():
        raise PermissionDenied(DENIED)


def check_directory(studio, directory, *, held=None):
    """Bounded, non-executing YAML read before any directory is copied."""
    import yaml
    held = held_slugs(studio) if held is None else held
    if not held:
        return
    if directory.name in held:
        raise PermissionDenied(DENIED)
    manifest = directory / 'report.yaml'
    if not manifest.exists():
        return
    if manifest.is_symlink() or manifest.stat().st_size > 64 * 1024:
        raise PermissionDenied('Cannot establish destination alias safety.')
    with manifest.open('rb') as stream:
        raw = stream.read(64 * 1024 + 1)
    if len(raw) > 64 * 1024:
        raise PermissionDenied('Cannot establish destination alias safety.')
    # The build validator rejects disabled reports; alias protection must inspect
    # them too. Its structural YAML event limits are repeated without that gate.
    try:
        depth = 0
        for count, event in enumerate(yaml.parse(raw, Loader=yaml.SafeLoader)):
            if count >= 5000 or getattr(event, 'anchor', None) is not None:
                raise ValueError
            if isinstance(event, (yaml.MappingStartEvent, yaml.SequenceStartEvent)):
                depth += 1
                if depth > 12:
                    raise ValueError
            elif isinstance(event, (yaml.MappingEndEvent, yaml.SequenceEndEvent)):
                depth -= 1
        config = yaml.safe_load(raw)
        if not isinstance(config, dict):
            raise ValueError
    except (yaml.YAMLError, ValueError, RecursionError):
        raise PermissionDenied('Cannot establish destination alias safety.') from None
    if config.get('slug') in held:
        raise PermissionDenied(DENIED)


def _inspect_new_target(studio, slug, repo):
    """Filesystem checks under installation_lock, before opening a transaction."""
    from apps.core import cdn, storage
    if storage.is_remote() or cdn.serves_from_edge():
        raise ValueError('New-target admission requires local proxy storage; remote collision evidence is unavailable.')
    if any(p.exists() or p.is_symlink() for p in (
            studio.reports_dir / slug, studio.output_dir / slug, studio.repo_dir / repo.path / slug)):
        raise ValueError('New destination already exists.')
    for root in (studio.reports_dir, studio.repo_dir / repo.path):
        if root.exists():
            for index, child in enumerate(root.iterdir()):
                if index >= 1024:
                    raise ValueError('Destination collision check exceeds its bound.')
                if child.is_dir():
                    check_directory(studio, child, held={slug})


def _install_locked(*, studio, slug, repository_identity, configuration_generation,
                    source_path, attempt_identity):
    """DB-only half. Caller holds installation_lock across inspection AND commit."""
    from apps.assistant.source_review import repository_snapshot
    from apps.runner.models import Run
    from apps.studios.models import StudioRepo

    from .models import Report, SourceQuarantine
    admission_lock(studio.pk)
    repo = StudioRepo.objects.select_for_update(nowait=True).get(studio=studio)
    from apps.runner.gitsync import validate_repo_fields
    validate_repo_fields(repo.path, repo.branch)
    snapshot = repository_snapshot(repo)
    if (repository_identity != snapshot['identity']
            or configuration_generation != snapshot['generation']
            or source_path != f'{repo.path}/{slug}'):
        raise ValueError('Destination configuration changed.')
    old = SourceQuarantine.objects.filter(studio_identity=studio.pk, slug=slug).first()
    if old:
        if (old.repository_identity, old.configuration_generation, old.source_path, str(old.attempt_identity)) != (
                repository_identity, configuration_generation, source_path, str(attempt_identity)):
            raise ValueError('Destination already has a different quarantine.')
        return old
    if (Report.objects.filter(studio=studio).filter(Q(slug=slug) | Q(config__slug=slug)).exists()
            or Run.objects.filter(studio=studio, status__in=Run.ACTIVE_STATUSES).filter(
                Q(slug=slug) | Q(report__slug=slug) | Q(report__config__slug=slug)).exists()):
        raise ValueError('New destination already exists or has active work.')
    if SourceQuarantine.objects.filter(studio_identity=studio.pk).count() >= 1024:
        raise ValueError('Destination quarantine capacity exceeded.')
    row = SourceQuarantine.objects.create(studio_identity=studio.pk, slug=slug,
        repository_identity=repository_identity, configuration_generation=configuration_generation,
        source_path=source_path, attempt_identity=attempt_identity)
    from apps.core.audit import audit_system
    if audit_system('report.source_quarantined', studio_id=studio.pk,
                    quarantine_id=str(row.pk), generation=row.generation) is None:
        raise ValueError('Destination quarantine acknowledgement failed.')
    return row


def _install_new_target(*, studio, slug, repository_identity, configuration_generation,
                        source_path, attempt_identity):
    """Permanent prohibition only; never disclosure or publication authority."""
    from apps.studios.models import StudioRepo
    if connection.in_atomic_block:
        raise QuarantineBusy('Destination installation must own its outer commit.')
    slug = normalize_slug(slug)
    with installation_lock(studio):
        repo = StudioRepo.objects.get(studio=studio)
        from .models import SourceQuarantine
        if not SourceQuarantine.objects.filter(studio_identity=studio.pk, slug=slug).exists():
            _inspect_new_target(studio, slug, repo)
        with transaction.atomic():
            return _install_locked(studio=studio, slug=slug, repository_identity=repository_identity,
                configuration_generation=configuration_generation, source_path=source_path,
                attempt_identity=attempt_identity)
