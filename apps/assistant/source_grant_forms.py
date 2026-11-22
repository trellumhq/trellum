"""Explicit studio source policy editor; credentials remain on the source."""
from django import forms
from django.contrib.auth import get_user_model
from django.db.models import Q

from apps.assistant.source_models import (
    MAX_PRINCIPALS,
    SUPPORTED_ASSISTANT_TYPES,
    TABULAR_TYPES,
    validate_api_paths,
    validate_relations,
    validate_sheet_targets,
)
from apps.datasources.models import DataSource, SSH_FIELDS
from apps.orgs.models import PermissionGroup
from apps.reports.recipient_choices import cap_model_choices


def source_choices(studio):
    scope = Q(studio=studio) | Q(studio__isnull=True, org=studio.org)
    pg = Q(type="postgres")
    for field in SSH_FIELDS:
        if field not in {"ssh_password", "ssh_private_key"}:
            pg &= Q(**{f"config__{field}__isnull": True}) | Q(**{f"config__{field}": ""})
    return DataSource.objects.filter(scope).filter(
        pg | Q(type__in=("http_api", *TABULAR_TYPES))
    ).order_by("name", "pk")


def principal_choices(studio):
    return (
        get_user_model().objects.filter(org_memberships__org=studio.org, is_active=True).order_by("email", "pk"),
        PermissionGroup.objects.filter(org=studio.org).order_by("name", "pk"),
    )


class BoundedPrincipals(forms.ModelMultipleChoiceField):
    def clean(self, value):
        if value and len(value) > MAX_PRINCIPALS:
            raise forms.ValidationError("Choose at most 500 principals of each kind.")
        return super().clean(value)


class SourceGrantForm(forms.Form):
    datasource = forms.ModelChoiceField(queryset=DataSource.objects.none(), label="Source")
    revision = forms.IntegerField(min_value=0, widget=forms.HiddenInput, initial=0)
    relations = forms.CharField(widget=forms.Textarea(attrs={"rows": 5}), max_length=13000,
                               label="Allowed tables, API paths, or sheets",
                               help_text="PostgreSQL: one schema.table per line. HTTP API: one path prefix per line (e.g. /v1/ or /). Files / Google Sheets / OneDrive: sheet names (one per line) or * for all sheets / single-file CSV & Parquet.")
    users = BoundedPrincipals(queryset=get_user_model().objects.none(), required=False, widget=forms.CheckboxSelectMultiple)
    groups = BoundedPrincipals(queryset=PermissionGroup.objects.none(), required=False, widget=forms.CheckboxSelectMultiple)
    enabled = forms.BooleanField(required=False, label="Enable source reads for the selected people and groups")

    def __init__(self, *args, studio, grant=None, base_url, **kwargs):
        self.studio = studio
        initial = dict(kwargs.pop("initial", {}))
        if grant:
            initial.update(datasource=grant.datasource_id, revision=grant.revision, relations="\n".join(grant.relations),
                           enabled=grant.enabled, users=list(grant.users.values_list("pk", flat=True)[:MAX_PRINCIPALS]),
                           groups=list(grant.groups.values_list("pk", flat=True)[:MAX_PRINCIPALS]))
        super().__init__(*args, initial=initial, **kwargs)
        self.fields["datasource"].queryset = source_choices(studio)
        self.fields["datasource"].label_from_instance = lambda ds: ds.name
        users, groups = principal_choices(studio)
        self.fields["users"].queryset = users
        self.fields["users"].label_from_instance = lambda u: f"{u.name} ({u.email})" if u.name else u.email
        self.fields["groups"].queryset = groups
        self.fields["groups"].label_from_instance = lambda g: g.name
        def selected(name):
            return self.data.getlist(name)[:MAX_PRINCIPALS] if self.is_bound else initial.get(name, [])
        if cap_model_choices(self.fields["datasource"], [self.data.get("datasource")] if self.is_bound else [initial.get("datasource")]):
            self.fields["datasource"].widget.attrs["data-choice-source"] = base_url + "/sources"
        self.recipient_source = ""
        large = cap_model_choices(self.fields["users"], lambda: selected("users"))
        large = cap_model_choices(self.fields["groups"], lambda: selected("groups")) or large
        if large:
            self.recipient_source = base_url + "/principals"

    def clean_datasource(self):
        source = self.cleaned_data["datasource"]
        from apps.assistant.source_access import resolved_fields
        fields = resolved_fields(source, self.studio)
        if source.type == "postgres" and any(v for k, v in fields.items() if k.startswith("ssh_")):
            raise forms.ValidationError("Only direct PostgreSQL sources without SSH support assistant reads.")
        if source.type not in SUPPORTED_ASSISTANT_TYPES:
            raise forms.ValidationError("Only direct PostgreSQL, HTTP API, file, Google Sheets, and OneDrive sources support assistant reads.")
        if source.type == "http_api":
            from trellum.data.assistant_http_api import ApiRequestRejected, validate_base_url
            try:
                validate_base_url(str(fields.get("base_url") or ""))
            except ApiRequestRejected as exc:
                raise forms.ValidationError(str(exc)) from None
        if source.type in TABULAR_TYPES:
            path = str(fields.get("path") or "").strip()
            if not path:
                raise forms.ValidationError("Configure the file path or spreadsheet URL on the data source first.")
            if source.type in ("file", "onedrive"):
                import os
                from trellum.data.assistant_tabular import SUPPORTED_FILE_EXTS
                if os.path.splitext(path)[1].lower() not in SUPPORTED_FILE_EXTS:
                    raise forms.ValidationError("Only .csv, .xlsx, and .parquet files support assistant reads.")
            if source.type == "google_sheets":
                if not str(fields.get("credentials_json") or "").strip():
                    raise forms.ValidationError("Google Sheets assistant reads require inline service-account credentials JSON.")
            if source.type == "onedrive":
                if any(not str(fields.get(k) or "").strip() for k in ("tenant_id", "client_id", "client_secret", "site_url")):
                    raise forms.ValidationError("OneDrive/SharePoint assistant reads require tenant_id, client_id, client_secret, site_url, and file path.")
                from trellum.data.assistant_tabular import TabularRequestRejected, normalize_sharepoint_site_ref
                try:
                    normalize_sharepoint_site_ref(str(fields.get("site_url") or ""))
                except TabularRequestRejected as exc:
                    raise forms.ValidationError(str(exc)) from None
        return source

    def clean_relations(self):
        relations = self.cleaned_data["relations"].splitlines()
        return [line.strip() for line in relations if line.strip()]

    def clean(self):
        data = super().clean()
        source = data.get("datasource")
        relations = data.get("relations")
        if source is not None and relations is not None:
            try:
                if source.type == "http_api":
                    validate_api_paths(relations)
                elif source.type in TABULAR_TYPES:
                    validate_sheet_targets(relations)
                    if source.type in ("file", "onedrive"):
                        import os
                        from apps.assistant.source_access import resolved_fields
                        path = str(resolved_fields(source, self.studio).get("path") or "").strip()
                        ext = os.path.splitext(path)[1].lower()
                        if ext in (".csv", ".parquet") and "*" not in relations:
                            raise forms.ValidationError("CSV and Parquet sources require '*' as the allowed target.")
                else:
                    validate_relations(relations)
            except forms.ValidationError as exc:
                self.add_error("relations", exc)
        if data.get("enabled") and not (data.get("users") or data.get("groups")):
            raise forms.ValidationError("Select people or groups before enabling source reads.")
        return data
