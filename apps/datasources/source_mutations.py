"""Serialize logical source changes with grant decisions, including absent rows."""
from contextlib import contextmanager
import hashlib

from django.core.exceptions import ValidationError
from django.db import connection, transaction


class SourceBindingConflict(ValidationError):
    pass


@contextmanager
def source_binding_mutation(*, org_id, name, studio_id=None, names=()):
    """Lock before row locks; shared and local writers use the same org/name key."""
    with transaction.atomic():
        for value in sorted({name, *names}):
            digest = hashlib.sha256(f"source-binding:{org_id}:{value}".encode()).digest()
            key = int.from_bytes(digest[:8], "big", signed=True)
            with connection.cursor() as cursor:
                cursor.execute("SELECT pg_try_advisory_xact_lock(%s)", [key])
                if not cursor.fetchone()[0]:
                    raise SourceBindingConflict("This source is being changed. Review the current binding before saving again.")
        yield


def validate_effective_binding(studio, datasource):
    """Call inside source_binding_mutation before committing a grant decision."""
    from apps.datasources.catalog import effective_bindings

    if datasource is None or not effective_bindings(studio).filter(pk=datasource.pk, name=datasource.name).exists():
        raise SourceBindingConflict(
            "This source binding changed or is shadowed by a studio source. Review the current source before enabling AI access."
        )


def disable_shadowed_grants(binding):
    from apps.assistant.models import SourceReadGrant
    from apps.core.audit import audit_system

    if binding.studio_id is None:
        return
    grants = SourceReadGrant.objects.select_for_update().filter(
        studio_id=binding.studio_id, enabled=True,
        datasource__org_id=binding.studio.org_id, datasource__name=binding.name,
    ).order_by("pk")
    for grant in grants:
        grant.enabled = False
        grant.revision += 1
        grant.save(update_fields=["enabled", "revision", "updated_at"])
        audit_system(
            "assistant.source_grant.update", org=binding.studio.org,
            grant_id=grant.pk, studio_id=binding.studio_id,
            source_id=grant.datasource_id, revision=grant.revision,
            enabled=False, reason="shadowed_by_studio_binding", binding_id=binding.pk,
        )
