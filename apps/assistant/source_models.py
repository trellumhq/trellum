"""Explicit source-read consent and bounded, durable assistant query records."""
from __future__ import annotations

import re
import uuid

from django.conf import settings
from django.core.exceptions import ValidationError
from django.core.validators import MinValueValidator
from django.db import models, transaction
from django.db.models.signals import m2m_changed
from django.dispatch import receiver
from django.utils import timezone

from trellum.data.assistant_sql import SQL_TYPES as SQL_SOURCE_TYPES

MAX_RELATIONS = 100
MAX_PRINCIPALS = 500
RELATION = re.compile(r"[A-Za-z_][A-Za-z0-9_]{0,62}\.[A-Za-z_][A-Za-z0-9_]{0,62}\Z")


def validate_relations(value):
    if (
        not isinstance(value, list) or not 1 <= len(value) <= MAX_RELATIONS
        or any(not isinstance(v, str) or not RELATION.fullmatch(v) for v in value)
        or len(set(value)) != len(value)
    ):
        raise ValidationError("Choose 1–100 distinct, explicitly schema-qualified relations.")
    if any(v.split('.')[0].lower() in {"pg_catalog", "information_schema"}
           or v.split('.')[0].lower().startswith("pg_") for v in value):
        raise ValidationError("System relations cannot be granted.")


TABULAR_TYPES = ("file", "google_sheets", "onedrive")
SUPPORTED_ASSISTANT_TYPES = (*SQL_SOURCE_TYPES, "http_api", *TABULAR_TYPES)


def validate_api_paths(value):
    from trellum.data.assistant_http_api import ApiRequestRejected, validate_endpoint_prefixes
    try:
        validate_endpoint_prefixes(value)
    except ApiRequestRejected as exc:
        raise ValidationError(str(exc)) from None


def validate_sheet_targets(value):
    from trellum.data.assistant_tabular import TabularRequestRejected, validate_sheet_targets as _validate_sheets
    try:
        _validate_sheets(value)
    except TabularRequestRejected as exc:
        raise ValidationError(str(exc)) from None


def validate_grant_targets(value):
    if not isinstance(value, list) or not 1 <= len(value) <= MAX_RELATIONS or any(not isinstance(v, str) for v in value):
        raise ValidationError("Choose 1–100 allowed tables/views, API path prefixes, or sheet names (or '*').")
    if value and value[0].strip().startswith("/"):
        validate_api_paths(value)
    elif value and all(RELATION.fullmatch(v) for v in value):
        validate_relations(value)
    else:
        validate_sheet_targets(value)


def source_wildcard_targets(ds_type: str) -> list[str]:
    """Full source-level access target for standalone framework executors."""
    return ["/"] if ds_type == "http_api" else ["*"]


_UNSET = object()


def validate_source_eligible(ds, *, studio=None, declaration=_UNSET):
    """Validate that ``ds`` supports AI assistant reads."""
    from apps.datasources.models import credential_binding_mismatch
    from apps.datasources.status import declaration_for, effective_fields

    decl = declaration_for(ds, studio=studio) if declaration is _UNSET else declaration
    if studio is not None and decl is not None and decl.type != ds.type:
        raise ValidationError("The repository and Chat connection use different data source types.")
    fields = effective_fields(decl, ds)
    if ds.type in SQL_SOURCE_TYPES:
        if any(fields.get(k) for k in fields if k.startswith("ssh_")):
            raise ValidationError("Chat SQL reads require a direct connection; SSH-tunneled reads are not available.")
        if ds.type in ("sqlite", "duckdb") and not str(fields.get("path") or "").strip():
            raise ValidationError("Configure the database file path on this connection first.")
        if ds.type == "bigquery" and not str(fields.get("credentials_json") or "").strip():
            raise ValidationError("BigQuery Chat reads require explicit service-account credentials JSON.")
        if ds.type == "bigquery" and not str(fields.get("schema") or "").strip():
            raise ValidationError("Set the BigQuery Dataset on this connection before enabling Chat reads.")
    elif ds.type == "http_api":
        from trellum.data.assistant_http_api import (
            ApiRequestRejected,
            parse_bool,
            validate_base_url,
            validate_post_paths,
        )

        mismatch = credential_binding_mismatch(decl, ds)
        if mismatch:
            raise ValidationError(mismatch)
        try:
            validate_base_url(str(fields.get("base_url") or ""))
            if parse_bool(fields.get("allow_post"), default=False):
                validate_post_paths(fields.get("allowed_post_paths"))
        except ApiRequestRejected as exc:
            raise ValidationError(str(exc)) from None
    elif ds.type in TABULAR_TYPES:
        path = str(fields.get("path") or "").strip()
        if not path:
            raise ValidationError("Configure the file path or spreadsheet URL on the data source first.")
        if ds.type in ("file", "onedrive"):
            import os
            from trellum.data.assistant_tabular import SUPPORTED_FILE_EXTS
            ext = os.path.splitext(path)[1].lower()
            if ext not in SUPPORTED_FILE_EXTS:
                raise ValidationError("Only .csv, .xlsx, and .parquet files support assistant reads.")
        if ds.type == "google_sheets":
            if not str(fields.get("credentials_json") or "").strip():
                raise ValidationError("Google Sheets assistant reads require inline service-account credentials JSON.")
        if ds.type == "onedrive":
            missing = [k for k in ("tenant_id", "client_id", "client_secret", "site_url") if not str(fields.get(k) or "").strip()]
            if missing:
                raise ValidationError("OneDrive/SharePoint assistant reads require tenant_id, client_id, client_secret, site_url, and file path.")
            from trellum.data.assistant_tabular import TabularRequestRejected, normalize_sharepoint_site_ref
            try:
                normalize_sharepoint_site_ref(str(fields.get("site_url") or ""))
            except TabularRequestRejected as exc:
                raise ValidationError(str(exc)) from None
    else:
        raise ValidationError("This source stores a value or asset rather than a Chat-readable dataset.")


def is_source_eligible(ds, *, studio=None, declaration=_UNSET) -> bool:
    """Return True when ``ds`` passes eligibility and path safety checks."""
    try:
        decl = declaration
        if decl is _UNSET:
            from apps.datasources.status import declaration_for

            decl = declaration_for(ds, studio=studio)
        validate_source_eligible(ds, studio=studio, declaration=decl)
        if ds.type in ("file", "sqlite", "duckdb"):
            from apps.datasources.materialize import resolve_path
            from apps.datasources.status import effective_fields

            fields = effective_fields(decl, ds)
            resolve_path(ds, str(fields.get("path") or "").strip())
    except (ValidationError, ValueError):
        return False
    return True


class OrgSourcePolicy(models.Model):
    """Organization-level AI read ceiling for an organization-scoped DataSource."""

    datasource = models.OneToOneField("datasources.DataSource", on_delete=models.CASCADE, related_name="org_assistant_policy")
    org = models.ForeignKey("orgs.Organization", on_delete=models.CASCADE, related_name="org_source_policies")
    enabled = models.BooleanField(default=False)
    relations = models.JSONField(default=list, blank=True)
    all_members = models.BooleanField(blank=True, null=True)
    users = models.ManyToManyField(settings.AUTH_USER_MODEL, blank=True, related_name="org_source_policies")
    groups = models.ManyToManyField("orgs.PermissionGroup", blank=True, related_name="org_source_policies")
    revision = models.PositiveIntegerField(default=1, validators=[MinValueValidator(1)])
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["datasource__name", "pk"]

    def clean(self):
        super().clean()
        if self.datasource_id and self.org_id:
            ds = self.datasource
            if ds.studio_id is not None or ds.org_id != self.org_id:
                raise ValidationError("Organization source policies apply only to organization-scoped data sources.")
            if self.enabled:
                validate_source_eligible(ds, studio=None)
        if self.pk:
            if self.groups.exclude(org_id=self.org_id).exists():
                raise ValidationError("Organization source policy groups must belong to the organization.")
            if self.users.exclude(org_memberships__org_id=self.org_id).exists():
                raise ValidationError("Organization source policy users must belong to the organization.")

    def save(self, *args, **kwargs):
        self.full_clean()
        return super().save(*args, **kwargs)


class SourceAccessRequest(models.Model):
    """User-initiated request for AI read access to a discoverable restricted data source."""

    PENDING, APPROVED, DENIED, CANCELLED = "pending", "approved", "denied", "cancelled"
    STATUS_CHOICES = [(s, s) for s in (PENDING, APPROVED, DENIED, CANCELLED)]

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    org = models.ForeignKey("orgs.Organization", on_delete=models.CASCADE, related_name="source_access_requests")
    studio = models.ForeignKey("studios.Studio", on_delete=models.CASCADE, related_name="source_access_requests")
    datasource = models.ForeignKey("datasources.DataSource", on_delete=models.CASCADE, related_name="access_requests")
    requester = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="source_access_requests")
    session = models.ForeignKey("assistant.AssistantSession", on_delete=models.SET_NULL, null=True, blank=True, related_name="+", db_index=False)
    reason = models.CharField(max_length=500, blank=True)
    status = models.CharField(max_length=12, choices=STATUS_CHOICES, default=PENDING)
    decided_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True, related_name="+", db_index=False)
    decision_note = models.CharField(max_length=500, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    decided_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["-created_at"]
        constraints = [
            models.UniqueConstraint(
                fields=["studio", "datasource", "requester"],
                condition=models.Q(status="pending"),
                name="assistant_source_req_pending_uniq",
            ),
        ]
        indexes = [
            models.Index(fields=["studio", "status", "-created_at"], name="assistant_sreq_studio_idx"),
            models.Index(fields=["org", "datasource", "status", "-created_at"], name="assistant_sreq_org_idx"),
        ]


class SourceReadGrant(models.Model):
    """Opt-in to source reads and egress to the organization's assistant provider."""

    studio = models.ForeignKey("studios.Studio", on_delete=models.CASCADE, related_name="source_read_grants")
    datasource = models.ForeignKey("datasources.DataSource", on_delete=models.CASCADE, related_name="assistant_grants")
    enabled = models.BooleanField(default=False)
    relations = models.JSONField(default=list, blank=True)
    all_members = models.BooleanField(blank=True, null=True)
    users = models.ManyToManyField(settings.AUTH_USER_MODEL, blank=True, related_name="source_read_grants")
    groups = models.ManyToManyField("orgs.PermissionGroup", blank=True, related_name="source_read_grants")
    revision = models.PositiveIntegerField(default=1, validators=[MinValueValidator(1)])
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["datasource__name", "pk"]
        constraints = [models.UniqueConstraint(fields=["studio", "datasource"], name="assistant_source_studio_unique")]

    def clean(self):
        super().clean()
        if self.studio_id and self.datasource_id:
            ds = self.datasource
            if not (ds.studio_id == self.studio_id or (ds.studio_id is None and ds.org_id == self.studio.org_id)):
                raise ValidationError("The source must belong to this studio or its organization.")
            if self.enabled:
                validate_source_eligible(ds, studio=self.studio)
        if self.pk:
            if self.groups.exclude(org_id=self.studio.org_id).exists():
                raise ValidationError("Source grant groups must belong to the organization.")
            if self.users.exclude(org_memberships__org_id=self.studio.org_id).exists():
                raise ValidationError("Source grant users must belong to the organization.")

    def save(self, *args, **kwargs):
        from apps.datasources.source_mutations import source_binding_mutation, validate_effective_binding
        with source_binding_mutation(org_id=self.studio.org_id, name=self.datasource.name):
            if self.enabled:
                validate_effective_binding(self.studio, self.datasource)
            self.full_clean()
            return super().save(*args, **kwargs)


@receiver(m2m_changed, sender=OrgSourcePolicy.users.through)
@receiver(m2m_changed, sender=OrgSourcePolicy.groups.through)
def validate_org_policy_principals(sender, instance, action, reverse, model, pk_set, **kwargs):
    """Validate additions from either side for organization source policies."""
    if action != "pre_add" or not pk_set:
        return
    from apps.orgs.models import OrgMembership

    is_users = sender is OrgSourcePolicy.users.through
    policies = OrgSourcePolicy.objects.filter(pk__in=pk_set) if reverse else [instance]
    for policy in policies:
        ids = {instance.pk} if reverse else pk_set
        existing = policy.users if is_users else policy.groups
        if existing.count() + len(ids - set(existing.filter(pk__in=ids).values_list("pk", flat=True))) > MAX_PRINCIPALS:
            raise ValidationError("An organization source policy supports at most 500 principals of each kind.")
        valid = (OrgMembership.objects.filter(org_id=policy.org_id, user_id__in=ids).count()
                 if is_users else model.objects.filter(pk__in=ids, org_id=policy.org_id).count()
                 if not reverse else int(instance.org_id == policy.org_id))
        if valid != len(ids):
            raise ValidationError("Organization source policy principals must belong to the organization.")


@receiver(m2m_changed, sender=SourceReadGrant.users.through)
@receiver(m2m_changed, sender=SourceReadGrant.groups.through)
def validate_grant_principals(sender, instance, action, reverse, model, pk_set, **kwargs):
    """Validate additions from either side; queryset writes still fail closed at use."""
    if action != "pre_add" or not pk_set:
        return
    from apps.orgs.models import OrgMembership

    is_users = sender is SourceReadGrant.users.through
    grants = SourceReadGrant.objects.filter(pk__in=pk_set).select_related("studio") if reverse else [instance]
    for grant in grants:
        ids = {instance.pk} if reverse else pk_set
        existing = grant.users if is_users else grant.groups
        if existing.count() + len(ids - set(existing.filter(pk__in=ids).values_list("pk", flat=True))) > MAX_PRINCIPALS:
            raise ValidationError("A source grant supports at most 500 principals of each kind.")
        valid = (OrgMembership.objects.filter(org_id=grant.studio.org_id, user_id__in=ids).count()
                 if is_users else model.objects.filter(pk__in=ids, org_id=grant.studio.org_id).count()
                 if not reverse else int(instance.org_id == grant.studio.org_id))
        if valid != len(ids):
            raise ValidationError("Source grant principals must belong to the organization.")


from .storage_querysets import ReceiptQuerySet


class SourceQuerySet(ReceiptQuerySet):
    @transaction.atomic
    def update(self, **values):
        from .work import lock_scope
        lock_scope()
        protected = {'result_expired_at', 'result_digest', 'result_byte_count'}
        if protected & values.keys():
            raise ValidationError('Source result evidence is immutable.')
        if 'result' in values and self.filter(state='succeeded').exists():
            raise ValidationError('Completed source result bytes are immutable.')
        if set(values) & {'result', 'state', 'finished_at', 'accepted_at', 'started_at',
                          'grant', 'grant_id', 'policy_fingerprint', 'kind'} and self.filter(result_expired_at__isnull=False).exists():
            raise ValidationError('Expired source results cannot be refilled.')
        return super().update(**values)

    def bulk_update(self, *args, **kwargs):
        raise ValidationError('Source receipts require accounted updates.')

    def bulk_create(self, objs, **kwargs):
        if kwargs.get('update_conflicts'):
            raise ValidationError('Source results cannot be replaced by an upsert.')
        return super().bulk_create(objs, **kwargs)

    def _erase_generated_result(self, *, identity, expired_at, digest, byte_count):
        # ReceiptQuerySet accounts the exact serialized delta in the same tx.
        from django.db import connection
        if expired_at is None or not connection.in_atomic_block:
            raise ValidationError('Source erasure needs a factual timestamp and transaction.')
        rows = self.filter(pk=identity, state='succeeded', finished_at__isnull=False,
            result_expired_at__isnull=True).filter(
                models.Q(result_digest__isnull=True) | models.Q(result_digest=digest)).filter(
                models.Q(result_byte_count__isnull=True) | models.Q(result_byte_count=byte_count))
        return ReceiptQuerySet.update(rows,
            result={}, result_expired_at=expired_at, result_digest=digest,
            result_byte_count=byte_count)


class SourceQuery(models.Model):
    objects = SourceQuerySet.as_manager()
    ACCEPTED, RUNNING, SUCCEEDED, FAILED, CANCELLED, UNCONFIRMED = (
        "accepted", "running", "succeeded", "failed", "cancelled", "unconfirmed"
    )
    ACTIVE_STATES = (ACCEPTED, RUNNING)
    STATES = [(s, s) for s in (ACCEPTED, RUNNING, SUCCEEDED, FAILED, CANCELLED, UNCONFIRMED)]
    QUERY, DESCRIBE, API, TABULAR = "query", "describe", "api", "tabular"

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    org = models.ForeignKey("orgs.Organization", on_delete=models.CASCADE, related_name="+")
    studio = models.ForeignKey("studios.Studio", on_delete=models.CASCADE, related_name="+")
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="+")
    session = models.ForeignKey("assistant.AssistantSession", on_delete=models.CASCADE, related_name="source_queries")
    grant = models.ForeignKey(SourceReadGrant, on_delete=models.CASCADE, related_name="queries")
    state = models.CharField(max_length=12, choices=STATES, default=ACCEPTED)
    kind = models.CharField(max_length=8, choices=[(QUERY, QUERY), (DESCRIBE, DESCRIBE), (API, API), (TABULAR, TABULAR)])
    sql = models.TextField(blank=True, max_length=16384)
    policy_fingerprint = models.CharField(max_length=64)
    idempotency_key = models.CharField(max_length=80, blank=True)
    result = models.JSONField(default=dict, blank=True)
    result_expired_at = models.DateTimeField(null=True)
    result_digest = models.CharField(max_length=64, null=True)
    result_byte_count = models.PositiveIntegerField(null=True)
    message = models.CharField(max_length=200, blank=True)
    accepted_at = models.DateTimeField(default=timezone.now)
    chat_resume_at = models.DateTimeField(null=True)
    started_at = models.DateTimeField(null=True, blank=True)
    finished_at = models.DateTimeField(null=True, blank=True)
    lease_expires_at = models.DateTimeField(null=True, blank=True)
    lease_token = models.UUIDField(null=True, blank=True)
    cancel_requested = models.BooleanField(default=False)
    backend_pid = models.IntegerField(null=True, blank=True)
    worker_id = models.CharField(max_length=100, blank=True)

    @transaction.atomic
    def save(self, *args, **kwargs):
        from .work import lock_scope
        from .storage import record_receipt, model_payload, prepare_record, FRAME_BYTES
        lock_scope()
        if not self._state.adding:
            old = type(self).objects.filter(pk=self.pk).values('session_id', 'org_id', 'studio_id', 'user_id').get()
            if any(getattr(self, key) != value for key, value in old.items()):
                raise ValidationError('Durable receipt scope cannot be changed.')
        if not self._state.adding:
            evidence = type(self).objects.filter(pk=self.pk).values(
                'result_expired_at', 'result_digest', 'result_byte_count', 'result',
                'state', 'finished_at', 'accepted_at', 'started_at', 'grant_id', 'policy_fingerprint', 'kind').get()
            if evidence['state'] == self.SUCCEEDED and self.result != evidence['result']:
                raise ValidationError('Completed source result bytes are immutable.')
            if evidence['result_expired_at'] is not None and any(
                    getattr(self, key) != value for key, value in evidence.items()):
                raise ValidationError('Expired source results cannot be changed or refilled.')
            if any(evidence[key] is not None and evidence[key] != getattr(self, key)
                   for key in ('result_digest', 'result_byte_count')):
                raise ValidationError('Source result evidence is immutable.')
            if self.result_expired_at != evidence['result_expired_at']:
                raise ValidationError('Use sanctioned source result erasure.')
        if self.state == self.SUCCEEDED and self.result and self.result_expired_at is None:
            from .work import digest
            from .generated_data_retention import result_size
            actual_digest, actual_size = digest(self.result), result_size(self.result)
            if (self.result_digest not in (None, actual_digest)
                    or self.result_byte_count not in (None, actual_size)):
                raise ValidationError('Source result evidence is immutable.')
            self.result_digest, self.result_byte_count = actual_digest, actual_size
            if kwargs.get('update_fields') is not None:
                kwargs['update_fields'] = list(set(kwargs['update_fields']) | {'result_digest', 'result_byte_count'})
        if self._state.adding:
            kwargs['force_insert'] = True
            if self.state in (*self.ACTIVE_STATES, self.UNCONFIRMED):
                from .storage import source_admission
                source_admission(self.session, key=self.idempotency_key or ('row:' + str(self.pk)),
                    grant_id=self.grant_id, kind=self.kind, sql=self.sql, fingerprint=self.policy_fingerprint)
            prepare_record(
                self,
                self.session_id,
                recovery=(FRAME_BYTES + 524288) if self.state in (*self.ACTIVE_STATES, self.UNCONFIRMED) else 0,
            )
        super().save(*args, **kwargs)
        record_receipt(self, self.session_id, model_payload(self))

    class Meta:
        indexes = [
            models.Index(fields=['org', 'finished_at', 'id'],
                condition=models.Q(state='succeeded', result_expired_at__isnull=True), name='assistant_query_result_age_idx'),
            models.Index(fields=["chat_resume_at", "id"],
                condition=models.Q(chat_resume_at__isnull=False), name="assistant_source_resume_idx"),
            models.Index(fields=["state", "accepted_at"], name="assistant_source_pending_idx"),
            models.Index(fields=["state", "lease_expires_at"], name="assistant_source_lease_idx"),
            models.Index(fields=["accepted_at"], condition=~models.Q(idempotency_key=""), name="assistant_source_key_age_idx"),
        ]
        constraints = [
            models.UniqueConstraint(fields=["user", "session", "idempotency_key"], condition=~models.Q(idempotency_key=""), name="assistant_source_request_unique"),
            models.UniqueConstraint(fields=["session"], condition=models.Q(state__in=("accepted", "running")), name="assistant_source_session_active"),
        ]


class SourceExecutionReservation(models.Model):
    """Non-content capacity reservation surviving all source/session cascades."""

    id = models.UUIDField(primary_key=True)
    organization_id = models.BigIntegerField(db_index=True)
    lease_token = models.UUIDField()
    expires_at = models.DateTimeField(db_index=True)
