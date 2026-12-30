from django import forms

from apps.reports.models import Report

from .models import Studio, StudioRepo


class DefaultAudiencesForm(forms.ModelForm):
    default_report_audience = forms.ChoiceField(choices=Report.AUDIENCE_CHOICES)
    default_analysis_audience = forms.ChoiceField(choices=Report.AUDIENCE_CHOICES)

    class Meta:
        model = Studio
        fields = ("default_report_audience", "default_analysis_audience")


class StudioRepoForm(forms.ModelForm):
    """Repo config; secrets are write-only (blank submit = keep current)."""

    token = forms.CharField(
        required=False, widget=forms.PasswordInput(render_value=False),
        help_text="Personal access token / deploy token. Leave blank to keep the current one.",
    )
    webhook_secret = forms.CharField(
        required=False, widget=forms.PasswordInput(render_value=False),
        help_text="Shared secret for the push webhook (X-Hub-Signature-256). Leave blank to keep.",
    )

    class Meta:
        model = StudioRepo
        fields = [
            "repo_url", "branch", "path", "auth_method", "token",
            "sync_interval_minutes", "auto_run_changed", "publish_mode", "webhook_secret",
        ]

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        connected = bool(self.instance.repo_url)
        if connected:
            for field in ("repo_url", "branch", "path"):
                self.fields[field].widget.attrs["readonly"] = True
        if not connected or self.instance.auth_method != "hosted":
            self.fields["auth_method"].choices = [
                choice for choice in StudioRepo.AUTH_CHOICES if choice[0] != "hosted"
            ]
        if not connected and self.instance.pk:
            self.initial.update(repo_url="", branch="main", path="reports", publish_mode="manual")
        elif not self.instance.pk:
            self.initial["publish_mode"] = "manual"

    def clean_repo_url(self):
        from .repository_connection import validate_connection_url

        value = self.cleaned_data["repo_url"]
        validate_connection_url(value)
        return value

    def save(self, commit=True):
        obj = super().save(commit=False)
        # Preserve stored secrets when the field came back empty.
        if not self.cleaned_data.get("token") and self.instance.pk:
            obj.token = type(obj).objects.get(pk=obj.pk).token
        if not self.cleaned_data.get("webhook_secret") and self.instance.pk:
            obj.webhook_secret = type(obj).objects.get(pk=obj.pk).webhook_secret
        if commit:
            obj.save()
        return obj
