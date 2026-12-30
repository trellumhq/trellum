"""Viewer reads and current role checks through the toolbox, HTTP, and durable workers."""
import json

import pytest

from apps.assistant.tests.repository_fixtures import ready_repo
from apps.assistant import authoring_tools, private_preview, source_queries, source_tools
from apps.assistant.models import AgentRun, AssistantSession, PrivateWork, PublicationOperation, SourceQuery, WorkRevision
from apps.assistant.preview_models import PreparedPreview, PreviewPreparation, PreviewReservation
from apps.assistant.system_prompt import build_system_prompt
from apps.assistant.tests.private_preview_fixtures import (  # noqa: F401
    fast_renderer, installed_package, synthetic_candidate, trusted_install,
)
from apps.assistant.tests.test_analysis_controller import backend  # noqa: F401
from apps.assistant.tests.test_private_authoring import FILES, make_box
from apps.assistant.tests.test_private_results_browser import _start
from apps.assistant.tests.test_source_access import source_context  # noqa: F401
from apps.assistant.tests.test_source_queries import executor  # noqa: F401
from apps.assistant.tools import AssistantToolbox
from apps.core import roles
from apps.orgs.models import OrgAssistantConfig
from apps.studios.models import StudioMembership

pytestmark = pytest.mark.django_db(transaction=True)


@pytest.fixture
def author(viewer, studio_tree, assistant_config, settings, monkeypatch):
    ready_repo(studio_tree)
    from apps.assistant import private_runtime
    monkeypatch.setattr(private_runtime, "get_runtime", lambda: object())
    settings.TRELLUM_GROUNDED_CHAT_ORGS = [str(studio_tree.org_id)]
    OrgAssistantConfig.objects.filter(pk=assistant_config.pk).update(actions_enabled=True)
    StudioMembership.objects.filter(user=viewer, studio=studio_tree).update(role=roles.DEVELOPER)
    chat = AssistantSession.objects.create(user=viewer, org=studio_tree.org, studio=studio_tree, purpose="workspace")
    return dict(studio=studio_tree, actor=viewer, session=chat)


def downgrade(context):
    StudioMembership.objects.filter(studio=context["studio"], user=context["actor"]).update(role=roles.VIEWER)


def test_viewer_source_read_requires_explicit_grant(source_context, viewer, studio_tree, executor):
    _, _, _, grant = source_context
    chat = AssistantSession.objects.create(user=viewer, org=studio_tree.org, studio=studio_tree, purpose="workspace")
    box = AssistantToolbox(studio_tree, actor=viewer, session=chat, may_write=True)
    args = {"source_id": grant.pk, "sql": "SELECT count(*) FROM analytics.sales"}
    assert box.execute("query_source", args).startswith("Error:")
    assert not SourceQuery.objects.exists()

    grant.users.add(viewer)
    result = json.loads(box.execute("query_source", args))
    assert source_queries.process_next(worker_id="viewer-report-context-test")
    row = SourceQuery.objects.get(pk=result["id"], session=chat, user=viewer)
    assert row.state == SourceQuery.SUCCEEDED and row.result["rows"] == [[42]]
    assert not PrivateWork.objects.exists()


@pytest.mark.parametrize("role,actions", [(roles.VIEWER, True), (roles.DEVELOPER, False), (roles.DEVELOPER, True)])
def test_saved_report_guidance_and_tool_schemas_follow_current_role(author, role, actions):
    studio, actor, chat = author["studio"], author["actor"], author["session"]
    StudioMembership.objects.filter(user=actor, studio=studio).update(role=role)
    OrgAssistantConfig.objects.filter(org=studio.org).update(actions_enabled=actions)
    box = AssistantToolbox(studio, actor=actor, session=chat, role=role, may_write=actions)
    source_tools.workspace_route(box, "Create a saved report of revenue by region", [])
    offered = {schema["name"] for schema in box.schemas}
    instruction = build_system_prompt(box)[0]["text"]
    if role == roles.VIEWER:
        assert "saved report authoring and publication require developer access" in instruction
        assert "Summarize the result" in instruction and "table or chart when helpful" in instruction
        assert "when the final reply needs the developer-access explanation" in instruction
    else:
        assert "saved report authoring and publication require developer access" not in instruction
    if actions and role == roles.DEVELOPER:
        assert authoring_tools.PRIVATE_WRITES <= offered
    else:
        assert not authoring_tools.PRIVATE_WRITES & offered


@pytest.mark.parametrize("tool", sorted(authoring_tools.PRIVATE_WRITES))
def test_stale_author_toolbox_cannot_dispatch_saved_report_writes(author, tool):
    box = make_box(author["studio"], author["actor"], author["session"])
    original, revision = synthetic_candidate(author)[:2]
    box.role = roles.DEVELOPER
    assert tool in {schema["name"] for schema in box.schemas}
    downgrade(author)
    work_id, rev_id = str(original.pk), str(revision.pk)
    args = {
        "create_private_source": {"files": FILES},
        "append_private_source": {"work_id": work_id, "expected_revision": rev_id, "files": FILES},
        "edit_private_report": {"work_id": work_id, "expected_revision": rev_id, "edits": [
            {"path": "reports/example/report.yaml", "before": "Example", "after": "Should not edit"},
        ]},
        "rename_private_report": {"work_id": work_id, "expected_revision": rev_id, "title": "Should not save"},
        "copy_private_report": {"source_work_id": work_id, "expected_source_revision": rev_id, "title": "Should not copy"},
        "save_private_table_report": {},
        "run_private_source": {"work_id": work_id, "revision_id": rev_id, "kind": "report"},
    }[tool]
    assert "not available" in box.execute(tool, args)
    assert not authoring_tools.PRIVATE_WRITES & {schema["name"] for schema in box.schemas}
    assert list(WorkRevision.objects.values_list("pk", flat=True)) == [revision.pk]
    assert PrivateWork.objects.count() == AgentRun.objects.count() == 1


@pytest.mark.parametrize("endpoint", ["prepare", "keep", "review", "publish", "publish-report", "run"])
def test_downgraded_viewer_cannot_use_retained_authoring_urls(author, endpoint, prefix, login, fast_renderer):
    item, _, candidate = synthetic_candidate(author)
    job = private_preview.admit(candidate.pk, idempotency_key="before-downgrade", **author)
    assert private_preview.run_once()
    prefix += f'/sessions/{author["session"].pk}'
    client = login(author["actor"])
    client.defaults.update(HTTP_ACCEPT="application/json", HTTP_X_TRELLUM_CHAT_PURPOSE="workspace")
    assert client.get(f"{prefix}/previews/{job.pk}/content").status_code == 200
    downgrade(author)
    # Current candidates and previews are insufficient authority after a downgrade.
    routes = {
        "prepare": f"candidates/{candidate.pk}/prepare",
        "keep": f"previews/{job.pk}/keep",
        "review": f"work/{item.pk}/review",
        "publish": f"reviews/{job.pk}/publish",
        "publish-report": f"reviews/{job.pk}/publish-report",
        "run": f"private-runs/{candidate.run_id}",
    }
    result = client.post(f"{prefix}/{routes[endpoint]}", {"idempotency_key": "viewer-attempt"},
                         content_type="application/json", HTTP_X_TRELLUM_CHAT_PURPOSE="workspace")
    assert result.status_code == 403
    if endpoint in {"prepare", "keep"}:
        assert result.json()["code"] == "developer_required"
    else:
        assert result.json()["error"] == "studio developer required"
    assert client.get(f"{prefix}/previews/{job.pk}/content").status_code == 200
    assert client.get(f"{prefix}?purpose=workspace").status_code == 200
    item.refresh_from_db()
    assert item.kept_revision_id is None and item.kept_preview_id is None
    assert not PublicationOperation.objects.exists()
    assert PreviewPreparation.objects.count() == PreparedPreview.objects.count() == AgentRun.objects.count() == 1


@pytest.mark.parametrize("when", ["before-render", "before-commit"])
def test_preview_worker_requires_developer_through_commit(author, fast_renderer, monkeypatch, when):
    item, _, candidate = synthetic_candidate(author)
    job = private_preview.admit(candidate.pk, idempotency_key="queued-as-author", **author)
    render = private_preview.process.render
    rendered = []

    def render_before_commit(*args, **kwargs):
        assert when == "before-commit", "Viewer started a render"
        output = render(*args, **kwargs)
        rendered.append(output)
        downgrade(author)
        return output

    monkeypatch.setattr(private_preview.process, "render", render_before_commit)
    if when == "before-render":
        downgrade(author)
    assert private_preview.run_once()
    assert len(rendered) == (1 if when == "before-commit" else 0)
    job.refresh_from_db()
    assert job.state == "failed"
    assert not PreparedPreview.objects.exists() and not PreviewReservation.objects.exists()
    assert PrivateWork.objects.filter(pk=item.pk).exists()


def test_completed_run_cannot_resume_after_developer_downgrade(author, backend, fast_renderer, prefix, login, monkeypatch):
    box = make_box(author["studio"], author["actor"], author["session"])
    accepted = _start(box, backend, kind="report")
    from apps.assistant import llm
    from apps.assistant.private_run_models import PrivateRunContinuation

    monkeypatch.setattr(llm, "stream_turn", lambda *args, **kwargs: pytest.fail("Revoked continuation reached the model"))
    downgrade(author)
    client = login(author["actor"])
    url = f"{prefix}/sessions/{box.session.pk}/message"
    response = client.post(url, {"resume_private_run": accepted["run_id"]}, content_type="application/json",
                           HTTP_X_TRELLUM_CHAT_PURPOSE="workspace")
    assert response.status_code == 403
    assert not PrivateRunContinuation.objects.get(run_id=accepted["run_id"]).consumed
    assert not PreviewPreparation.objects.exists()
    assert PrivateWork.objects.filter(session=box.session).count() == 1
