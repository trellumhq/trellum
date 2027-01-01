import pytest
from django.core.exceptions import ValidationError
from django.forms.models import model_to_dict

from apps.alerts.admin import AlertRuleAdminForm

pytestmark = pytest.mark.django_db


def test_historical_mismatched_rule_stops_before_reading_data(rule, studio2, monkeypatch):
    from apps.alerts import evaluator
    from apps.alerts.models import AlertRule, AlertRun
    from apps.core import storage

    AlertRule.objects.filter(pk=rule.pk).update(studio=studio2)
    rule.refresh_from_db()

    def unexpected_read(*args, **kwargs):
        pytest.fail("An inconsistent rule must not read report storage")

    monkeypatch.setattr(storage, "read_meta", unexpected_read)
    run = evaluator.evaluate(rule)
    assert run.status == AlertRun.STATUS_ERROR
    assert "do not match" in run.error


def test_rule_rejects_a_report_from_another_studio(rule, studio2):
    rule.pk = None
    rule.studio = studio2

    with pytest.raises(ValidationError, match="report must belong"):
        rule.save()


def test_rule_rejects_a_studio_from_another_org(rule, other_org):
    rule.pk = None
    rule.org = other_org

    with pytest.raises(ValidationError, match="studio must belong"):
        rule.save()


def test_admin_rejects_cross_org_recipient_users_and_groups(
    rule, make_user, make_group, other_org
):
    outsider = make_user("outsider@rival.example", org=other_org)
    outsider_group = make_group("Rival", org_=other_org)
    data = model_to_dict(rule)
    data.update(
        org=rule.org_id,
        studio=rule.studio_id,
        report=rule.report_id,
        created_by=rule.created_by_id,
        recipients=[outsider.pk],
        recipient_groups=[outsider_group.pk],
    )

    form = AlertRuleAdminForm(data=data, instance=rule)

    assert not form.is_valid()
    assert "recipients" in form.errors
    assert "recipient_groups" in form.errors


@pytest.mark.parametrize("bounded", [False, True])
def test_alert_editor_preserves_inactive_recipient_selection(
    rule, make_user, grant_studio, other_org, login, monkeypatch, bounded,
):
    from apps.alerts.forms import AlertRuleForm
    from apps.reports.notify import resolve_recipients

    active = make_user("a-active@example.test", org=rule.org)
    inactive = make_user("z-inactive@example.test", org=rule.org)
    foreign = make_user("foreign@example.test", org=other_org)
    for user in (active, inactive):
        grant_studio(user, rule.studio, "viewer")
    inactive.is_active = False
    inactive.save(update_fields=["is_active"])
    rule.recipients.set([inactive, active])
    if bounded:
        monkeypatch.setattr("apps.reports.recipient_choices.CHOICE_LIMIT", 1)

    editor = AlertRuleForm(studio=rule.studio, instance=rule)
    rendered = {str(value) for value, _ in editor.fields["recipients"].widget.choices}
    assert str(inactive.pk) in rendered
    assert bool(editor.recipient_source) == bounded
    assert set(editor.fields["recipients"].queryset.values_list("pk", flat=True)) >= {active.pk, inactive.pk}

    client = login(rule.created_by)
    url = f"/s/{rule.org.slug}/{rule.studio.slug}/alerts/recipient-choices"
    result = client.get(url, {"q": "no search match", "selected_people": f"{inactive.pk},{foreign.pk}"}).json()
    assert [row["id"] for row in result["selected"]["members"]] == [inactive.pk]
    assert result["pagination"]["members"]["audience_total"] == (result["pagination"]["members"]["choice_total"] - 1)

    data = model_to_dict(rule)
    data.update(report=rule.report_id, recipients=[active.pk, inactive.pk], recipient_groups=[])
    form = AlertRuleForm(data, studio=rule.studio, instance=rule)
    assert form.is_valid(), form.errors
    saved = form.save()
    assert set(saved.recipients.all()) == {active, inactive}
    assert inactive not in resolve_recipients(saved)
