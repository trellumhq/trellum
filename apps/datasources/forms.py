"""One form for every source type; the server sorts fields into the
non-secret config JSON vs the encrypted credentials JSON. Secret fields are
write-only: blank on edit = keep the stored value."""
from __future__ import annotations

import json
import math
from copy import copy, deepcopy

from django import forms

from trellum.data.beta_connectors import validate_beta

from apps.datasources.models import (
    BETA_CONFIG_FIELDS,
    BETA_SECRET_FIELDS,
    BETA_TYPES,
    RESTRICTED_CREDENTIAL_TYPES,
    REQUIRED_FIELDS,
    beta_resource,
    SCALAR_TYPES,
    CONFIG_KEYS,
    CREDENTIAL_KEYS,
    FIREBASE_ID_FIELDS,
    INLINE_TYPES,
    ORG_ALLOWED_TYPES,
    TYPE_FIELDS,
    DataSource,
    credential_binding_for,
    has_http_api_credentials,
    name_validator,
    valid_firebase_id,
)

_BETA_CONFIG_LABELS = {
    "bucket": "Bucket",
    "package_name": "Android package name",
    "customer_id": "Google Ads customer ID",
    "login_customer_id": "Manager account customer ID (optional)",
    "app_id": "AppsFlyer app ID",
    "app_token": "Adjust app token",
    "project_id": "Project ID",
    "team_id": "Vercel team ID (optional)",
    "region": "AWS region",
    "object_key": "CSV object key",
}
_BETA_SECRET_LABELS = {
    "aws_access_key_id": "AWS access key ID",
    "aws_secret_access_key": "AWS secret access key",
    "aws_session_token": "AWS session token (optional)",
}

_CONFIG_FIELDS = [
    *((key, forms.CharField(label=label, required=False, max_length=4096, strip=key != "object_key"))
      for key, label in _BETA_CONFIG_LABELS.items()),
    ("secret", forms.BooleanField(required=False, label="Secret value")),
    ("secret_reference", forms.ChoiceField(required=False, label="Organization secret", choices=[("", "Store a value here"), ("assistant_api_key", "Assistant API key")])),
    ("mode", forms.ChoiceField(required=False, choices=[("table", "Table (CSV, Excel, Parquet)"), ("text", "Text (TXT, JSON, YAML)")])),
    ("host", forms.CharField(required=False)),
    ("port", forms.IntegerField(required=False)),
    ("database", forms.CharField(required=False)),
    ("path", forms.CharField(
        required=False,
        help_text="Relative to this studio's project root — NOT to your "
                  "repository root. Git sync copies the report directory out of "
                  "your repo into reports/, so a CSV committed beside the sales "
                  "report is reports/sales/data.csv here. Anywhere else (e.g. "
                  "data-sources/files/budget.csv) is yours and git never touches "
                  "it. Blank = data-sources/files/<name>, set on first upload.",
    )),
    ("upload", forms.BooleanField(
        required=False, initial=True,
        label="Allow replacing this file from the portal",
    )),
    ("project", forms.CharField(required=False, label="Project (BigQuery)")),
    ("property_id", forms.CharField(
        required=False, label="GA4 property ID", widget=forms.TextInput(attrs={"inputmode": "numeric"}),
        help_text="Find the numeric property ID in Google Analytics → Admin → Property details.",
    )),
    ("stream_id", forms.CharField(
        required=False, label="GA4 app stream ID", widget=forms.TextInput(attrs={"inputmode": "numeric"}),
        help_text="Find the numeric stream ID in Google Analytics → Admin → Data streams → your Firebase app.",
    )),
    ("account", forms.CharField(required=False, label="Account (Snowflake)")),
    ("warehouse", forms.CharField(required=False)),
    ("schema", forms.CharField(required=False, label="Schema / dataset")),
    ("catalog", forms.CharField(required=False)),
    ("http_path", forms.CharField(required=False, label="HTTP path (Databricks)")),
    ("secure", forms.BooleanField(required=False, label="Use HTTPS")),
    ("tls_mode", forms.ChoiceField(
        required=False,
        label="TLS / SSL mode",
        choices=[
            ("disable", "Disabled (no TLS)"),
            ("require", "Require TLS (no certificate check)"),
            ("verify-full", "Verify full (TLS + certificate & hostname)"),
        ],
        initial="disable",
        help_text="Applies to both reports and AI chat. Disabled by default.",
    )),
    ("tls_ca_cert", forms.CharField(
        required=False,
        label="TLS CA certificate (PEM)",
        widget=forms.Textarea(attrs={
            "rows": 4,
            "placeholder": "-----BEGIN CERTIFICATE-----\n...\n-----END CERTIFICATE-----",
            "spellcheck": "false",
        }),
        help_text="Optional custom or internal CA certificate for Verify full mode. Leave blank to use the system trust store.",
    )),
    ("new_connection_per_query", forms.BooleanField(
        required=False,
        label="Use a new connection for every query",
        help_text=(
            "Framework query helpers open and close a connection for each query. "
            "This adds connection setup time, and temporary tables, session state "
            "and transactions are not shared across queries."
        ),
    )),
    ("tenant_id", forms.CharField(required=False, label="Tenant ID (Entra)")),
    ("client_id", forms.CharField(required=False)),
    ("site_url", forms.CharField(required=False, label="Site URL (SharePoint)")),
    ("credentials_path", forms.CharField(required=False)),
    ("base_url", forms.CharField(
        required=False, label="Base URL (HTTPS)",
        help_text="HTTPS API root without query string (e.g. https://api.example.com/v1).",
    )),
    ("auth_mode", forms.ChoiceField(
        required=False, label="Authentication mode",
        choices=[
            ("none", "None (public read-only API)"),
            ("bearer", "Bearer token (Authorization: Bearer)"),
            ("header", "Custom header (e.g. X-API-Key)"),
            ("query_param", "Query parameter (e.g. auth_token)"),
            ("basic", "HTTP Basic (username + password)"),
        ],
        initial="bearer",
    )),
    ("auth_param", forms.CharField(
        required=False, label="Header or query parameter name",
        help_text="Required for Custom header (e.g. X-API-Key) or Query parameter (e.g. auth_token).",
    )),
    ("allow_post", forms.BooleanField(
        required=False, label="Allow read-only JSON POST queries",
        help_text="Leave unticked for GET-only APIs. Enable only for query endpoints that take a JSON request body.",
    )),
    ("allowed_post_paths", forms.CharField(
        required=False,
        label="Allowed POST endpoint paths",
        widget=forms.Textarea(attrs={"rows": 2, "placeholder": "/v1/query"}),
        help_text="Required when POST queries are enabled. One path prefix per line (comma or newline separated); '/' is not allowed.",
    )),
    ("ssh_host", forms.CharField(required=False, label="SSH host")),
    ("ssh_port", forms.IntegerField(required=False, label="SSH port")),
    ("ssh_user", forms.CharField(required=False, label="SSH user")),
    ("ssh_host_key", forms.CharField(required=False, label="SSH host key")),
]

class SecretTextarea(forms.Textarea):
    """Accept multiline replacements without rendering submitted/stored secrets."""

    def format_value(self, value):
        return None


def validate_firebase_credentials(value):
    from trellum.data.firebase_analytics import GA4Error, validate_service_account

    try:
        validate_service_account(value)
    except GA4Error as exc:
        raise forms.ValidationError(str(exc)) from None


def beta_credentials(kind, stored, submitted):
    """Build the provider's write-only credential set from this owner's draft."""
    keys = BETA_SECRET_FIELDS[kind]
    values = {key: stored[key] for key in keys if stored.get(key)}
    if kind == "s3" and (submitted.get("aws_access_key_id") or submitted.get("aws_secret_access_key")):
        values.pop("aws_session_token", None)
    values.update({key: submitted[key] for key in keys if submitted.get(key)})
    return values


def confirm_beta_resource(kind, config, stored_config, stored_creds, submitted):
    """Require fresh credential input when approving a different resource."""
    if stored_creds and stored_config.get("credential_binding") != beta_resource(kind, config):
        if any(not submitted.get(key) for key in BETA_SECRET_FIELDS[kind] if key in REQUIRED_FIELDS[kind]):
            raise forms.ValidationError(
                "Provider settings changed. Re-enter credentials to approve this connection."
            )


def validate_beta_credentials(kind, fields):
    try:
        validate_beta(kind, fields)
    except ValueError as exc:
        raise forms.ValidationError(str(exc)) from None


_SECRET_FIELDS = [
    *((key, forms.CharField(label=label, required=False, max_length=8192, widget=forms.PasswordInput()))
      for key, label in _BETA_SECRET_LABELS.items()),
    ("user", forms.CharField(required=False)),
    ("password", forms.CharField(required=False, widget=forms.PasswordInput(render_value=False))),
    ("client_secret", forms.CharField(required=False, widget=forms.PasswordInput(render_value=False))),
    ("access_token", forms.CharField(
        required=False, widget=forms.PasswordInput(render_value=False),
        label="Access token / API key",
    )),
    ("credentials_json", forms.CharField(
        required=False, widget=SecretTextarea(attrs={"rows": 3, "autocomplete": "off", "spellcheck": "false"}),
        label="Service account JSON",
    )),
    ("ssh_private_key", forms.CharField(
        required=False, widget=forms.Textarea(attrs={"rows": 3}),
        label="SSH private key",
    )),
    ("ssh_password", forms.CharField(
        required=False, widget=forms.PasswordInput(render_value=False),
        label="SSH password",
    )),
]



class DataSourceForm(forms.Form):
    beta_types = sorted(BETA_TYPES)
    beta_secret_keys = sorted({key for fields in BETA_SECRET_FIELDS.values() for key in fields})
    ai_visibility_types = ("postgres", "http_api", "file", "google_sheets", "onedrive")

    name = forms.CharField(max_length=64, validators=[name_validator])
    type = forms.ChoiceField(choices=[
        (kind, {"file": "Data file", "json": "JSON"}.get(kind, label))
        for kind, label in DataSource.TYPES
    ])
    description = forms.CharField(max_length=400, required=False)
    value = forms.CharField(required=False, max_length=16384, strip=False)
    clear_value = forms.BooleanField(required=False, label="Clear saved value")
    scope = forms.ChoiceField(
        choices=[("studio", "This studio only"), ("org", "Entire organization")],
        initial="studio", widget=forms.RadioSelect, required=False,
    )
    ai_discoverable = forms.ChoiceField(
        required=False,
        label="AI chat visibility",
        choices=[
            ("true", "Discoverable — unauthorized users can see it exists and request access"),
            ("false", "Hidden — invisible to unauthorized users in AI chat"),
        ],
        initial="true",
        help_text="Controls whether AI chat reveals this source's name and description to users who do not yet have read access.",
    )

    def __init__(
        self, *args, instance: DataSource | None = None, studio=None, org=None,
        allow_secret_reference: bool = False, allow_org_scope: bool = False, fixed_scope: str | None = None,
        declared_type: str | None = None, declared_config: dict | None = None, **kwargs,
    ):
        initial = dict(kwargs.pop("initial", {}) or {})
        if instance is not None:
            cfg_initial = {k: v for k, v in (instance.config or {}).items() if k != "credential_binding" and k not in CREDENTIAL_KEYS}
            if isinstance(cfg_initial.get("allowed_post_paths"), (list, tuple)):
                cfg_initial["allowed_post_paths"] = "\n".join(str(p) for p in cfg_initial["allowed_post_paths"])
            initial.update(
                {
                    "name": instance.name,
                    "type": instance.type,
                    "description": instance.description,
                    "scope": instance.scope,
                    "ai_discoverable": "false" if instance.ai_discoverable is False else "true",
                    **cfg_initial,
                    "user": (instance.credentials or {}).get("user", ""),
                    # password/client_secret/credentials_json stay blank (write-only)
                }
            )
        super().__init__(*args, initial=initial, **kwargs)
        self.allow_secret_reference = allow_secret_reference
        self.instance = instance
        self.studio = studio
        self.org = org or (studio.org if studio else None)
        self.fixed_scope = fixed_scope
        self.allow_org_scope = allow_org_scope or fixed_scope == "org"
        self.declared_type = declared_type
        self.declared_config = dict(declared_config or {})
        if fixed_scope:
            self.fields["scope"].initial = fixed_scope
        if not self.allow_org_scope or fixed_scope:
            # No choice to make: the widget disappears from the page.
            self.fields["scope"].widget = forms.HiddenInput()
        for key, field in _CONFIG_FIELDS + _SECRET_FIELDS:
            self.fields[key] = deepcopy(field)
        if not allow_secret_reference:
            self.fields["secret_reference"].widget = forms.HiddenInput()
        kind = self.data.get("type", initial.get("type")) if self.is_bound else initial.get("type")
        if kind == "bigquery":
            self.fields["schema"].label = "Dataset"
            self.fields["schema"].help_text = "Dataset within the configured BigQuery project. Required for Chat reads."
        hidden_value = kind == "secret" or bool(self.data.get("secret") if self.is_bound else initial.get("secret")) or bool(self.data.get("secret_reference") if self.is_bound else initial.get("secret_reference"))
        if hidden_value:
            self.fields["value"].widget = (
                SecretTextarea(attrs={"rows": 5, "autocomplete": "off", "spellcheck": "false"})
                if kind in {"text", "json"} else forms.PasswordInput(render_value=False)
            )
            self.fields["value"].help_text = "Blank keeps the saved value. Saved secrets are never shown again."
        elif kind in {"text", "json"}:
            self.fields["value"].widget = forms.Textarea(attrs={"rows": 5})
        elif kind == "boolean":
            self.fields["value"].widget = forms.Select(choices=[("", "No value"), ("true", "True"), ("false", "False")])
        elif kind == "number":
            self.fields["value"].widget = forms.NumberInput(attrs={"step": "any"})
        if not instance:
            self.fields["clear_value"].widget = forms.HiddenInput()
        if instance and instance.type in SCALAR_TYPES and not hidden_value:
            self.initial["value"] = (instance.credentials or {}).get("value", "")

    @property
    def beta_config_fields(self):
        return [self[key] for key in _BETA_CONFIG_LABELS if key in self.fields]

    @property
    def beta_secret_fields(self):
        return [self[key] for key in _BETA_SECRET_LABELS if key in self.fields]

    @property
    def initial_type(self):
        field = self["type"]
        return field.value() or field.field.choices[0][0]

    @property
    def initial_visible_fields(self):
        """Show the selected source's fields while the editor script loads."""
        source_type = self.initial_type
        relevant = set(TYPE_FIELDS.get(source_type, ()))
        if source_type in self.ai_visibility_types:
            relevant.add("ai_discoverable")
        if source_type in SCALAR_TYPES and not self["clear_value"].is_hidden:
            relevant.add("clear_value")
        if source_type == "secret":
            relevant.discard("secret")
        if self["secret_reference"].value():
            relevant.discard("value")
        if self["tls_mode"].value() != "verify-full" and not (self["tls_ca_cert"].value() or "").strip():
            relevant.discard("tls_ca_cert")
        return relevant | self.errors.keys()

    def clean(self):
        cleaned = super().clean()
        scope = self.fixed_scope or cleaned.get("scope") or "studio"
        if scope == "org" and not self.allow_org_scope:
            scope = "studio"
        cleaned["scope"] = scope
        ds_type = cleaned.get("type") or self.declared_type or (self.instance.type if self.instance else None)
        if scope == "org" and ds_type and ds_type not in ORG_ALLOWED_TYPES:
            raise forms.ValidationError(
                f"“{ds_type}” sources cannot be shared across an organization."
            )
        value = cleaned.get("value", "")
        if ds_type in {"number", "boolean", "json"} or not value.strip():
            value = value.strip()
            cleaned["value"] = value
        if ds_type in SCALAR_TYPES and len(value.encode("utf-8")) > 16384:
            self.add_error("value", "The value must be at most 16 KiB.")
        if ds_type in SCALAR_TYPES and value and not cleaned.get("clear_value"):
            try:
                if ds_type == "number":
                    number = json.loads(value)
                    if type(number) not in (int, float) or not math.isfinite(number):
                        raise ValueError
                if ds_type == "boolean" and value not in {"true", "false"}:
                    raise ValueError
                if ds_type == "json":
                    def reject_constant(_):
                        raise ValueError
                    if not isinstance(json.loads(value, parse_constant=reject_constant), dict):
                        raise ValueError
            except (ValueError, TypeError, OverflowError, RecursionError):
                self.add_error("value", "Enter a finite number, true/false boolean, or JSON object matching the selected type.")
        stored_reference = (self.instance.config or {}).get("secret_reference", "") if self.instance else ""
        if cleaned.get("secret_reference") and cleaned["secret_reference"] != stored_reference and not self.allow_secret_reference:
            self.add_error("secret_reference", "Only organization admins may use an organization secret.")
        if cleaned.get("secret_reference") and ds_type in SCALAR_TYPES:
            if ds_type != "secret" and not cleaned.get("secret"):
                self.add_error("secret_reference", "Organization secrets require a secret source.")
        # A file source needs SOMEWHERE to read from: either a path that is
        # already populated, or permission for the portal to create one.
        if ds_type in INLINE_TYPES:
            path = (cleaned.get("path") or "").strip()
            if path:
                from types import SimpleNamespace

                from apps.datasources.materialize import resolve_path

                candidate = SimpleNamespace(
                    org_id=self.org.pk if scope == "org" else None,
                    org=self.org,
                    studio=self.studio,
                )
                try:
                    resolve_path(candidate, path)
                except ValueError as exc:
                    self.add_error("path", str(exc))
            if not (cleaned.get("path") or "").strip() and not cleaned.get("upload"):
                self.add_error(
                    "path",
                    "Give the path of the file, or allow replacing it from the "
                    "portal so an upload can create it.",
                )
        if ds_type == "http_api":
            from trellum.data.assistant_http_api import (
                ApiRequestRejected,
                parse_post_paths,
                validate_auth,
                validate_base_url,
                validate_post_paths,
            )
            if "base_url" in self.fields:
                base = (cleaned.get("base_url") or "").strip()
                if base:
                    try:
                        cleaned["base_url"] = validate_base_url(base)
                    except ApiRequestRejected as exc:
                        self.add_error("base_url", str(exc))
            if "auth_mode" in self.fields or "auth_param" in self.fields:
                auth_mode = (cleaned.get("auth_mode") or "none").strip().lower()
                try:
                    validate_auth({"auth_mode": auth_mode, "auth_param": cleaned.get("auth_param") or ""})
                except ApiRequestRejected as exc:
                    self.add_error("auth_param", str(exc))
            else:
                inst_cfg = (self.instance.config or {}) if self.instance else {}
                auth_mode = (
                    str(self.declared_config.get("auth_mode") or inst_cfg.get("auth_mode") or "none")
                    .strip()
                    .lower()
                )
            existing_creds = (self.instance.credentials or {}) if self.instance else {}
            if auth_mode in ("bearer", "header", "query_param") and "access_token" in self.fields:
                has_tok = bool((cleaned.get("access_token") or "").strip() or existing_creds.get("access_token"))
                if not has_tok:
                    self.add_error("access_token", "Enter an access token / API key for this authentication mode.")
            elif auth_mode == "basic" and ("user" in self.fields or "password" in self.fields):
                has_basic = all(bool((cleaned.get(k) or "").strip() or existing_creds.get(k)) for k in ("user", "password"))
                if not has_basic:
                    self.add_error("user", "Enter both username and password for HTTP Basic authentication.")
            if self.instance and "base_url" in self.fields:
                fields = {**cleaned, **existing_creds}
                bound = (self.instance.config or {}).get("credential_binding")
                if bound and bound != credential_binding_for(fields):
                    required = ("access_token",) if auth_mode in {"bearer", "header", "query_param"} else ("user", "password") if auth_mode == "basic" else ()
                    for key in required:
                        if not str(cleaned.get(key) or "").strip():
                            self.add_error(key, "Supply new credentials for the changed endpoint or authentication mode.")
            if "allowed_post_paths" in self.fields:
                raw_paths = cleaned.get("allowed_post_paths")
                if cleaned.get("allow_post"):
                    try:
                        cleaned["allowed_post_paths"] = validate_post_paths(raw_paths or "")
                    except ApiRequestRejected as exc:
                        self.add_error("allowed_post_paths", str(exc))
                else:
                    parsed_paths = parse_post_paths(raw_paths)
                    if parsed_paths:
                        try:
                            cleaned["allowed_post_paths"] = validate_post_paths(parsed_paths)
                        except ApiRequestRejected as exc:
                            self.add_error("allowed_post_paths", str(exc))
                    else:
                        cleaned["allowed_post_paths"] = []
        if ds_type in BETA_TYPES and not self.declared_type:
            stored = (self.instance.credentials or {}) if self.instance and self.instance.type == ds_type else {}
            fields = {key: cleaned[key] for key in BETA_CONFIG_FIELDS[ds_type] if cleaned.get(key)}
            confirm_beta_resource(ds_type, fields, (self.instance.config or {}) if self.instance else {}, stored, cleaned)
            fields.update(beta_credentials(ds_type, stored, cleaned))
            validate_beta_credentials(ds_type, fields)
        if ds_type == "firebase_analytics":
            for key in FIREBASE_ID_FIELDS:
                if key in self.fields and not valid_firebase_id(cleaned.get(key)):
                    self.add_error(key, "Enter the numeric ID shown in Google Analytics.")
            if "credentials_json" not in self.errors:
                credentials = cleaned.get("credentials_json")
                if not credentials and self.instance and self.instance.type == ds_type:
                    credentials = (self.instance.credentials or {}).get("credentials_json")
                if credentials:
                    try:
                        validate_firebase_credentials(credentials)
                    except forms.ValidationError as exc:
                        self.add_error("credentials_json", exc)
                else:
                    self.add_error("credentials_json", "Paste the JSON key for your Google service account.")
        if ds_type == "onedrive":
            site = (cleaned.get("site_url") or "").strip()
            if site:
                from trellum.data.assistant_tabular import TabularRequestRejected, normalize_sharepoint_site_ref
                try:
                    normalize_sharepoint_site_ref(site)
                except TabularRequestRejected as exc:
                    self.add_error("site_url", str(exc))
        if "tls_mode" in TYPE_FIELDS.get(ds_type or "", []):
            from trellum.data._tls import DEFAULT_TLS_MODE, normalize_tls_mode, validate_ca_cert
            if "tls_mode" in self.fields:
                raw_tls = (cleaned.get("tls_mode") or "").strip()
                if raw_tls:
                    try:
                        cleaned["tls_mode"] = normalize_tls_mode(raw_tls)
                    except ValueError as exc:
                        self.add_error("tls_mode", str(exc))
                else:
                    cleaned["tls_mode"] = ""
            if "tls_ca_cert" in self.fields and (cleaned.get("tls_ca_cert") or "").strip():
                try:
                    cleaned["tls_ca_cert"] = validate_ca_cert(cleaned.get("tls_ca_cert"))
                except ValueError as exc:
                    self.add_error("tls_ca_cert", str(exc))
            if cleaned.get("tls_mode") == DEFAULT_TLS_MODE and not self.declared_config.get("tls_mode"):
                cleaned["tls_mode"] = ""
        if scope == "studio" and self.studio is None:
            raise forms.ValidationError("Pick a studio scope from a studio's settings page.")
        # Name unique within the TARGET scope.
        name = cleaned.get("name")
        if name:
            if scope == "org":
                qs = DataSource.objects.filter(org=self.org, name=name)
            else:
                qs = DataSource.objects.filter(studio=self.studio, name=name)
            if self.instance is not None:
                qs = qs.exclude(pk=self.instance.pk)
            if qs.exists():
                self.add_error("name", "A source with this name already exists in that scope.")
        return cleaned

    def candidate(self) -> DataSource:
        """Build the submitted configuration without changing the saved row."""
        data = self.cleaned_data
        ds_type = data.get("type") or self.declared_type or (self.instance.type if self.instance else "")
        # Only the selected type's fields are kept — switching type drops
        # stale values (incl. old credentials) instead of carrying them.
        relevant = set(TYPE_FIELDS.get(ds_type, []))
        config = {
            k: data[k]
            for k, _ in _CONFIG_FIELDS
            if k in CONFIG_KEYS and k in relevant and data.get(k) not in (None, "", False, [])
        }
        # New/default-off forms omit False, while an existing explicit false
        # must keep overriding a repository declaration during an edit.
        for opt in ("new_connection_per_query", "allow_post", "allowed_post_paths"):
            if (
                self.instance is not None
                and opt in relevant
                and (opt in (self.instance.config or {}) or opt in ("allow_post", "allowed_post_paths"))
                and not data.get(opt)
            ):
                config[opt] = [] if opt == "allowed_post_paths" else False
        if data.get("upload") and "upload" in relevant:
            config["upload"] = True

        stored = dict((self.instance.credentials or {}) if self.instance else {})
        if self.instance and self.instance.type != ds_type and RESTRICTED_CREDENTIAL_TYPES.intersection((self.instance.type, ds_type)):
            stored = {}
        if ds_type in BETA_TYPES:
            stored = beta_credentials(ds_type, stored, data)
        else:
            for k, _ in _SECRET_FIELDS:
                if k in CREDENTIAL_KEYS and str(data.get(k) or "").strip():
                    stored[k] = data[k]
        # "user" is stored with secrets so it travels with them.
        if ds_type not in BETA_TYPES and data.get("user"):
            stored["user"] = data["user"]
        stored = {k: v for k, v in stored.items() if k in relevant}
        if ds_type in BETA_TYPES:
            config["credential_binding"] = beta_resource(ds_type, config)
        if ds_type == "http_api":
            if has_http_api_credentials(stored):
                eff_cfg = {
                    **config,
                    **{k: v for k, v in self.declared_config.items() if k in ("base_url", "auth_mode") and v},
                }
                binding_snap = credential_binding_for({**eff_cfg, **stored})
                if binding_snap is not None:
                    config["credential_binding"] = binding_snap
            else:
                config.pop("credential_binding", None)
        if ds_type in SCALAR_TYPES:
            is_secret = ds_type == "secret" or data.get("secret", False)
            if is_secret:
                config["secret"] = True
            reference = data.get("secret_reference", "")
            if data.get("clear_value"):
                config.pop("secret_reference", None)
                stored["value"] = ""
            elif reference:
                config["secret_reference"] = reference
                stored = {}
            elif data.get("value") or not is_secret:
                stored["value"] = data.get("value", "")

        ds = copy(self.instance) if self.instance is not None else DataSource()
        # Scope is switchable on edit: moving studio->org shares it with
        # every studio; org->studio pins it to this studio.
        if data["scope"] == "org":
            ds.org = self.org
            ds.studio = None
        else:
            ds.studio = self.studio
            ds.org = None
        ds.name = data.get("name") or (self.instance.name if self.instance else "")
        ds.type = ds_type
        ds.description = data.get("description", "")
        if self.is_bound and self.data.get("ai_discoverable") in ("true", "false"):
            ds.ai_discoverable = self.data["ai_discoverable"] == "true"
        ds.config = config
        ds.credentials = stored or None
        return ds

    def save(self, user=None) -> DataSource:
        ds = self.candidate()
        ds.updated_by = user
        ds.last_check_at = None
        ds.last_check_ok = None
        ds.last_check_error = ""
        ds.save()
        return ds
