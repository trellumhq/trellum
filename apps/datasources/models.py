"""Per-studio data sources, stored in the portal DB with encrypted
credentials. The framework never reads this table: before every run the
worker materializes ``data-sources/config.yaml`` + ``TRELLUM_DS_<id>_*`` env vars
that satisfy the framework's existing resolver contract exactly
(trellum/data/resolvers.py::LocalEnvResolver)."""
from __future__ import annotations

import re

from django.conf import settings
from django.core.serializers.json import DjangoJSONEncoder
from django.core.validators import RegexValidator
from django.db import models
from django.utils import timezone

from trellum.data.beta_connectors import BETA_TYPES, CONFIG_FIELDS as BETA_CONFIG_FIELDS, SECRET_FIELDS as BETA_SECRET_FIELDS

from apps.core.crypto import EncryptedJSONField

name_validator = RegexValidator(
    r"^[a-zA-Z0-9][a-zA-Z0-9_-]{0,63}$",
    "Source names are 1-64 chars: letters, digits, underscore, hyphen "
    "(reports reference this name in report.yaml).",
)

#: Which stored keys become which env-var suffixes for credentialed types.
#: Hand-kept, and held in step with the framework's private
#: ``resolvers._ENV_SUFFIXES`` by tests/test_materialize.py::TestFrameworkLockstep.
ENV_SUFFIXES = {
    "host": "HOST",
    "port": "PORT",
    "database": "DB",
    "user": "USER",
    "password": "PASS",
    "project": "PROJECT",
    "credentials_json": "CREDENTIALS_JSON",
    "credentials_path": "CREDENTIALS_PATH",
    "account": "ACCOUNT",
    "warehouse": "WAREHOUSE",
    "schema": "SCHEMA",
    "catalog": "CATALOG",
    "http_path": "HTTP_PATH",
    "access_token": "ACCESS_TOKEN",
    "secure": "SECURE",
    "tls_mode": "TLS_MODE",
    "tls_ca_cert": "TLS_CA_CERT",
    "tenant_id": "TENANT_ID",
    "client_id": "CLIENT_ID",
    "client_secret": "CLIENT_SECRET",
    "site_url": "SITE_URL",
    "path": "PATH",
    "ssh_host": "SSH_HOST",
    "ssh_port": "SSH_PORT",
    "ssh_user": "SSH_USER",
    "ssh_private_key": "SSH_PRIVATE_KEY",
    "ssh_password": "SSH_PASSWORD",
    "ssh_host_key": "SSH_HOST_KEY",
    "new_connection_per_query": "NEW_CONNECTION_PER_QUERY",
    "base_url": "BASE_URL",
    "auth_mode": "AUTH_MODE",
    "auth_param": "AUTH_PARAM",
    "allow_post": "ALLOW_POST",
    "allowed_post_paths": "ALLOWED_POST_PATHS",
}


#: Non-secret keys live in ``config``; secret keys live encrypted in
#: ``credentials``. The materializer merges both into the child env.
SCALAR_TYPES = ("string", "secret", "text", "number", "boolean", "json")

FIREBASE_ID_FIELDS = ("property_id", "stream_id")


RESTRICTED_CREDENTIAL_TYPES = frozenset((*BETA_TYPES, "firebase_analytics"))
BETA_CONFIG_KEYS = {key for fields in BETA_CONFIG_FIELDS.values() for key in fields}
BETA_SECRET_KEYS = {key for fields in BETA_SECRET_FIELDS.values() for key in fields}
BETA_OPTIONAL_FIELDS = {"login_customer_id", "team_id", "aws_session_token"}
BETA_CHOICES = (
    ("google_play", "Google Play Console"),
    ("google_ads", "Google Ads"),
    ("appsflyer", "AppsFlyer"),
    ("stripe", "Stripe"),
    ("adjust", "Adjust"),
    ("revenuecat", "RevenueCat"),
    ("vercel", "Vercel"),
    ("s3", "Amazon S3"),
)

CONFIG_KEYS = {
    *BETA_CONFIG_KEYS,
    *FIREBASE_ID_FIELDS,
    "secret", "secret_reference", "mode",
    "host", "port", "database", "path", "upload", "project", "account",
    "warehouse", "schema", "catalog", "http_path", "secure",
    "tls_mode", "tls_ca_cert",
    "tenant_id", "client_id", "site_url", "credentials_path",
    "ssh_host", "ssh_port", "ssh_user", "ssh_host_key",
    "new_connection_per_query",
    "base_url", "auth_mode", "auth_param", "allow_post", "allowed_post_paths",
}
CREDENTIAL_KEYS = {
    *BETA_SECRET_KEYS,
    "value",
    "user", "password", "client_secret", "credentials_json", "access_token",
    "ssh_private_key", "ssh_password",
}

#: An SSH tunnel is available to every host/port type; the framework opens it
#: when ``ssh_host`` is set (trellum/data/ssh_tunnel.py). ``ssh_host_key`` is
#: the bastion's public key: pinned when given, unverified otherwise.
SSH_FIELDS = ["ssh_host", "ssh_port", "ssh_user", "ssh_private_key", "ssh_password", "ssh_host_key"]


#: Fields that mean "this source can connect" per type.
REQUIRED_FIELDS = {
    "vertica": ["host", "user", "password"],
    "postgres": ["host", "user", "password"],
    "mysql": ["host", "user", "password"],
    "clickhouse": ["host", "user", "password"],
    "sqlserver": ["host", "user", "password"],
    "redshift": ["host", "user", "password"],
    # A password is optional: without one Trino connects unauthenticated.
    "trino": ["host", "user"],
    "databricks": ["host", "http_path", "access_token"],
    "snowflake": ["account", "user", "password"],
    "bigquery": ["project"],
    # Both credentials are optional: without one the framework falls back to
    # Application Default Credentials on the worker.
    "google_sheets": ["path"],
    "firebase_analytics": [*FIREBASE_ID_FIELDS, "credentials_json"],
    "onedrive": ["tenant_id", "client_id", "client_secret", "site_url"],
    "sqlite": ["path"],
    "duckdb": ["path"],
    "file": ["path"],
    "image": ["path"],
    "http_api": ["base_url"],
}

#: ALL fields that are relevant per type — the settings form shows exactly
#: these and the save path drops everything else, so switching a source's
#: type can never leave stale credentials behind.
#:
#: "path" and "upload" are INDEPENDENT for the file-ish types, and must stay
#: that way: "path" is where the bytes live, "upload" is whether the portal may
#: replace them. A file committed in the repo that an analyst also refreshes
#: by hand between pushes is a real and supported combination.
#:
#: Ports are left to the framework driver's default when blank (5432, 1433,
#: 5439, 8080, ...), so no type carries a default port here.
TLS_FIELDS = ["tls_mode", "tls_ca_cert"]

TYPE_FIELDS = {
    "postgres": ["host", "port", "database", "user", "password", *TLS_FIELDS, "new_connection_per_query", *SSH_FIELDS],
    "mysql": ["host", "port", "database", "user", "password", *TLS_FIELDS, "new_connection_per_query", *SSH_FIELDS],
    "vertica": ["host", "port", "database", "user", "password", *TLS_FIELDS, "new_connection_per_query", *SSH_FIELDS],
    "clickhouse": ["host", "port", "database", "user", "password", *TLS_FIELDS, "new_connection_per_query", *SSH_FIELDS],
    "sqlserver": ["host", "port", "database", "schema", "user", "password", *TLS_FIELDS, "new_connection_per_query", *SSH_FIELDS],
    "redshift": ["host", "port", "database", "schema", "user", "password", *TLS_FIELDS, "new_connection_per_query", *SSH_FIELDS],
    "trino": ["host", "port", "user", "password", "catalog", "schema", "secure", *TLS_FIELDS, "new_connection_per_query", *SSH_FIELDS],

    "databricks": ["host", "http_path", "access_token", "catalog", "schema", "new_connection_per_query"],
    "snowflake": ["account", "warehouse", "schema", "database", "user", "password", "new_connection_per_query"],
    "bigquery": ["project", "schema", "credentials_json", "credentials_path", "new_connection_per_query"],
    # "path" is the spreadsheet URL or ID, not a file: the framework reads it
    # through the resolver like any other connection field. The service
    # account is either stored here (credentials_json) or a file on the
    # worker (credentials_path); the framework prefers the inline one.
    "google_sheets": ["path", "credentials_json", "credentials_path"],
    "firebase_analytics": REQUIRED_FIELDS["firebase_analytics"],
    "sqlite": ["path", "upload"],
    "duckdb": ["path", "upload"],
    "file": ["path", "upload", "mode"],
    "image": ["path", "upload"],
    "onedrive": ["tenant_id", "client_id", "client_secret", "site_url", "path"],
    "http_api": ["base_url", "auth_mode", "auth_param", "allow_post", "allowed_post_paths", "access_token", "user", "password"],
}

TYPE_FIELDS.update({
    kind: [*BETA_CONFIG_FIELDS[kind], *BETA_SECRET_FIELDS[kind]] for kind in BETA_TYPES
})
REQUIRED_FIELDS.update({
    kind: [key for key in TYPE_FIELDS[kind] if key not in BETA_OPTIONAL_FIELDS]
    for kind in BETA_TYPES
})
TYPE_FIELDS.update({kind: ["value", "secret", "secret_reference"] for kind in SCALAR_TYPES})
REQUIRED_FIELDS.update({kind: [] for kind in SCALAR_TYPES})

#: Types whose config.yaml entry is inline-path only (no resolver involved).
#: "image" is a portal-side refinement of "file" (image uploads/previews);
#: the framework sees it as a plain file entry.
INLINE_TYPES = ("sqlite", "duckdb", "file", "image")

#: Paths under this prefix are rewritten by git sync (see gitsync._copy_reports),
#: so an upload there survives only until the next pull of that report.
GIT_MANAGED_PREFIX = "reports/"

#: Types that may be shared at ORGANIZATION level — every type. A file-ish
#: source at org scope is always portal-managed (``upload``): its bytes live in
#: ``Organization.datasources_dir`` and the materializer writes that ABSOLUTE
#: path into every studio's config.yaml, so one uploaded file serves the whole
#: organization. Only the repo-backed variant stays studio-only, since a
#: repo-relative path resolves against one studio's project root.
ORG_ALLOWED_TYPES = (
    "postgres", "mysql", "vertica", "clickhouse", "sqlserver", "redshift",
    "trino", "databricks", "snowflake", "bigquery", "google_sheets", "firebase_analytics",
    "onedrive", "sqlite", "duckdb", "file", "image", "http_api", *SCALAR_TYPES, *BETA_TYPES,
)


def valid_firebase_id(value) -> bool:
    from trellum.data.firebase_analytics import ID_PATTERN

    if type(value) is int and 0 < value < 10**20:
        value = str(value)
    return isinstance(value, str) and re.fullmatch(ID_PATTERN, value) is not None


def firebase_declared_ids(config: dict) -> dict[str, str]:
    """Normalize repository IDs and keep explicitly invalid overrides missing."""
    return {
        key: str(config[key]) if valid_firebase_id(config[key]) else ""
        for key in FIREBASE_ID_FIELDS
        if key in config
    }


def beta_declared_config(kind: str, config: dict) -> dict[str, str]:
    """Accept only flat provider configuration from a repository."""
    result = {}
    for key in BETA_CONFIG_FIELDS[kind]:
        if key not in config:
            continue
        value = config[key]
        if type(value) is int and key in {"customer_id", "login_customer_id"} and 0 < value < 10**10:
            value = str(value)
        if not isinstance(value, str) or len(value) > 4096:
            value = ""
        result[key] = value if key == "object_key" else value.strip()
    return result


def beta_resource(kind: str, config: dict, declared_config: dict | None = None) -> dict[str, str]:
    """The provider identifiers an administrator approves with these credentials."""
    fields = beta_declared_config(kind, config)
    fields.update(beta_declared_config(kind, declared_config or {}))
    return {key: value for key, value in fields.items() if value}


def missing_required(type_: str, fields: dict) -> list[str]:
    """``REQUIRED_FIELDS`` of ``type_`` that ``fields`` leaves blank."""
    return [
        key
        for key in REQUIRED_FIELDS.get(type_, [])
        if not str(fields.get(key) or "").strip()
        or (type_ == "firebase_analytics" and key in FIREBASE_ID_FIELDS and not valid_firebase_id(fields.get(key)))
    ]


def http_api_origin(base_url: str) -> str:
    """Canonical ``scheme://host:port`` origin for HTTP API credential binding."""
    from urllib.parse import urlsplit

    raw = str(base_url or "").strip()
    if not raw:
        return ""
    parsed = urlsplit(raw)
    scheme = (parsed.scheme or "").lower()
    if scheme not in ("http", "https") or not parsed.hostname:
        return ""
    try:
        port = parsed.port or (443 if scheme == "https" else 80)
    except ValueError:
        return ""
    host = parsed.hostname.lower()
    if ":" in host:
        host = f"[{host}]"
    return f"{scheme}://{host}:{port}"


def has_http_api_credentials(credentials: dict | None) -> bool:
    """True when any HTTP API credential field holds a non-empty secret/user."""
    creds = credentials or {}
    return any(str(creds.get(k) or "") != "" for k in ("access_token", "user", "password"))


def credential_binding_for(fields: dict) -> dict | None:
    """Origin + auth_mode snapshot that stored HTTP API credentials are bound to."""
    if not has_http_api_credentials(fields):
        return None
    return {
        "origin": http_api_origin(str(fields.get("base_url") or "")),
        "auth_mode": str(fields.get("auth_mode") or "none").strip().lower() or "none",
    }


def credential_binding_mismatch(declaration, binding) -> str | None:
    """Check that the binding is compatible with the repository declaration.

    When a repository declaration overrides ``base_url`` or ``auth_mode`` (or
    a portal source changes them without re-saving credentials), stored bearer
    tokens or Basic passwords must not be silently forwarded to a different
    origin or auth header.
    """
    if declaration is not None and binding is not None and declaration.type != binding.type and (
        RESTRICTED_CREDENTIAL_TYPES.intersection((declaration.type, binding.type))
    ):
        return "The repository and saved source have different types. Configure credentials for the declared source."
    if binding is not None and binding.type in BETA_TYPES and binding.credentials:
        config = binding.config or {}
        declared_config = declaration.config if declaration is not None else None
        if config.get("credential_binding") != beta_resource(binding.type, config, declared_config):
            return "Provider settings changed. Review the identifiers and re-enter credentials to approve this connection."
    if binding is None or getattr(binding, "type", None) != "http_api":
        return None
    creds = getattr(binding, "credentials", None) or {}
    if not has_http_api_credentials(creds):
        return None
    b_cfg = getattr(binding, "config", None) or {}
    d_cfg = getattr(declaration, "config", None) or {} if declaration is not None else {}
    eff_base_url = str(d_cfg.get("base_url") or b_cfg.get("base_url") or "")
    eff_mode = str(d_cfg.get("auth_mode") or b_cfg.get("auth_mode") or "none").strip().lower() or "none"
    eff_origin = http_api_origin(eff_base_url)
    bound = b_cfg.get("credential_binding")
    if not isinstance(bound, dict):
        if declaration is not None:
            return (
                "Repository declaration defines or overrides this HTTP API source, "
                "but stored credentials have not been confirmed against the effective endpoint and auth mode. "
                "Re-save credentials in Data Sources to confirm."
            )
        return None
    bound_origin = http_api_origin(str(bound.get("origin") or ""))
    bound_mode = str(bound.get("auth_mode") or "").strip().lower()
    if not eff_origin or bound_origin != eff_origin or bound_mode != eff_mode:
        return (
            "HTTP API base URL or auth mode changed since credentials were saved. "
            "Re-save credentials in Data Sources before testing or running this source."
        )
    return None


class BindingQuerySet(models.QuerySet):
    def update_or_create(self, defaults=None, create_defaults=None, **kwargs):
        from apps.datasources.source_mutations import source_binding_mutation
        studio = kwargs.get("studio")
        org_id = kwargs.get("org_id") or getattr(kwargs.get("org"), "pk", None)
        if studio is None and kwargs.get("studio_id"):
            from apps.studios.models import Studio
            studio = Studio.objects.get(pk=kwargs["studio_id"])
        org_id = org_id or getattr(studio, "org_id", None)
        if org_id is None or "name" not in kwargs:
            raise ValueError("Binding upserts require an explicit owner and name.")
        with source_binding_mutation(org_id=org_id, name=kwargs["name"]):
            return super().update_or_create(defaults=defaults, create_defaults=create_defaults, **kwargs)

    def _mutation_locks(self, rows):
        from contextlib import ExitStack
        from apps.datasources.source_mutations import source_binding_mutation
        stack = ExitStack()
        try:
            keys = sorted({(getattr(row, "org_id", None) or row.studio.org_id, row.name) for row in rows})
            for org_id, name in keys:
                stack.enter_context(source_binding_mutation(org_id=org_id, name=name))
        except BaseException:
            stack.close()
            raise
        return stack

    def update(self, **kwargs):
        if {"name", "studio", "studio_id", "org", "org_id"} & kwargs.keys():
            raise ValueError("Binding identity changes must use save().")
        if {"type", "config", "credentials", "present"} & kwargs.keys():
            from django.db import transaction
            rows = list(self.select_related("studio").order_by("pk"))
            with transaction.atomic(), self._mutation_locks(rows):
                targets = self._frozen_targets(rows)
                return models.QuerySet.update(targets, **kwargs)
        return super().update(**kwargs)

    def bulk_create(self, objs, **kwargs):
        from django.db import transaction
        from apps.datasources.source_mutations import disable_shadowed_grants
        objs = list(objs)
        if kwargs.get("update_conflicts") or kwargs.get("ignore_conflicts"):
            raise ValueError("Binding upserts must use update_or_create().")
        with transaction.atomic(), self._mutation_locks(objs):
            created = super().bulk_create(objs, **kwargs)
            if self.model is DataSource:
                for row in created:
                    if row.pk is not None:
                        disable_shadowed_grants(row)
            return created

    def bulk_update(self, *args, **kwargs):
        raise ValueError("Binding changes must use save().")

    def _frozen_targets(self, rows):
        from apps.datasources.source_mutations import SourceBindingConflict
        fields = ["pk", "name", "studio_id"] + (["org_id"] if self.model is DataSource else [])
        expected = [tuple(getattr(row, field) for field in fields) for row in rows]
        targets = self.model.objects.filter(pk__in=[row.pk for row in rows])
        if list(targets.order_by("pk").values_list(*fields)) != expected:
            raise SourceBindingConflict("Source bindings changed before the mutation. Review the current bindings.")
        return targets

    def delete(self):
        from django.db import transaction
        rows = list(self.select_related("studio").order_by("pk"))
        with transaction.atomic(), self._mutation_locks(rows):
            targets = self._frozen_targets(rows)
            if self.model is DataSource:
                from apps.datasources.source_mutations import disable_shadowed_grants
                for row in rows:
                    disable_shadowed_grants(row)
            return models.QuerySet.delete(targets)


class BindingMutationMixin:
    def save(self, *args, **kwargs):
        from apps.datasources.source_mutations import source_binding_mutation, disable_shadowed_grants, SourceBindingConflict
        update_fields = kwargs.get("update_fields")
        mutation_fields = {"name", "studio", "studio_id", "org", "org_id", "type", "config", "credentials", "present"}
        if update_fields is not None and not mutation_fields.intersection(update_fields):
            return super().save(*args, **kwargs)
        identity = ["name", "studio_id"] + (["org_id"] if isinstance(self, DataSource) else [])
        old = type(self).objects.filter(pk=self.pk).values(*identity).first() if self.pk else None
        if old and (old["studio_id"] != self.studio_id or old.get("org_id") != getattr(self, "org_id", None)):
            raise SourceBindingConflict("Changing source ownership requires an explicit supported action.")
        name = self.name if old is None or update_fields is None or "name" in update_fields else old["name"]
        renamed = old is not None and old["name"] != name
        org_id = getattr(self, "org_id", None) or self.studio.org_id
        with source_binding_mutation(org_id=org_id, name=name, names=[old["name"]] if old else ()):
            if old and type(self).objects.filter(pk=self.pk).values(*identity).first() != old:
                raise SourceBindingConflict("This source changed before saving. Review the current binding.")
            if isinstance(self, DataSource) and renamed:
                disable_shadowed_grants(type(self).objects.select_related("studio__org").get(pk=self.pk))
            result = super().save(*args, **kwargs)
            if isinstance(self, DataSource) and (old is None or renamed):
                disable_shadowed_grants(self)
            return result

    def delete(self, *args, **kwargs):
        result = type(self).objects.filter(pk=self.pk).delete()
        self.pk = None
        return result


class DataSource(BindingMutationMixin, models.Model):
    objects = BindingQuerySet.as_manager()
    TYPES = [(kind, kind.title()) for kind in SCALAR_TYPES] + [
        ("postgres", "PostgreSQL"),
        ("mysql", "MySQL"),
        ("vertica", "Vertica"),
        ("clickhouse", "ClickHouse"),
        ("sqlserver", "SQL Server"),
        ("redshift", "Redshift"),
        ("trino", "Trino"),
        ("databricks", "Databricks"),
        ("snowflake", "Snowflake"),
        ("bigquery", "BigQuery"),
        ("google_sheets", "Google Sheets"),
        ("firebase_analytics", "Firebase Analytics"),
        ("sqlite", "SQLite file"),
        ("duckdb", "DuckDB file"),
        ("file", "Data file (CSV/Excel)"),
        ("image", "Image (logo, background, asset)"),
        ("onedrive", "OneDrive / SharePoint"),
        ("http_api", "HTTP API (read-only)"),
        *BETA_CHOICES,
    ]

    # Exactly one of (studio, org) is set. Studio sources belong to one
    # studio; org sources are shared by every studio in the organization
    # (a studio source with the same name shadows the org one).
    studio = models.ForeignKey(
        "studios.Studio", on_delete=models.CASCADE, related_name="data_sources",
        null=True, blank=True,
    )
    org = models.ForeignKey(
        "orgs.Organization", on_delete=models.CASCADE, related_name="data_sources",
        null=True, blank=True,
    )
    name = models.CharField(max_length=64, validators=[name_validator])
    type = models.CharField(max_length=20, choices=TYPES)
    description = models.CharField(max_length=400, blank=True)
    config = models.JSONField(default=dict, blank=True)  # non-secret fields
    credentials = EncryptedJSONField(blank=True, null=True)  # secret fields
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    updated_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name="+"
    )
    #: Outcome of the last connection check (apps.datasources.testing.run_check).
    last_check_at = models.DateTimeField(null=True, blank=True)
    last_check_ok = models.BooleanField(null=True, blank=True)
    last_check_error = models.TextField(blank=True, default="")
    #: Set on rows that predate declaration sync; cleared by the studio's first
    #: sync so an undeclared row reads as "not in repo" only once that is known.
    awaiting_first_sync = models.BooleanField(default=False)
    ai_discoverable = models.BooleanField(
        null=True,
        blank=True,
        help_text="When false, unauthorized users and AI chat are not told this source exists.",
    )

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["studio", "name"], name="uniq_source_per_studio"),
            models.UniqueConstraint(fields=["org", "name"], name="uniq_source_per_org"),
            models.CheckConstraint(
                name="source_has_exactly_one_scope",
                condition=(
                    models.Q(studio__isnull=False, org__isnull=True)
                    | models.Q(studio__isnull=True, org__isnull=False)
                ),
            ),
        ]
        ordering = ["name"]

    @property
    def scope(self) -> str:
        return "studio" if self.studio_id else "org"

    @property
    def owner_org(self):
        return self.org if self.org_id else self.studio.org

    @property
    def is_ai_discoverable(self) -> bool:
        return self.ai_discoverable is not False

    def __str__(self) -> str:
        owner = self.studio if self.studio_id else self.org
        return f"{owner}/{self.name} ({self.type})"

    @property
    def env_prefix(self) -> str:
        return f"TRELLUM_DS_{self.pk}"

    def all_fields(self) -> dict:
        return {**(self.config or {}), **(self.credentials or {})}

    def missing_fields(self) -> list[str]:
        return missing_required(self.type, self.all_fields())

    def scrub(self, text: str) -> str:
        """``text`` with every stored secret replaced -- for driver errors,
        which may echo their connection arguments. The user name stays."""
        import base64
        import json

        from trellum.data.assistant_http_api import expand_secret_variants, scrub_with_variants

        raw_vals: list[object] = []
        creds = self.credentials or {}
        for key, secret in creds.items():
            if key == "user" or secret is None or secret == "":
                continue
            raw_vals.append(secret)
            if key == "credentials_json":
                try:
                    parsed = json.loads(str(secret))
                    if isinstance(parsed, dict):
                        for k in ("private_key", "private_key_id", "client_secret"):
                            v = parsed.get(k)
                            if v is not None and v != "":
                                raw_vals.append(v)
                except ValueError:
                    pass
        user = str(creds.get("user") or "")
        password = str(creds.get("password") or "")
        if password:
            raw_vals.append(base64.b64encode(f"{user}:{password}".encode("utf-8")).decode("ascii"))
        variants = expand_secret_variants(raw_vals, min_len=1)
        return scrub_with_variants(text, variants, replacement="***")

    @property
    def is_configured(self) -> bool:
        return not self.missing_fields()

    @property
    def is_uploaded(self) -> bool:
        """True when the portal may write this source's file.

        Not "the file is not in git" — a repo-backed path can be uploadable
        too. This only answers whether the upload endpoint will accept a write.
        """
        return self.type in INLINE_TYPES and bool((self.config or {}).get("upload"))

    @property
    def path_is_git_managed(self) -> bool:
        """True when git sync rewrites this path, so an upload is temporary."""
        rel = ((self.config or {}).get("path") or "").replace("\\", "/")
        return self.studio_id is not None and rel.startswith(GIT_MANAGED_PREFIX)


def sources_for_studio(studio) -> list["DataSource"]:
    """What a studio's report builds can use: the organization's shared
    sources plus the studio's own — a studio source SHADOWS an org source
    with the same name. Single resolution rule for the materializer, the
    dashboard listing, and assistant."""
    by_name: dict[str, DataSource] = {}
    for ds in DataSource.objects.filter(org=studio.org).order_by("name"):
        by_name[ds.name] = ds
    for ds in DataSource.objects.filter(studio=studio).order_by("name"):
        by_name[ds.name] = ds
    return [by_name[name] for name in sorted(by_name)]


class RepoDataSource(BindingMutationMixin, models.Model):
    objects = BindingQuerySet.as_manager()
    """A data source the studio's repository declares, mirrored from
    ``data-sources/config.yaml`` and from inline ``data_sources`` entries in
    ``report.yaml`` by git sync -- exactly as ``Report`` mirrors ``report.yaml``.
    Credentials never live here: secret keys are stripped before the row is
    written, and connecting stays the job of ``DataSource``.
    """

    studio = models.ForeignKey(
        "studios.Studio", on_delete=models.CASCADE, related_name="repo_sources"
    )
    name = models.CharField(max_length=64, validators=[name_validator])
    #: Free string, not ``DataSource.TYPES``: the framework registers types the
    #: portal has no form for, and the declaration is mirrored as written.
    type = models.CharField(max_length=64)
    config = models.JSONField(default=dict, blank=True, encoder=DjangoJSONEncoder)
    #: Project-relative file the declaration was read from.
    source_file = models.CharField(max_length=300)
    #: Project-relative path git sync last copied out of the repository for
    #: this source (a file/sqlite source whose file is committed). Kept so a
    #: declaration that moves, or disappears, takes its file with it instead
    #: of leaving an orphan in the project dir. Empty when there is nothing to
    #: ship -- including when the portal owns the bytes (an upload).
    shipped_path = models.CharField(max_length=300, blank=True, default="")
    #: Why the declared file did NOT reach the project dir (a path escaping
    #: the project, a file over the instance's size cap). Blocks the build
    #: with that reason (see apps.datasources.status) instead of letting it
    #: fail mid-run on a file nobody delivered.
    file_error = models.CharField(max_length=300, blank=True, default="")
    present = models.BooleanField(default=True)
    first_seen_at = models.DateTimeField(default=timezone.now)
    last_seen_at = models.DateTimeField(default=timezone.now)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["studio", "name"], name="uniq_repo_source_per_studio"),
        ]
        ordering = ["name"]

    def __str__(self) -> str:
        return f"{self.studio}/{self.name} ({self.type}, {self.source_file})"


class UnblockRequest(models.Model):
    """Durable admission of "queue the reports this source just unblocked".

    Written in the same transaction as the successful check evidence it
    follows, so it survives a crash between check and walk. One row per
    binding: a newer admission resets the row, which turns any worker still
    holding an older revision into a no-op. The worker (apps/datasources/
    unblock.py) examines at most 25 reports per step and records the cursor. It holds no
    credentials and no source configuration.
    """

    PENDING = "pending"
    RUNNING = "running"
    DONE = "done"
    STATUSES = [(PENDING, "Pending"), (RUNNING, "Running"), (DONE, "Done")]

    binding = models.OneToOneField(DataSource, on_delete=models.CASCADE, related_name="unblock_request")
    #: Studio the check was made for (selects the declaration); null = none given.
    check_studio_id = models.BigIntegerField(null=True, blank=True)
    #: Revision the admitting check was stored against.
    binding_updated_at = models.DateTimeField()
    declaration_digest = models.CharField(max_length=64, blank=True, default="")
    status = models.CharField(max_length=10, choices=STATUSES, default=PENDING)
    #: Last fully processed studio id (keyset cursor).
    cursor_studio_id = models.BigIntegerField(default=0)
    #: Last report id handled in the studio after ``cursor_studio_id`` (0 = none yet).
    cursor_report_id = models.BigIntegerField(default=0)
    queued = models.PositiveIntegerField(default=0)
    #: Claims since the last progress; a request that keeps failing is abandoned.
    attempts = models.PositiveSmallIntegerField(default=0)
    lease_until = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(default=timezone.now)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        indexes = [models.Index(fields=["status", "lease_until"], name="unblock_status_lease_idx")]
