"""Explicit studio and organization source policy editors; credentials remain on the source."""
from django import forms
from django.contrib.auth import get_user_model
from django.db.models import Q

from apps.assistant.models import OrgSourcePolicy
from apps.datasources.catalog import effective_bindings
from apps.assistant.source_models import (
    MAX_PRINCIPALS,
    validate_source_eligible,
)
from apps.core.choice_requests import choice_id
from apps.datasources.models import DataSource
from apps.orgs.models import PermissionGroup, PermissionGroupMembership
from apps.reports.recipient_choices import cap_model_choices


def source_choices(studio):
    return effective_bindings(studio).order_by("name", "pk")


class SourceSelectionForm(forms.Form):
    datasource = forms.ModelChoiceField(queryset=DataSource.objects.none(), label="Source connection")

    def __init__(self, *, sources, selected, choice_url):
        super().__init__(initial={"datasource": selected.pk if selected else None})
        field = self.fields["datasource"]
        field.queryset = sources
        field.label_from_instance = lambda ds: f"{ds.name} · {ds.get_type_display()}"
        if cap_model_choices(field, [selected.pk] if selected else []):
            field.widget.attrs["data-choice-source"] = choice_url


def org_principal_choices(org):
    return (
        get_user_model().objects.filter(org_memberships__org=org, is_active=True).order_by("email", "pk"),
        PermissionGroup.objects.filter(org=org).order_by("name", "pk"),
    )


def principal_choices(studio, *, org_policy=None):
    if org_policy is None or org_policy.all_members:
        return org_principal_choices(studio.org)
    return (
        get_user_model()
        .objects.filter(org_memberships__org=studio.org, is_active=True)
        .filter(Q(org_source_policies=org_policy) | Q(permission_group_memberships__group__org_source_policies=org_policy))
        .distinct()
        .order_by("email", "pk"),
        PermissionGroup.objects.filter(org=studio.org, org_source_policies=org_policy).order_by("name", "pk"),
    )


def _validate_source_eligibility(source, *, studio=None):
    try:
        validate_source_eligible(source, studio=studio)
    except Exception as exc:
        raise forms.ValidationError(str(exc)) from None


class BoundedPrincipals(forms.ModelMultipleChoiceField):
    def clean(self, value):
        if value and len(value) > MAX_PRINCIPALS:
            raise forms.ValidationError("Choose at most 500 principals of each kind.")
        return super().clean(value)


class _RecipientCheckboxSelectMultiple(forms.CheckboxSelectMultiple):
    """Add searchable recipient metadata attributes to checkbox options."""

    def create_option(self, name, value, label, selected, index, subindex=None, attrs=None):
        option = super().create_option(name, value, label, selected, index, subindex=subindex, attrs=attrs)
        instance = getattr(value, "instance", None)
        if instance is not None:
            display = getattr(instance, "name", "") or getattr(instance, "email", "") or str(label)
            identity = getattr(instance, "email", "") or ""
            option["attrs"]["data-recipient-name"] = display
            option["attrs"]["data-recipient-identity"] = identity
        return option


def _selected_values(data, is_bound: bool, initial: dict, name: str):
    if not is_bound:
        return initial.get(name, [])
    if hasattr(data, "getlist"):
        return data.getlist(name)[:MAX_PRINCIPALS]
    raw = (data or {}).get(name) or []
    return (list(raw) if isinstance(raw, (list, tuple, set)) else [raw])[:MAX_PRINCIPALS]


def _audience_post(args, kwargs):
    data = args[0] if args else kwargs.get("data")
    if data is None or data.get("audience") != "everyone":
        return args, kwargs
    # Everyone is dynamic; it does not persist an enumerated people/group list.
    data = data.copy()
    for name in ("users", "groups"):
        if hasattr(data, "setlist"):
            data.setlist(name, [])
        else:
            data[name] = []
    return ((data, *args[1:]), kwargs) if args else (args, {**kwargs, "data": data})


def _prefill_approve_request(initial: dict, approve_request, *, org_id: int) -> bool:
    """Include approve_request's requester cleanly; return True if 500-user cap blocks."""
    initial["approve_request"] = str(approve_request.pk)
    initial["enabled"] = True
    existing_users = list(initial.get("users") or [])
    existing_groups = list(initial.get("groups") or [])
    req_uid = approve_request.requester_id
    if req_uid in existing_users:
        return False
    if existing_groups and PermissionGroupMembership.objects.filter(
        user_id=req_uid, group__org_id=org_id, group_id__in=existing_groups
    ).exists():
        return False
    if len(existing_users) >= MAX_PRINCIPALS:
        return True
    existing_users.append(req_uid)
    initial["users"] = existing_users
    return False


class SourceGrantForm(forms.Form):
    datasource = forms.ModelChoiceField(queryset=DataSource.objects.none(), label="Source")
    revision = forms.IntegerField(min_value=0, widget=forms.HiddenInput, initial=0)
    approve_request = forms.UUIDField(required=False, widget=forms.HiddenInput)
    audience = forms.ChoiceField(required=False, label="Who can use this source?", initial="selected",
        choices=[("selected", "Selected people and groups"), ("everyone", "Everyone in this studio")],
        help_text="Everyone includes current and future people with full studio access. Organization approval still applies to shared sources.")
    ai_discoverable = forms.ChoiceField(
        required=False,
        label="AI chat visibility",
        choices=[
            ("true", "Discoverable — unauthorized users can see it exists and request access"),
            ("false", "Hidden — invisible to unauthorized users in AI chat"),
        ],
        initial="true",
    )
    users = BoundedPrincipals(queryset=get_user_model().objects.none(), required=False, widget=_RecipientCheckboxSelectMultiple)
    groups = BoundedPrincipals(queryset=PermissionGroup.objects.none(), required=False, widget=_RecipientCheckboxSelectMultiple)
    enabled = forms.BooleanField(required=False, label="Enable AI read access")

    def __init__(self, *args, studio, grant=None, base_url, approve_request=None, **kwargs):
        args, kwargs = _audience_post(args, kwargs)
        self.studio = studio
        self.approve_request_limit_reached = False
        initial = dict(kwargs.pop("initial", None) or {})
        if grant:
            initial.update(
                datasource=grant.datasource_id,
                revision=grant.revision,
                enabled=grant.enabled,
                audience="everyone" if grant.all_members else "selected",
                users=list(grant.users.values_list("pk", flat=True)[:MAX_PRINCIPALS]),
                groups=list(grant.groups.values_list("pk", flat=True)[:MAX_PRINCIPALS]),
            )
        bound = len(args) > 0 and args[0] is not None or kwargs.get("data") is not None
        data_map = args[0] if (len(args) > 0 and args[0] is not None) else kwargs.get("data")
        if approve_request is not None and not bound and not initial.get("datasource"):
            initial["datasource"] = approve_request.datasource_id
        raw_ds_id = choice_id(data_map.get("datasource")) if bound and data_map is not None else choice_id(initial.get("datasource"))
        sources_qs = source_choices(studio)
        if raw_ds_id:
            self.selected_source = sources_qs.filter(pk=raw_ds_id).first()
        elif not bound:
            self.selected_source = sources_qs.first()
            if self.selected_source is not None and not initial.get("datasource"):
                initial["datasource"] = self.selected_source.pk
        else:
            self.selected_source = None
        self.org_policy = None
        self.org_ceiling_missing = False
        if self.selected_source is not None and self.selected_source.studio_id is None:
            self.org_policy = OrgSourcePolicy.objects.filter(
                datasource=self.selected_source, org=studio.org
            ).first()
            self.org_ceiling_missing = self.org_policy is None or not self.org_policy.enabled
        if (
            approve_request is not None
            and not bound
            and self.selected_source is not None
            and approve_request.datasource_id == self.selected_source.pk
        ):
            self.approve_request_limit_reached = _prefill_approve_request(
                initial, approve_request, org_id=studio.org_id
            )
        if self.selected_source is not None and self.selected_source.studio_id == studio.pk:
            initial.setdefault("ai_discoverable", "false" if self.selected_source.ai_discoverable is False else "true")
        super().__init__(*args, initial=initial, **kwargs)
        self.fields["datasource"].queryset = sources_qs
        self.fields["datasource"].label_from_instance = lambda ds: f"{ds.name} · {ds.get_type_display()}"
        if self.selected_source is None or self.selected_source.studio_id is None:
            self.fields["ai_discoverable"].widget = forms.HiddenInput()
        if self.selected_source is not None and self.selected_source.studio_id is None:
            if self.org_ceiling_missing:
                users, groups = get_user_model().objects.none(), PermissionGroup.objects.none()
            else:
                users, groups = principal_choices(studio, org_policy=self.org_policy)
        else:
            users, groups = principal_choices(studio)
        self.fields["users"].queryset = users
        self.fields["users"].label_from_instance = lambda u: f"{u.name} ({u.email})" if u.name else u.email
        self.fields["groups"].queryset = groups
        self.fields["groups"].label_from_instance = lambda g: g.name

        raw_ds_choice = (self.data.get("datasource") if self.is_bound else initial.get("datasource"))
        if cap_model_choices(self.fields["datasource"], [raw_ds_choice]):
            self.fields["datasource"].widget.attrs["data-choice-source"] = base_url + "/sources"
        self.recipient_source = ""
        large = cap_model_choices(self.fields["users"], lambda: _selected_values(self.data, self.is_bound, initial, "users"))
        large = cap_model_choices(self.fields["groups"], lambda: _selected_values(self.data, self.is_bound, initial, "groups")) or large
        if large:
            suffix = f"?source={self.selected_source.pk}" if self.selected_source is not None else ""
            self.recipient_source = base_url + "/principals" + suffix

    def clean(self):
        data = super().clean()
        source = data.get("datasource")
        if source is not None and data.get("enabled"):
            _validate_source_eligibility(source, studio=self.studio)
        if source is not None and source.studio_id is None:
            org_policy = OrgSourcePolicy.objects.filter(datasource=source, org=self.studio.org).first()
            if org_policy is None or not org_policy.enabled:
                if data.get("enabled"):
                    raise forms.ValidationError(
                        "An organization administrator must approve AI access on the organization data source before enabling it in this studio."
                    )
            else:
                allowed_users, allowed_groups = principal_choices(self.studio, org_policy=org_policy)
                if data.get("users") and allowed_users.filter(pk__in=[u.pk for u in data["users"]]).count() != len(data["users"]):
                    self.add_error("users", "Selected users exceed the organization AI access policy.")
                if data.get("groups") and allowed_groups.filter(pk__in=[g.pk for g in data["groups"]]).count() != len(data["groups"]):
                    self.add_error("groups", "Selected groups exceed the organization AI access policy.")
        if data.get("enabled") and data.get("audience") != "everyone" and not (data.get("users") or data.get("groups")):
            raise forms.ValidationError("Select people or groups before enabling source reads.")
        return data


class OrgSourcePolicyForm(forms.Form):
    revision = forms.IntegerField(min_value=0, widget=forms.HiddenInput, initial=0)
    approve_request = forms.UUIDField(required=False, widget=forms.HiddenInput)
    audience = forms.ChoiceField(required=False, label="Who can use this source?", initial="selected",
        choices=[("selected", "Selected people and groups"), ("everyone", "Everyone in this organization")],
        help_text="Everyone includes current and future organization members. This does not allow anonymous access.")
    ai_discoverable = forms.ChoiceField(
        required=False,
        label="AI chat visibility",
        choices=[
            ("true", "Discoverable — unauthorized users can see it exists and request access"),
            ("false", "Hidden — invisible to unauthorized users in AI chat"),
        ],
        initial="true",
    )
    users = BoundedPrincipals(queryset=get_user_model().objects.none(), required=False, widget=_RecipientCheckboxSelectMultiple)
    groups = BoundedPrincipals(queryset=PermissionGroup.objects.none(), required=False, widget=_RecipientCheckboxSelectMultiple)
    enabled = forms.BooleanField(required=False, label="Enable AI read access")

    def __init__(self, *args, org, datasource, policy=None, base_url, approve_request=None, **kwargs):
        args, kwargs = _audience_post(args, kwargs)
        self.org = org
        self.datasource = datasource
        self.approve_request_limit_reached = False
        initial = dict(kwargs.pop("initial", {}))
        if policy is not None:
            initial.update(
                revision=policy.revision,
                enabled=policy.enabled,
                audience="everyone" if policy.all_members else "selected",
                users=list(policy.users.values_list("pk", flat=True)[:MAX_PRINCIPALS]),
                groups=list(policy.groups.values_list("pk", flat=True)[:MAX_PRINCIPALS]),
            )
        bound = len(args) > 0 and args[0] is not None or kwargs.get("data") is not None
        if approve_request is not None and not bound and approve_request.datasource_id == datasource.pk:
            self.approve_request_limit_reached = _prefill_approve_request(
                initial, approve_request, org_id=org.pk
            )
        initial.setdefault("ai_discoverable", "false" if datasource.ai_discoverable is False else "true")
        super().__init__(*args, initial=initial, **kwargs)
        users, groups = org_principal_choices(org)
        self.fields["users"].queryset = users
        self.fields["users"].label_from_instance = lambda u: f"{u.name} ({u.email})" if u.name else u.email
        self.fields["groups"].queryset = groups
        self.fields["groups"].label_from_instance = lambda g: g.name

        self.recipient_source = ""
        large = cap_model_choices(self.fields["users"], lambda: _selected_values(self.data, self.is_bound, initial, "users"))
        large = cap_model_choices(self.fields["groups"], lambda: _selected_values(self.data, self.is_bound, initial, "groups")) or large
        if large:
            self.recipient_source = base_url

    def clean(self):
        data = super().clean()
        if data.get("enabled"):
            _validate_source_eligibility(self.datasource, studio=None)
        if data.get("enabled") and data.get("audience") != "everyone" and not (data.get("users") or data.get("groups")):
            raise forms.ValidationError("Select people or groups before approving organization AI access.")
        return data
