"""Private source storage, current authority, lineage and deletion boundaries."""
from datetime import timedelta
from decimal import Decimal

import pytest
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import connection, transaction
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from apps.assistant import work
from apps.assistant.models import AssistantSession, LlmUsage, PrivateWork, WorkRevision, SourceQuery
from apps.assistant.source_access import policy_fingerprint
from apps.assistant.tests.test_source_access import source_context  # noqa: F401
from apps.core.retention import purge_assistant_sessions
from apps.orgs import personal_data
from apps.orgs.models import OrgMembership
from apps.studios.models import StudioRepo

pytestmark = pytest.mark.django_db
FILES = [{"path": "reports/example/report.py", "content": "print('synthetic')\n"}]


@pytest.fixture
def ctx(studio, org_admin, client):
    client.defaults['HTTP_X_TRELLUM_CHAT_PURPOSE'] = 'workspace'
    session = AssistantSession.objects.create(studio=studio, org=studio.org, user=org_admin, purpose='workspace')
    return {"studio": studio, "actor": org_admin, "session": session}


def connect_repository(studio):
    StudioRepo.objects.get_or_create(studio=studio, defaults={
        "repo_url": "https://example.invalid/reports.git",
        "last_synced_sha": "a" * 40,
    })


def create(ctx, **kwargs):
    connect_repository(ctx["studio"])
    return work.create_work(**ctx, files=kwargs.pop("files", FILES), **kwargs)


def test_disconnected_repository_blocks_mutations_but_preserves_work(ctx):
    with pytest.raises(work.WorkError, match="Connect and initialize"):
        work.create_work(**ctx, files=FILES)
    source, revision = create(ctx)
    repo = StudioRepo.objects.get(studio=ctx["studio"])
    repo.last_synced_sha = ""
    repo.save(update_fields=["last_synced_sha"])

    assert work.read_revision(source, revision, **ctx)["files"] == FILES
    with pytest.raises(work.WorkError, match="Connect and initialize"):
        work.append_revision(source, parent_revision=revision, files=FILES, **ctx)
    with pytest.raises(work.WorkError, match="Connect and initialize"):
        work.keep_revision(source, revision, **ctx)
    assert WorkRevision.objects.filter(work=source).count() == 1
    work.discard_work(source, **ctx)
    assert not PrivateWork.objects.filter(pk=source.pk).exists()


def test_plain_source_survives_provider_unavailability(ctx, assistant_config):
    w, r = create(ctx)
    type(assistant_config).objects.filter(pk=assistant_config.pk).update(enabled=False)
    assert work.read_revision(w, r, **ctx)["files"] == FILES
    with connection.cursor() as cursor:
        cursor.execute("SELECT content FROM assistant_workrevision WHERE id = %s", [r.pk])
        raw = cursor.fetchone()[0]
    assert raw.startswith("enc$1$") and "synthetic" not in raw
    from apps.core.crypto import encrypted_field_targets
    assert (WorkRevision, ["content"]) in list(encrypted_field_targets())
    r.save(update_fields=["content"])  # encryption rotation of identical plaintext


@pytest.mark.parametrize("change", ["user", "org", "membership", "scope", "report"])
def test_fresh_authority_every_service(ctx, change, report_row):
    w, r = create(ctx)
    if change == "user":
        type(ctx["actor"]).objects.filter(pk=ctx["actor"].pk).update(is_active=False)
    elif change == "org":
        type(ctx["studio"].org).objects.filter(pk=ctx["studio"].org_id).update(is_active=False)
    elif change == "membership":
        OrgMembership.objects.filter(user=ctx["actor"]).delete()
    else:
        AssistantSession.objects.filter(pk=ctx["session"].pk).update(**({"scope": "report"} if change == "scope" else {"report": report_row}))
    calls = [lambda: create(ctx), lambda: work.list_work(**ctx), lambda: work.list_revisions(w, **ctx),
             lambda: work.read_revision(w, r, **ctx), lambda: work.keep_revision(w, r, **ctx),
             lambda: work.discard_work(w, **ctx), lambda: work.append_revision(w, parent_revision=r, files=FILES, **ctx)]
    for call in calls:
        with pytest.raises(PermissionDenied):
            call()


def test_cross_actor_tenant_and_chat_ids(ctx, member, other_studio, superuser):
    w, r = create(ctx)
    for override in ({"actor": member}, {"actor": superuser}, {"studio": other_studio},
                     {"session": AssistantSession.objects.create(user=ctx["actor"], studio=ctx["studio"], org=ctx["studio"].org)}):
        with pytest.raises(PermissionDenied):
            work.read_revision(w, r, **(ctx | override))
    w2, r2 = create(ctx)
    with pytest.raises(PermissionDenied):
        work.read_revision(w, r2, **ctx)
    with pytest.raises(PermissionDenied):
        work.keep_revision(w2, r, **ctx)


@pytest.mark.parametrize("path", ["/absolute", "a/../b", "a/./b", "C:/key", "a\\b", "a//b", "a/", ".git/config", "a/.GIT/x", ".env", "a/.env.local", "id_ed25519", "a/secrets.yaml", "a/key.pem", ".pgpass", "a/.aws/credentials", "a/application_default_credentials.json", "a/\x00x", "a/\nx", "a/ x", "/".join(["a"] * 13), "bad\ud800"])
def test_reject_unsafe_paths(ctx, path):
    with pytest.raises(work.WorkError):
        create(ctx, files=[{"path": path, "content": "x"}])
    assert not PrivateWork.objects.exists()


def test_supported_manifests_and_exact_bounds(ctx):
    files = [{"path": n, "content": "x"} for n in ["pyproject.toml", "requirements.txt", "uv.lock", "package.json", "trellum.yml", ".gitignore"]]
    assert create(ctx, files=files)[1].file_count == 6
    files = [{"path": str(i), "content": "é" * (work.MAX_FILE_BYTES // 2)} for i in range(4)]
    assert create(ctx, files=files)[1].byte_count == work.MAX_BYTES
    for invalid in (files + [{"path": "extra", "content": "x"}], [{"path": "x", "content": "é" * (work.MAX_FILE_BYTES // 2) + "x"}],
                    [{"path": str(i), "content": ""} for i in range(129)],
                    [{"path": "é.py", "content": ""}, {"path": "e\u0301.py", "content": ""}],
                    [{"path": "a", "content": ""}, {"path": "a/b", "content": ""}],
                    [{"path": "x", "content": "a\x00"}], [{"path": "x", "content": "\ud800"}]):
        with pytest.raises(work.WorkError):
            create(ctx, files=invalid)


def test_transactional_quotas_and_immutable_parent(ctx, settings):
    settings.TRELLUM_WORK_CHAT_BYTES = 3
    w, first = create(ctx, files=[{"path": "x", "content": "é"}])
    with pytest.raises(work.WorkLimitReached):
        work.append_revision(w, parent_revision=first, files=[{"path": "x", "content": "é"}], **ctx)
    settings.TRELLUM_WORK_CHAT_BYTES = 100
    second = work.append_revision(w, parent_revision=first, files=FILES, **ctx)
    assert second.parent_id == first.pk
    with pytest.raises(work.WorkError, match="latest"):
        work.append_revision(w, parent_revision=first, files=FILES, **ctx)
    first.content = []
    with pytest.raises(ValidationError):
        first.save()
    with pytest.raises(ValidationError):
        WorkRevision.objects.filter(pk=second.pk).update(source_hash="x")
    with pytest.raises(ValidationError):
        second.delete()
    with pytest.raises(ValidationError):
        WorkRevision.objects.filter(pk=first.pk).delete()
    work.keep_revision(w, first, **ctx)
    w.refresh_from_db()
    assert w.kept_revision_id == first.pk
    settings.TRELLUM_WORK_ORG_BYTES = 1
    with pytest.raises(work.WorkLimitReached):
        create(ctx)


def test_zero_byte_revisions_have_finite_metadata_budget(ctx, settings):
    settings.TRELLUM_WORK_CHAT_REVISIONS = 1
    create(ctx, files=[{"path": "empty.py", "content": ""}])
    with pytest.raises(work.WorkLimitReached):
        create(ctx, files=[{"path": "empty.py", "content": ""}])


def test_metadata_lists_do_not_select_blobs_or_query_per_row(ctx):
    for _ in range(26):
        w, r = create(ctx)
    with CaptureQueriesContext(connection) as queries:
        page = work.list_work(**ctx)
        rows = list(page.object_list)
    assert len(rows) == 25 and page.has_next()
    assert len(queries) <= 10
    for query in queries:
        sql = query["sql"].lower()
        assert '"state"' not in sql and '"content"' not in sql
    with CaptureQueriesContext(connection) as queries:
        rows = list(work.list_revisions(w, **ctx).object_list)
    assert rows[0]["source_hash"] == r.source_hash
    assert all('"content"' not in q["sql"].lower() and '"state"' not in q["sql"].lower() for q in queries)


def succeeded_query(ctx, grant, *, rows=None):
    return SourceQuery.objects.create(org=ctx["studio"].org, studio=ctx["studio"], user=ctx["actor"], session=ctx["session"],
                                      grant=grant, kind="query", sql="SELECT 1 FROM analytics.sales", state="succeeded", finished_at=timezone.now(), policy_fingerprint=policy_fingerprint(grant), result={"columns": ["value"], "rows": rows or [], "truncated": False, "elapsed_ms": 1, "query": "SELECT 1", "executed_at": timezone.now().isoformat()})


@transaction.atomic
def expire_query_result(query, *, clear_sql=True):
    """Synthetic acknowledged result expiry through the narrow accounted seam."""
    from apps.assistant.generated_data_retention import result_size
    work.lock_scope()
    if clear_sql:
        query.sql = ''
        query.save(update_fields=['sql'])
    assert query.finished_at is not None
    SourceQuery.objects.all()._erase_generated_result(identity=query.pk, expired_at=timezone.now(),
        digest=query.result_digest or work.digest(query.result),
        byte_count=query.result_byte_count or result_size(query.result))
    query.refresh_from_db()


def test_provenance_union_and_revalidation(source_context):
    studio, actor, session, grant = source_context
    ctx = {"studio": studio, "actor": actor, "session": session}
    q1, q2 = succeeded_query(ctx, grant), succeeded_query(ctx, grant)
    w, r = create(ctx, source_query_ids=[q1.pk])
    r2 = work.append_revision(w, parent_revision=r, files=FILES, source_query_ids=[q2.pk], **ctx)
    assert {p["id"] for p in r2.provenance} == {str(q1.pk), str(q2.pk)}
    assert work.read_revision(w, r2, **ctx)["files"] == FILES
    grant.users.clear()
    for call in (lambda: work.read_revision(w, r2, **ctx), lambda: work.keep_revision(w, r2, **ctx),
                 lambda: work.append_revision(w, parent_revision=r2, files=FILES, **ctx)):
        with pytest.raises(PermissionDenied):
            call()
    work.discard_work(w, **ctx)  # erasure never needs revoked disclosure authority


@pytest.mark.parametrize("change", ["deleted", "failed", "foreign_chat", "pin"])
def test_missing_or_wrong_source_evidence_denies(source_context, change):
    studio, actor, session, grant = source_context
    ctx = {"studio": studio, "actor": actor, "session": session}
    query = succeeded_query(ctx, grant)
    w, r = create(ctx, source_query_ids=[query.pk])
    if change == "deleted":
        query.delete()
    elif change == "foreign_chat":
        other = AssistantSession.objects.create(studio=studio, user=actor, org=studio.org)
        with pytest.raises(ValidationError, match="Durable receipt scope cannot be changed"):
            SourceQuery.objects.filter(pk=query.pk).update(session=other)
        # Simulate a corrupted historical row below the immutable ORM guard;
        # revision reads must still revalidate its chat identity.
        with connection.cursor() as cursor:
            cursor.execute("UPDATE assistant_sourcequery SET session_id = %s WHERE id = %s", [other.pk, query.pk])
    elif change == "pin":
        SourceQuery.objects.filter(pk=query.pk).update(policy_fingerprint="a" * 64)
    else:
        SourceQuery.objects.filter(pk=query.pk).update(state="failed")
    with pytest.raises(PermissionDenied):
        work.read_revision(w, r, **ctx)


def test_keep_retention_and_explicit_erasure(ctx, settings, rf):
    w, first = create(ctx)
    second = work.append_revision(w, parent_revision=first, files=FILES, **ctx)
    work.keep_revision(w, first, **ctx)
    AssistantSession.objects.filter(pk=ctx["session"].pk).update(state={"transcript": [{"text": "expires"}]}, updated_at=timezone.now() - timedelta(days=40))
    settings.RETENTION = dict(settings.RETENTION, assistant_session_days=30)
    assert purge_assistant_sessions() == ("assistant sessions", 1)
    ctx["session"].refresh_from_db()
    assert ctx["session"].transcript == []
    assert work.read_revision(w, first, **ctx)["files"] == FILES
    assert WorkRevision.objects.filter(pk=second.pk).exists()
    with transaction.atomic(), pytest.raises(work.KeptWorkError):
        ctx["session"].delete()
    LlmUsage.add_cost(ctx["studio"].org, ctx["actor"], Decimal("1"))
    request = rf.post("/")
    request.user = ctx["actor"]
    personal_data.erase(request, ctx["actor"], ctx["studio"].org)
    assert not WorkRevision.objects.exists() and not PrivateWork.objects.exists()
    assert LlmUsage.objects.get().cost_usd == Decimal("1")


def test_discard_then_delete_and_normal_expiration(ctx, settings):
    w, r = create(ctx)
    work.keep_revision(w, r, **ctx)
    work.discard_work(w, **ctx)
    ctx["session"].delete()
    assert not WorkRevision.objects.exists()
    ctx["session"] = AssistantSession.objects.create(studio=ctx["studio"], user=ctx["actor"], org=ctx["studio"].org, purpose="workspace")
    create(ctx)
    AssistantSession.objects.filter(pk=ctx["session"].pk).update(updated_at=timezone.now() - timedelta(days=40))
    settings.RETENTION = dict(settings.RETENTION, assistant_session_days=30)
    purge_assistant_sessions()
    assert not AssistantSession.objects.exists() and not WorkRevision.objects.exists()


def test_keep_defers_active_temporary_work_then_removes_confirmed_stopped_work(ctx, settings):
    from apps.assistant import agent_runs
    from apps.assistant.models import AgentExecutionReservation
    kept, revision = create(ctx)
    work.keep_revision(kept, revision, **ctx)
    temporary, input_revision = create(ctx)
    run, _ = agent_runs.admit_run(temporary, input_revision, kind="analysis", idempotency_key="temporary", **ctx)
    agent_runs.claim_run(run, **ctx)
    AssistantSession.objects.filter(pk=ctx["session"].pk).update(updated_at=timezone.now() - timedelta(days=40))
    settings.RETENTION = dict(settings.RETENTION, assistant_session_days=30)

    purge_assistant_sessions()
    assert work.read_revision(kept, revision, **ctx)["files"] == FILES
    assert PrivateWork.objects.filter(pk=temporary.pk).exists()
    assert WorkRevision.objects.filter(pk=input_revision.pk).exists()
    assert not AgentExecutionReservation.objects.get(pk=run.pk).stop_requested
    # Synthetic factual-stop receipt: age cleanup must not supply this itself.
    type(run).objects.filter(pk=run.pk).update(state='succeeded')
    AgentExecutionReservation.objects.filter(pk=run.pk).delete()
    purge_assistant_sessions()
    assert not PrivateWork.objects.filter(pk=temporary.pk).exists()
    assert not WorkRevision.objects.filter(pk=input_revision.pk).exists()


@pytest.mark.parametrize("operation", ["create", "append", "keep"])
def test_private_work_activity_refreshes_conversation_retention(ctx, settings, operation):
    w, r = create(ctx)
    AssistantSession.objects.filter(pk=ctx["session"].pk).update(updated_at=timezone.now() - timedelta(days=40))
    if operation == "create":
        create(ctx)
    elif operation == "append":
        work.append_revision(w, parent_revision=r, files=FILES, **ctx)
    else:
        work.keep_revision(w, r, **ctx)
    settings.RETENTION = dict(settings.RETENTION, assistant_session_days=30)

    assert purge_assistant_sessions() == ("assistant sessions", 0)
    assert work.read_revision(w, r, **ctx)["files"] == FILES


def test_session_delete_api_guard_is_actionable_and_private(ctx, login, member):
    from apps.core.models import AuditLog
    w, r = create(ctx)
    work.keep_revision(w, r, **ctx)
    studio, session = ctx["studio"], ctx["session"]
    url = f"/s/{studio.org.slug}/{studio.slug}/api/assistant/sessions/{session.pk}"
    response = login(ctx["actor"]).delete(url)
    assert response.status_code == 409 and response.json()["code"] == "kept_work"
    assert "Discard" in response.json()["error"]
    assert AssistantSession.objects.filter(pk=session.pk).exists()
    assert not AuditLog.objects.filter(action="assistant.session.delete").exists()
    assert login(member).delete(url).status_code in (403, 404)


def test_session_deletion_rolls_back_when_audit_is_unavailable(ctx, login, monkeypatch):
    from apps.core import audit
    w, r = create(ctx)
    studio, session = ctx["studio"], ctx["session"]
    url = f"/s/{studio.org.slug}/{studio.slug}/api/assistant/sessions/{session.pk}"
    monkeypatch.setattr(audit, "audit", lambda *args, **kwargs: None)

    response = login(ctx["actor"]).delete(url)
    assert response.status_code == 503
    assert AssistantSession.objects.filter(pk=session.pk).exists()
    assert work.read_revision(w, r, **ctx)["files"] == FILES


def test_retained_provenance_works_after_transcript_result_expiry(source_context, settings):
    studio, actor, session, grant = source_context
    scope = {"studio": studio, "actor": actor, "session": session}
    query = succeeded_query(scope, grant)
    SourceQuery.objects.filter(pk=query.pk).update(sql="SELECT synthetic", accepted_at=timezone.now() - timedelta(days=40), finished_at=timezone.now() - timedelta(days=40))
    w, r = create(scope, source_query_ids=[query.pk])
    work.keep_revision(w, r, **scope)
    AssistantSession.objects.filter(pk=session.pk).update(updated_at=timezone.now() - timedelta(days=40))
    settings.RETENTION = dict(settings.RETENTION, assistant_session_days=30)
    purge_assistant_sessions()
    query.refresh_from_db()
    assert query.sql == "" and query.result == {}
    assert work.read_revision(w, r, **scope)["files"] == FILES


def test_erasure_preview_counts_private_lineage(ctx, rf):
    from apps.assistant.agent_runs import admit_run
    w, r = create(ctx)
    work.append_revision(w, parent_revision=r, files=FILES, **ctx)
    work.keep_revision(w, r, **ctx)
    admit_run(w, r, kind="analysis", idempotency_key="one", **ctx)
    preview = personal_data.preview(ctx["actor"], ctx["studio"].org)
    promised = sum(row["count"] for row in preview["deleted"])
    request = rf.post("/")
    request.user = ctx["actor"]
    erased = personal_data.erase(request, ctx["actor"], ctx["studio"].org)
    assert sum(erased["removed"].values()) == promised


def test_session_delete_retains_csrf_and_api_key_boundaries(ctx):
    from django.test import Client
    from apps.accounts.models import ApiKey
    w, r = create(ctx)
    work.keep_revision(w, r, **ctx)
    studio, session = ctx["studio"], ctx["session"]
    url = f"/s/{studio.org.slug}/{studio.slug}/api/assistant/sessions/{session.pk}"
    client = Client(enforce_csrf_checks=True)
    client.force_login(ctx["actor"])
    assert client.delete(url).status_code == 403
    client.logout()
    _, secret = ApiKey.mint(user=ctx["actor"], org=studio.org, name="synthetic-work-boundary", scopes=ApiKey.READ_WRITE)
    response = client.delete(url, HTTP_AUTHORIZATION=f"Bearer {secret}")
    assert response.status_code == 403
    assert AssistantSession.objects.filter(pk=session.pk).exists()


def test_erasure_does_not_decrypt_source_blobs(ctx, monkeypatch):
    from apps.core.crypto import EncryptedJSONField
    w, r = create(ctx)
    work.keep_revision(w, r, **ctx)
    def unexpected_decrypt(*args, **kwargs):
        raise AssertionError("Erasure must not load encrypted source contents.")
    monkeypatch.setattr(EncryptedJSONField, "from_db_value", unexpected_decrypt)
    work.discard_work(w, **ctx)
    assert not WorkRevision.objects.exists()
