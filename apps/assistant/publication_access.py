"""Existing permission-group audiences for immutable publication reviews."""
from contextlib import nullcontext

from django.contrib.auth import get_user_model
from django.core.exceptions import PermissionDenied
from django.db import OperationalError, connection, transaction

from apps.core import roles
from apps.core.choice_requests import choice_id
from apps.core.report_access import selected_report_access_ready
from apps.core.request_access import actor_studio_access
from apps.orgs.models import Organization, OrgAssistantConfig, OrgMembership, PermissionGroup, PermissionGroupGrant, PermissionGroupMembership
from apps.reports.models import ReportPermissionGrant
from apps.studios.models import Studio, StudioMembership

from . import work

MAX_GRANTS = 128


def normalize(value, *, legacy=False):
    if legacy and type(value) is str:
        value = {'audience': value, 'grants': []}
    if (type(value) is not dict or set(value) != {'audience', 'grants'}
            or value['audience'] not in ('private', 'studio')
            or type(value['grants']) is not list or len(value['grants']) > MAX_GRANTS):
        raise work.WorkError('Provide a bounded explicit report audience.')
    ids = []
    for item in value['grants']:
        if type(item) not in (int, str) or (type(item) is str and item != str(choice_id(item))):
            raise work.WorkError('Invalid permission-group grant identity.')
        pk = choice_id(item)
        if pk is None or pk in ids:
            raise work.WorkError('Invalid or duplicate permission-group grant identity.')
        ids.append(pk)
    if ids and value['audience'] != 'private':
        raise work.WorkError('Selected groups require a restricted report audience.')
    return {'audience': value['audience'], 'grants': sorted(ids)}


def administrator(ctx):
    return actor_studio_access(ctx['actor'], ctx['studio']).role == roles.ADMIN


def eligible(studio):
    return PermissionGroupGrant.objects.filter(studio_id=studio.pk, group__org_id=studio.org_id,
        role=roles.VIEWER, viewer_scope__in=('all', 'selected')).exclude(
        group__org_role=roles.ORG_ADMIN).exclude(
        group__default_studio_role__in=(roles.ADMIN, roles.DEVELOPER)).order_by('group__name', 'pk')


def bindings(audience, ctx, *, lock=False):
    """Fresh identity/eligibility and administrator checks; membership stays live.

    Lock existing groups, then the studio, then grants. The report is a new
    row with no competing locker. All existing row locks are nowait.
    """
    audience = normalize(audience)
    ids = audience['grants']
    if audience['audience'] == 'private':
        from apps.core import cdn
        if cdn.access_model() == cdn.MODEL_EDGE_EXTERNAL:
            raise work.WorkError('Selected report access is unavailable. Contact an administrator.')
    if not ids:
        return []
    if not administrator(ctx):
        raise PermissionDenied('Only administrators may assign permission groups.')
    if not selected_report_access_ready():
        raise work.WorkError('Selected report access is unavailable. Contact an administrator.')
    if lock and not connection.in_atomic_block:
        raise work.WorkError('Report assignments require an atomic activation.')
    try:
        # Roll a failed nowait query back to a savepoint before a reader
        # projects stale state or a caller handles ReviewBusy.
        with transaction.atomic() if lock else nullcontext():
            if lock:
                for rows in (
                    get_user_model().objects.filter(pk=ctx['actor'].pk),
                    Organization.objects.filter(pk=ctx['studio'].org_id),
                    Studio.objects.filter(pk=ctx['studio'].pk),
                    OrgAssistantConfig.objects.filter(org_id=ctx['studio'].org_id),
                    OrgMembership.objects.filter(user=ctx['actor'], org_id=ctx['studio'].org_id),
                    StudioMembership.objects.filter(user=ctx['actor'], studio=ctx['studio']),
                ):
                    list(rows.order_by('pk').select_for_update(nowait=True, of=('self',)).values_list('pk', flat=True))
                group_ids = list(
                    PermissionGroupGrant.objects.filter(
                        pk__in=ids, studio_id=ctx['studio'].pk, group__org_id=ctx['studio'].org_id
                    ).values_list('group_id', flat=True)
                )
                actor_group_ids = list(
                    PermissionGroupMembership.objects.filter(
                        user=ctx['actor'], group__org_id=ctx['studio'].org_id
                    ).values_list('group_id', flat=True)
                )
                all_group_ids = sorted(set(group_ids) | set(actor_group_ids))
                list(PermissionGroup.objects.select_for_update(nowait=True).filter(pk__in=all_group_ids).order_by('pk').values_list('pk', flat=True))
                list(PermissionGroupMembership.objects.select_for_update(nowait=True, of=('self',)).filter(
                    user=ctx['actor'], group__org_id=ctx['studio'].org_id).order_by('pk').values_list('pk', flat=True))
                if actor_group_ids:
                    list(PermissionGroupGrant.objects.select_for_update(nowait=True, of=('self',)).filter(
                        group_id__in=actor_group_ids, studio=ctx['studio']).order_by('pk').values_list('pk', flat=True))
            rows = eligible(ctx['studio']).filter(pk__in=ids)
            if lock:
                rows = rows.select_for_update(nowait=True, of=('self',))
            result = list(rows.values('id', 'group_id', 'studio_id', 'role', 'viewer_scope',
                'group__org_id', 'group__org_role', 'group__default_studio_role'))
            if lock and {row['group_id'] for row in result} != set(group_ids):
                raise work.WorkError('Selected permission groups changed. Review the report audience again.')
            if sorted(row['id'] for row in result) != ids:
                raise work.WorkError('Selected permission groups changed. Review the report audience again.')
            if lock and not administrator(ctx):
                raise PermissionDenied('Only administrators may assign permission groups.')
            return sorted(result, key=lambda row: row['id'])
    except OperationalError:
        from .source_review import ReviewBusy
        raise ReviewBusy('Report audience is busy; no access was assigned.') from None


def validate(audience, expected, ctx, *, lock=False):
    current = bindings(audience, ctx, lock=lock)
    if current != expected:
        raise work.WorkError('Selected permission groups changed. Review the report audience again.')
    return current


def assign(report, selected):
    """Called after locked validation, inside report/artifact/audit activation."""
    if not connection.in_atomic_block:
        raise work.WorkError('Report assignments require an atomic activation.')
    ReportPermissionGrant.objects.bulk_create([
        ReportPermissionGrant(report=report, grant_id=row['id']) for row in selected])
