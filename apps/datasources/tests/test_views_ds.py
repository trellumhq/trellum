"""Data source API + management UI: status shapes, uploads, permissions."""
import pytest

from apps.core import roles
from apps.core.models import AuditLog
from apps.datasources.models import DataSource

pytestmark = pytest.mark.django_db


@pytest.fixture
def developer(make_user, org, studio_tree, grant_studio):
    user = make_user("dev@demo.example", org=org)
    grant_studio(user, studio_tree, roles.DEVELOPER)
    return user


@pytest.fixture
def viewer(make_user, org, studio_tree, grant_studio):
    user = make_user("view@demo.example", org=org)
    grant_studio(user, studio_tree, roles.VIEWER)
    return user


@pytest.fixture
def prefix(org, studio_tree):
    return f"/s/{org.slug}/{studio_tree.slug}"


@pytest.fixture
def file_source(studio_tree):
    return DataSource.objects.create(
        studio=studio_tree, name="budget", type="file",
        config={"path": "data-sources/files/budget.csv", "upload": True},
    )


@pytest.fixture
def pg_source(studio_tree):
    return DataSource.objects.create(
        studio=studio_tree, name="warehouse", type="postgres",
        config={"host": "h"}, credentials={"user": "u", "password": "p"},
    )


@pytest.fixture
def framework_project(studio_tree, monkeypatch):
    """Read materialized sources through the framework's environment contract."""
    from trellum.data.datasource_config import invalidate_datasource_cache

    monkeypatch.setenv("FW_PROJECT_ROOT", str(studio_tree.project_root))
    invalidate_datasource_cache()
    yield
    invalidate_datasource_cache()


class TestListApi:
    def test_status_shapes(self, login, viewer, prefix, file_source, pg_source, studio_tree):
        body = login(viewer).get(f"{prefix}/api/datasources").json()
        by_name = {s["name"]: s for s in body["sources"]}
        assert by_name["warehouse"]["status"] == "configured"
        assert by_name["budget"]["status"] == "missing"  # no file on disk yet
        target = studio_tree.project_root / "data-sources/files/budget.csv"
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("a,b\n1,2\n", encoding="utf-8")
        body = login(viewer).get(f"{prefix}/api/datasources").json()
        entry = {s["name"]: s for s in body["sources"]}["budget"]
        assert entry["status"] == "available"
        assert entry["file_size"] > 0

    def test_not_configured_lists_missing(self, login, viewer, prefix, studio_tree):
        DataSource.objects.create(
            studio=studio_tree, name="half", type="postgres", config={"host": "h"}
        )
        body = login(viewer).get(f"{prefix}/api/datasources").json()
        entry = {s["name"]: s for s in body["sources"]}["half"]
        assert entry["status"] == "not_configured"
        assert "user" in entry["status_detail"]

    def test_no_secrets_in_response(self, login, viewer, prefix, pg_source):
        raw = login(viewer).get(f"{prefix}/api/datasources").content.decode()
        assert "password" not in raw.lower() or '"p"' not in raw

    def test_whole_list_unless_a_page_is_asked_for(self, login, viewer, prefix, studio_tree):
        # API-key scripts written before paging read the whole list.
        DataSource.objects.bulk_create(
            DataSource(studio=studio_tree, name=f"src{i:02d}", type="postgres", config={"host": "h"})
            for i in range(60)
        )
        client = login(viewer)
        body = client.get(f"{prefix}/api/datasources").json()
        assert len(body["sources"]) == body["total"] == 60 and body["page"] == 1 and not body["has_next"]
        assert [s["name"] for s in body["sources"]] == sorted(s["name"] for s in body["sources"])
        body = client.get(f"{prefix}/api/datasources?page=1").json()
        assert len(body["sources"]) == 50 and body["total"] == 60 and body["has_next"]
        body = client.get(f"{prefix}/api/datasources?page=2").json()
        assert len(body["sources"]) == 10 and not body["has_next"]
        body = client.get(f"{prefix}/api/datasources?limit=25").json()
        assert len(body["sources"]) == 25 and body["has_next"]

    def test_a_page_past_the_end_is_empty_not_the_last_page(self, login, viewer, prefix, studio_tree):
        DataSource.objects.bulk_create(
            DataSource(studio=studio_tree, name=f"src{i:02d}", type="postgres", config={"host": "h"})
            for i in range(60)
        )
        client = login(viewer)
        body = client.get(f"{prefix}/api/datasources?page=3").json()
        assert body == {"sources": [], "total": 60, "page": 3, "has_next": False}
        body = client.get(f"{prefix}/api/datasources?page=2&limit=30").json()
        assert len(body["sources"]) == 30 and not body["has_next"]
        assert client.get(f"{prefix}/api/datasources?page=3&limit=30").json()["sources"] == []
        assert client.get(f"{prefix}/api/datasources?page=1000000").json()["sources"] == []

    def test_an_empty_studio_has_an_empty_first_page(self, login, viewer, prefix, studio_tree):
        body = login(viewer).get(f"{prefix}/api/datasources?page=1").json()
        assert body == {"sources": [], "total": 0, "page": 1, "has_next": False}

    @pytest.mark.parametrize("query", [
        "page=0", "page=abc", "page=1000001", "page=99999999999999999999",
        "page=%D9%A1", "limit=0", "limit=abc", "limit=201", "limit=1e2", "limit=1&page=x",
    ])
    def test_invalid_page_or_limit_is_a_400_like_the_registry(self, query, login, viewer, prefix, studio_tree):
        response = login(viewer).get(f"{prefix}/api/datasources?{query}")
        assert response.status_code == 400
        body = response.json()
        assert body["ok"] is False and body["error"].startswith("Invalid ") and "sources" not in body

    def test_blank_values_mean_the_defaults_and_the_edges_are_valid(self, login, viewer, prefix, studio_tree):
        DataSource.objects.bulk_create(
            DataSource(studio=studio_tree, name=f"src{i:02d}", type="postgres", config={"host": "h"})
            for i in range(60)
        )
        client = login(viewer)
        assert len(client.get(f"{prefix}/api/datasources?page=&limit=").json()["sources"]) == 50
        assert len(client.get(f"{prefix}/api/datasources?limit=200").json()["sources"]) == 60
        assert len(client.get(f"{prefix}/api/datasources?limit=1").json()["sources"]) == 1


class TestUpload:
    def test_upload_writes_file(self, login, developer, prefix, file_source, studio_tree):
        from django.core.files.uploadedfile import SimpleUploadedFile

        resp = login(developer).post(
            f"{prefix}/api/datasources/budget/upload",
            {"file": SimpleUploadedFile("budget.csv", b"a,b\n3,4\n")},
        )
        body = resp.json()
        assert body["ok"] is True and body["size"] == 8
        target = studio_tree.project_root / "data-sources/files/budget.csv"
        assert target.read_bytes() == b"a,b\n3,4\n"

    def test_upload_refused_without_flag(self, login, developer, prefix, studio_tree):
        DataSource.objects.create(
            studio=studio_tree, name="fixed", type="file",
            config={"path": "data-sources/files/fixed.csv"},
        )
        resp = login(developer).post(f"{prefix}/api/datasources/fixed/upload", {})
        assert resp.status_code == 403

    def test_traversal_path_rejected(self, login, developer, prefix, studio_tree):
        from django.core.files.uploadedfile import SimpleUploadedFile

        DataSource.objects.create(
            studio=studio_tree, name="evil", type="file",
            config={"path": "../../outside.csv", "upload": True},
        )
        resp = login(developer).post(
            f"{prefix}/api/datasources/evil/upload",
            {"file": SimpleUploadedFile("x.csv", b"x")},
        )
        assert resp.status_code == 400

    @pytest.mark.parametrize("existing", [False, True])
    def test_viewer_cannot_upload(self, login, viewer, prefix, file_source, studio_tree, existing):
        from django.core.files.uploadedfile import SimpleUploadedFile

        target = studio_tree.project_root / file_source.config["path"]
        if existing:
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(b"original")
        resp = login(viewer).post(f"{prefix}/api/datasources/budget/upload", {
            "file": SimpleUploadedFile("budget.csv", b"replacement"),
        })
        assert resp.status_code == 403
        assert target.exists() is existing
        if existing:
            assert target.read_bytes() == b"original"

    def test_download(self, login, developer, prefix, file_source, studio_tree):
        target = studio_tree.project_root / "data-sources/files/budget.csv"
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(b"a,b\n")
        resp = login(developer).get(f"{prefix}/api/datasources/budget/download")
        assert resp.status_code == 200
        assert b"".join(resp.streaming_content) == b"a,b\n"

        row = AuditLog.objects.get(action="datasource.download")
        assert row.actor_id == developer.pk
        assert row.target_id == str(file_source.pk)
        assert row.metadata["name"] == "budget"
        assert row.category == "access"
        assert row.outcome == "success"

    def test_a_404_download_is_not_audited(self, login, developer, prefix, studio_tree):
        """Only bytes actually served count -- a source with no file on disk
        never touched anything worth recording."""
        DataSource.objects.create(
            studio=studio_tree, name="ghost", type="file",
            config={"path": "data-sources/files/ghost.csv", "upload": True},
        )
        resp = login(developer).get(f"{prefix}/api/datasources/ghost/download")
        assert resp.status_code == 404
        assert not AuditLog.objects.filter(action="datasource.download").exists()

    def test_same_extension_upload_preserves_the_configured_path(
        self, login, developer, prefix, file_source, studio_tree
    ):
        """Replacing with the same file type keeps the configured destination."""
        from django.core.files.uploadedfile import SimpleUploadedFile

        login(developer).post(
            f"{prefix}/api/datasources/budget/upload",
            {"file": SimpleUploadedFile("whatever-the-export-called-it.csv", b"a,b\n")},
        )
        file_source.refresh_from_db()
        assert file_source.config["path"] == "data-sources/files/budget.csv"
        target = studio_tree.project_root / "data-sources/files/budget.csv"
        assert target.read_bytes() == b"a,b\n"

    @pytest.mark.parametrize("old_extension,new_extension", [
        (".xlsx", ".csv"), (".csv", ".xlsx"), (".csv", ".csv"),
    ])
    def test_replace_updates_path_and_next_build_reads_new_bytes(
        self, login, developer, prefix, file_source, studio_tree, framework_project,
        old_extension, new_extension,
    ):
        from io import BytesIO

        import pandas as pd
        from django.core.files.uploadedfile import SimpleUploadedFile

        from apps.datasources.materialize import materialize
        from trellum.report import ReportContext

        file_source.config["path"] = f"data-sources/files/litellm_key{old_extension}"
        file_source.save()
        client = login(developer)
        url = f"{prefix}/api/datasources/budget/upload"
        old_bytes = b"value\nold\n"
        assert client.post(url, {
            "file": SimpleUploadedFile(f"litellm_key{old_extension}", old_bytes),
        }).status_code == 200
        old_path = studio_tree.project_root / file_source.config["path"]
        assert old_path.read_bytes() == old_bytes
        if new_extension == ".csv":
            new_bytes = b"value\nreplacement\n"
        else:
            output = BytesIO()
            pd.DataFrame({"value": ["replacement"]}).to_excel(output, index=False)
            new_bytes = output.getvalue()
        response = client.post(url, {
            "file": SimpleUploadedFile(f"replacement{new_extension}", new_bytes),
        })
        assert response.status_code == 200
        file_source.refresh_from_db()
        new_path = studio_tree.project_root / file_source.config["path"]
        assert new_path.suffix == new_extension
        assert new_path.read_bytes() == new_bytes
        if old_extension != new_extension:
            assert not old_path.exists()
        else:
            assert new_path == old_path
        assert not any(path.read_bytes() == old_bytes for path in new_path.parent.iterdir() if path.is_file())

        materialize(studio_tree)
        ctx = ReportContext(config={"data_sources": ["budget"]}, slug="test", output_dir=str(studio_tree.project_root))
        assert ctx.read_source("budget")["value"].tolist() == ["replacement"]
        inline = ReportContext(config={"data_sources": [{"name": "budget", "type": "file",
                               "path": str(old_path), "upload": True}]},
                               slug="inline", output_dir=str(studio_tree.project_root))
        assert inline.read_source("budget")["value"].tolist() == ["replacement"]

    @pytest.mark.parametrize("declared", [False, True])
    def test_remove_keeps_source_empty_and_next_build_cannot_read_old_file(
        self, login, developer, prefix, file_source, studio_tree, framework_project, declared,
    ):
        from django.core.files.uploadedfile import SimpleUploadedFile

        from apps.datasources.materialize import materialize
        from apps.datasources.models import RepoDataSource
        from trellum.report import ReportContext

        if declared:
            RepoDataSource.objects.create(
                studio=studio_tree, name="budget", type="file", config=dict(file_source.config),
                source_file="data-sources/config.yaml",
            )
        client = login(developer)
        url = f"{prefix}/api/datasources/budget/upload"
        assert client.post(url, {"file": SimpleUploadedFile("budget.csv", b"value\nold\n")}).status_code == 200
        old_path = studio_tree.project_root / file_source.config["path"]
        assert old_path.is_file()
        materialize(studio_tree)
        response = client.post(url, {"action": "remove"})
        assert response.status_code == 200
        file_source.refresh_from_db()
        assert file_source.config["path"] == ""
        assert file_source.config["upload"] is True
        assert not old_path.exists()
        assert any(source["name"] == "budget" for source in client.get(f"{prefix}/api/datasources").json()["sources"])
        assert client.get(f"{prefix}/api/datasources/budget/download").status_code == 404

        materialize(studio_tree)
        ctx = ReportContext(config={"data_sources": ["budget"]}, slug="test", output_dir=str(studio_tree.project_root))
        with pytest.raises(ValueError, match="no 'path' configured|not found in report.yaml"):
            ctx.read_source("budget")
        inline = ReportContext(config={"data_sources": [{"name": "budget", "type": "file",
                               "path": str(old_path), "upload": True}]},
                               slug="inline", output_dir=str(studio_tree.project_root))
        with pytest.raises(ValueError, match="no 'path' configured"):
            inline.read_source("budget")
        assert client.post(url, {"action": "remove"}).status_code == 200
        assert client.post(url, {"file": SimpleUploadedFile("new.csv", b"value\nnew\n")}).status_code == 200
        file_source.refresh_from_db()
        assert (studio_tree.project_root / file_source.config["path"]).read_bytes() == b"value\nnew\n"

    @pytest.mark.parametrize("action", ["remove", "replace"])
    def test_delete_failure_keeps_previous_file_and_path(
        self, login, developer, prefix, file_source, studio_tree, monkeypatch, action,
    ):
        from pathlib import Path

        from django.core.files.uploadedfile import SimpleUploadedFile

        target = studio_tree.project_root / file_source.config["path"]
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(b"previous")
        original_unlink = Path.unlink

        def refuse_old(path, *args, **kwargs):
            if path == target:
                raise PermissionError("synthetic deletion failure")
            return original_unlink(path, *args, **kwargs)

        monkeypatch.setattr(Path, "unlink", refuse_old)
        data = {"action": "remove"} if action == "remove" else {
            "file": SimpleUploadedFile("new.xlsx", b"new bytes"),
        }
        response = login(developer).post(f"{prefix}/api/datasources/budget/upload", data)
        assert response.status_code == 500
        file_source.refresh_from_db()
        assert file_source.config["path"] == "data-sources/files/budget.csv"
        assert target.read_bytes() == b"previous"
        assert list(target.parent.iterdir()) == [target]

    def test_viewer_cannot_remove(self, login, viewer, prefix, file_source, studio_tree):
        target = studio_tree.project_root / file_source.config["path"]
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(b"preserved")
        response = login(viewer).post(f"{prefix}/api/datasources/budget/upload", {"action": "remove"})
        assert response.status_code == 403
        assert target.read_bytes() == b"preserved"

    def test_remove_refused_without_upload_flag(self, login, developer, prefix, studio_tree):
        ds = DataSource.objects.create(
            studio=studio_tree, name="fixed", type="file", config={"path": "data-sources/files/fixed.csv"},
        )
        target = studio_tree.project_root / ds.config["path"]
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(b"preserved")
        response = login(developer).post(f"{prefix}/api/datasources/fixed/upload", {"action": "remove"})
        assert response.status_code == 403
        assert target.read_bytes() == b"preserved"

    def test_a_first_upload_names_the_file_when_no_path_is_set(
        self, login, developer, prefix, studio_tree
    ):
        from django.core.files.uploadedfile import SimpleUploadedFile

        ds = DataSource.objects.create(
            studio=studio_tree, name="fresh", type="file", config={"upload": True}
        )
        login(developer).post(
            f"{prefix}/api/datasources/fresh/upload",
            {"file": SimpleUploadedFile("q3-export.xlsx", b"xl")},
        )
        ds.refresh_from_db()
        assert ds.config["path"] == "data-sources/files/fresh.xlsx"
        assert (studio_tree.project_root / "data-sources/files/fresh.xlsx").exists()

    def test_a_repo_path_can_be_uploaded_to(
        self, login, developer, prefix, studio_tree
    ):
        """Regression: uploading and living in the repo are independent. A
        source whose file arrives by git push may still be refreshed here."""
        from django.core.files.uploadedfile import SimpleUploadedFile

        DataSource.objects.create(
            studio=studio_tree, name="committed", type="file",
            config={"path": "reports/sales/data.csv", "upload": True},
        )
        resp = login(developer).post(
            f"{prefix}/api/datasources/committed/upload",
            {"file": SimpleUploadedFile("data.csv", b"fresh\n")},
        )
        assert resp.json()["ok"] is True
        target = studio_tree.project_root / "reports/sales/data.csv"
        assert target.read_bytes() == b"fresh\n"

    def test_oversized_upload_leaves_the_previous_file_intact(
        self, login, developer, prefix, file_source, studio_tree
    ):
        from django.core.files.uploadedfile import SimpleUploadedFile

        from apps.core.models import InstanceConfig

        target = studio_tree.project_root / "data-sources/files/budget.csv"
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(b"good data")

        row = InstanceConfig.load()
        row.max_upload_mb = 1
        row.save()

        resp = login(developer).post(
            f"{prefix}/api/datasources/budget/upload",
            {"file": SimpleUploadedFile("budget.csv", b"x" * (2 * 1024 * 1024))},
        )
        assert resp.status_code == 413
        assert target.read_bytes() == b"good data"
        assert not target.with_name("budget.csv.part").exists()

    def test_studio_route_refuses_an_org_source(
        self, login, developer, prefix, org, studio_tree
    ):
        """Shared bytes are replaced through the organization's own route, by
        an org admin — not by any studio developer who can see the name."""
        from django.core.files.uploadedfile import SimpleUploadedFile

        DataSource.objects.create(
            org=org, name="shared", type="file", config={"upload": True}
        )
        resp = login(developer).post(
            f"{prefix}/api/datasources/shared/upload",
            {"file": SimpleUploadedFile("shared.csv", b"x")},
        )
        assert resp.status_code == 404


class TestOrgUpload:
    @pytest.fixture
    def org_file(self, org, data_dir):
        """data_dir, always: without it these write into the real .data-test
        tree and leak between runs."""
        return DataSource.objects.create(
            org=org, name="shared", type="file", config={"upload": True}
        )

    @pytest.fixture
    def org_prefix(self, org):
        return f"/orgs/{org.slug}/settings/datasources"

    def test_upload_lands_in_the_org_share(
        self, login, org_admin, org, org_prefix, org_file, data_dir
    ):
        from django.core.files.uploadedfile import SimpleUploadedFile

        resp = login(org_admin).post(
            f"{org_prefix}/shared/upload",
            {"file": SimpleUploadedFile("extract.csv", b"a,b\n1,2\n")},
        )
        assert resp.json()["ok"] is True
        target = data_dir / "orgs" / org.slug / "data-sources" / "files" / "shared.csv"
        assert target.read_bytes() == b"a,b\n1,2\n"
        org_file.refresh_from_db()
        assert org_file.config["path"] == "files/shared.csv"

    def test_org_admin_replaces_and_removes_shared_file(
        self, login, org_admin, org_prefix, org_file, studio_tree,
    ):
        import yaml
        from django.core.files.uploadedfile import SimpleUploadedFile

        from apps.datasources.materialize import materialize, stored_file
        from apps.datasources.models import RepoDataSource

        RepoDataSource.objects.create(studio=studio_tree, name="shared", type="file",
                                      config={"upload": True, "path": "baseline.xlsx"})
        client = login(org_admin)
        url = f"{org_prefix}/shared/upload"
        assert client.post(url, {"file": SimpleUploadedFile("old.xlsx", b"old")}).status_code == 200
        org_file.refresh_from_db()
        old = stored_file(org_file)
        assert client.post(url, {"file": SimpleUploadedFile("new.csv", b"value\nnew\n")}).status_code == 200
        org_file.refresh_from_db()
        new = stored_file(org_file)
        assert new.suffix == ".csv" and not old.exists()
        materialize(studio_tree)
        config = yaml.safe_load((studio_tree.datasources_dir / "config.yaml").read_text())
        assert config["sources"]["shared"]["path"] == str(new)
        assert client.post(url, {"action": "remove"}).status_code == 200
        org_file.refresh_from_db()
        assert org_file.config["path"] == "" and not new.exists()
        materialize(studio_tree)
        config = yaml.safe_load((studio_tree.datasources_dir / "config.yaml").read_text())
        assert not config["sources"]["shared"].get("path")

    def test_every_studio_sees_it(self, login, org_admin, org_prefix, org_file, studio_tree):
        from django.core.files.uploadedfile import SimpleUploadedFile

        login(org_admin).post(
            f"{org_prefix}/shared/upload",
            {"file": SimpleUploadedFile("extract.csv", b"a,b\n")},
        )
        url = f"/s/{studio_tree.org.slug}/{studio_tree.slug}/api/datasources"
        body = login(org_admin).get(url).json()
        entry = {s["name"]: s for s in body["sources"]}["shared"]
        assert entry["status"] == "available" and entry["scope"] == "org"

    def test_download(self, login, org_admin, org_prefix, org_file):
        from django.core.files.uploadedfile import SimpleUploadedFile

        login(org_admin).post(
            f"{org_prefix}/shared/upload",
            {"file": SimpleUploadedFile("extract.csv", b"a,b\n")},
        )
        resp = login(org_admin).get(f"{org_prefix}/shared/download")
        assert resp.status_code == 200
        assert b"".join(resp.streaming_content) == b"a,b\n"
        assert AuditLog.objects.filter(action="datasource.download", target_id=str(org_file.pk)).exists()

    def test_org_member_cannot_upload(self, login, member, org_prefix, org_file):
        from django.core.files.uploadedfile import SimpleUploadedFile

        resp = login(member).post(
            f"{org_prefix}/shared/upload",
            {"file": SimpleUploadedFile("x.csv", b"x")},
        )
        assert resp.status_code in (403, 404)

    def test_studio_page_downloads_a_shared_file_through_its_own_route(
        self, login, org_admin, org_prefix, org_file, studio_tree, org
    ):
        """A studio developer may read every source their reports read, so the
        Download link must not point at the org-admin-only route."""
        from django.core.files.uploadedfile import SimpleUploadedFile

        login(org_admin).post(
            f"{org_prefix}/shared/upload",
            {"file": SimpleUploadedFile("extract.csv", b"a,b\n")},
        )
        url = f"/s/{org.slug}/{studio_tree.slug}/settings/datasources"
        html = login(org_admin).get(url).content.decode()
        studio_route = f"/s/{org.slug}/{studio_tree.slug}/api/datasources/shared/download"
        assert studio_route in html
        # Shared rows are read-only here: replacing the file happens in
        # Organization settings, reached via the row's manage link.
        assert f"{org_prefix}/shared/upload" not in html
        assert "Manage shared source →" in html
        assert f"{org_prefix}/shared/edit" in html

    def test_a_developer_can_download_a_shared_file(
        self, login, org_admin, developer, org_prefix, org_file, org, studio_tree
    ):
        from django.core.files.uploadedfile import SimpleUploadedFile

        login(org_admin).post(
            f"{org_prefix}/shared/upload",
            {"file": SimpleUploadedFile("extract.csv", b"a,b\n")},
        )
        prefix = f"/s/{org.slug}/{studio_tree.slug}"
        resp = login(developer).get(f"{prefix}/api/datasources/shared/download")
        assert resp.status_code == 200
        assert b"".join(resp.streaming_content) == b"a,b\n"

    def test_storage_quota_refuses_the_upload(
        self, login, org_admin, org, org_prefix, org_file, data_dir, settings
    ):
        from django.core.files.uploadedfile import SimpleUploadedFile

        from apps.orgs.models import OrgQuota

        settings.TRELLUM_QUOTAS_ENABLED = True
        OrgQuota.objects.create(org=org, max_storage_mb=1)
        resp = login(org_admin).post(
            f"{org_prefix}/shared/upload",
            {"file": SimpleUploadedFile("big.csv", b"x" * (2 * 1024 * 1024))},
        )
        assert resp.status_code == 413
        assert "limited to 1 MB" in resp.json()["error"]


class TestManagementUI:
    def test_list_shows_sources_and_links_to_separate_create_page(
        self, login, org_admin, org, studio_tree
    ):
        prefix = f"/s/{org.slug}/{studio_tree.slug}"
        page = login(org_admin).get(f"{prefix}/settings/datasources").content.decode()
        assert 'href="' + prefix + '/settings/datasources/new?catalog=1">Add data source</a>' in page
        assert 'id="ds-form"' not in page

    def test_create_validation_retains_draft_and_save_returns_to_list(
        self, login, org_admin, org, studio_tree
    ):
        client = login(org_admin)
        list_url = f"/s/{org.slug}/{studio_tree.slug}/settings/datasources"
        create_url = list_url + "/new"
        invalid = client.post(create_url, {"name": "", "type": "postgres", "host": "draft-host"})
        assert invalid.status_code == 200
        assert 'value="draft-host"' in invalid.content.decode()
        assert not DataSource.objects.filter(studio=studio_tree).exists()

        saved = client.post(create_url, {
            "name": "warehouse", "type": "postgres", "host": "db.internal",
            "user": "svc", "password": "private-secret",
        })
        assert saved.status_code == 302 and saved.url == list_url
        source = DataSource.objects.get(studio=studio_tree, name="warehouse")
        assert source.credentials == {"user": "svc", "password": "private-secret"}

    def test_create_ajax_redirects_but_editor_saves_in_place_after_persistence(
        self, login, org_admin, org, studio_tree
    ):
        client = login(org_admin)
        list_url = f"/s/{org.slug}/{studio_tree.slug}/settings/datasources"
        headers = {"HTTP_X_TRELLUM_FORM": "1", "HTTP_ACCEPT": "application/json"}
        response = client.post(list_url + "/new", {
            "name": "warehouse", "type": "postgres", "host": "db.internal",
        }, **headers)
        assert response.status_code == 200
        assert response.json()["redirect"] == list_url
        source = DataSource.objects.get(studio=studio_tree, name="warehouse")
        response = client.post(list_url + "/warehouse/edit", {
            "action": "save", "name": "warehouse", "type": "postgres", "host": "db2",
        }, **headers)
        assert response.status_code == 200
        assert "redirect" not in response.json()
        assert response.json()["source_name"] == "warehouse"
        assert response.json()["edit_url"] == list_url + "/warehouse/edit"
        source.refresh_from_db()
        assert source.config["host"] == "db2"

    def test_create_and_editor_keep_scope_permissions(self, login, viewer, org, studio_tree):
        client = login(viewer)
        studio_create = f"/s/{org.slug}/{studio_tree.slug}/settings/datasources/new"
        org_create = f"/orgs/{org.slug}/settings/datasources/new"
        assert client.get(studio_create).status_code == 403
        assert client.get(org_create).status_code == 403

    def test_create_endpoints_force_their_scope_and_org_creation_requires_org_admin(
        self, login, org_admin, developer, org, studio_tree
    ):
        org_url = f"/orgs/{org.slug}/settings/datasources/new"
        studio_url = f"/s/{org.slug}/{studio_tree.slug}/settings/datasources/new"
        assert login(developer).get(org_url).status_code == 403
        client = login(org_admin)
        response = client.post(org_url, {
            "name": "shared", "type": "postgres", "scope": "studio",
        })
        assert response.status_code == 302
        assert DataSource.objects.filter(org=org, name="shared").exists()
        assert not DataSource.objects.filter(studio=studio_tree, name="shared").exists()
        response = client.post(studio_url, {
            "name": "local", "type": "postgres", "scope": "org",
        })
        assert response.status_code == 403
        assert not DataSource.objects.filter(studio=studio_tree, name="local").exists()
        assert not DataSource.objects.filter(org=org, name="local").exists()
        response = client.post(studio_url, {
            "name": "local", "type": "postgres", "scope": "studio",
        })
        assert response.status_code == 302
        assert DataSource.objects.filter(studio=studio_tree, name="local").exists()
        assert not DataSource.objects.filter(org=org, name="local").exists()

    def test_connection_option_is_available_for_remote_query_types_only(
        self, login, org_admin, org, studio_tree
    ):
        url = f"/s/{org.slug}/{studio_tree.slug}/settings/datasources/new"
        html = login(org_admin).get(url).content.decode()
        assert 'name="new_connection_per_query"' in html
        for type_ in (
            "postgres", "mysql", "vertica", "clickhouse", "sqlserver", "redshift",
            "trino", "databricks", "snowflake", "bigquery",
        ):
            assert f'"{type_}"' in html
        # The selector's per-type map drives visibility; local/file-like sources
        # do not receive this option.
        type_map = html.split('<script id="type-fields" type="application/json">', 1)[1].split("</script>", 1)[0]
        import json

        fields = json.loads(type_map)
        assert all("new_connection_per_query" in fields[t] for t in (
            "postgres", "mysql", "vertica", "clickhouse", "sqlserver", "redshift",
            "trino", "databricks", "snowflake", "bigquery",
        ))
        assert all("new_connection_per_query" not in fields[t] for t in (
            "file", "google_sheets", "onedrive", "sqlite", "duckdb",
        ))

    def test_create_source_splits_config_and_credentials(
        self, login, org_admin, org, studio_tree
    ):
        url = f"/s/{org.slug}/{studio_tree.slug}/settings/datasources"
        resp = login(org_admin).post(
            url,
            {
                "name": "warehouse", "type": "postgres", "description": "dw",
                "host": "db.internal", "port": 5432, "database": "core",
                "user": "svc", "password": "pw-secret",
            },
        )
        assert resp.status_code == 302
        ds = DataSource.objects.get(studio=studio_tree, name="warehouse")
        assert ds.config == {"host": "db.internal", "port": 5432, "database": "core"}
        assert ds.credentials == {"user": "svc", "password": "pw-secret"}

    def test_new_connection_setting_saves_edits_and_is_removed_on_type_switch(
        self, login, org_admin, org, studio_tree
    ):
        url = f"/s/{org.slug}/{studio_tree.slug}/settings/datasources"
        client = login(org_admin)
        response = client.post(url, {
            "name": "warehouse", "type": "postgres", "scope": "studio",
            "host": "db.internal", "user": "svc", "password": "pw",
            "new_connection_per_query": "on",
        })
        assert response.status_code == 302
        ds = DataSource.objects.get(studio=studio_tree, name="warehouse")
        assert ds.config["new_connection_per_query"] is True

        response = client.post(url, {
            "id": ds.pk, "name": "warehouse", "type": "postgres", "scope": "studio",
            "host": "db.internal", "user": "svc", "password": "",
        })
        assert response.status_code == 302
        ds.refresh_from_db()
        assert ds.config["new_connection_per_query"] is False

        response = client.post(url, {
            "id": ds.pk, "name": "warehouse", "type": "file", "scope": "studio",
            "path": "data-sources/files/warehouse.csv", "upload": "on",
        })
        assert response.status_code == 302
        ds.refresh_from_db()
        assert ds.config == {"path": "data-sources/files/warehouse.csv", "upload": True}

    def test_new_connection_setting_can_be_saved_at_organization_scope(
        self, login, org_admin, org, studio_tree
    ):
        url = f"/orgs/{org.slug}/settings/datasources"
        response = login(org_admin).post(url, {
            "name": "shared_warehouse", "type": "trino", "scope": "org",
            "host": "db.internal", "user": "svc", "new_connection_per_query": "on",
        })
        assert response.status_code == 302
        ds = DataSource.objects.get(org=org, name="shared_warehouse")
        assert ds.config["new_connection_per_query"] is True

    def test_org_edit_preserves_explicit_false_override(self, login, org_admin, org):
        ds = DataSource.objects.create(
            org=org, name="warehouse", type="postgres",
            config={"host": "db", "new_connection_per_query": False},
            credentials={"user": "svc", "password": "pw"},
        )
        url = f"/orgs/{org.slug}/settings/datasources"
        response = login(org_admin).post(url, {
            "id": ds.pk, "name": "warehouse", "type": "postgres", "scope": "org",
            "host": "db2", "user": "svc", "password": "",
        })
        assert response.status_code == 302
        ds.refresh_from_db()
        assert ds.config["new_connection_per_query"] is False

    def test_blank_password_keeps_stored(self, login, org_admin, org, studio_tree, pg_source):
        url = f"/s/{org.slug}/{studio_tree.slug}/settings/datasources"
        login(org_admin).post(
            url,
            {
                "id": pg_source.pk, "name": "warehouse", "type": "postgres",
                "host": "h2", "user": "u", "password": "",
            },
        )
        pg_source.refresh_from_db()
        assert pg_source.config["host"] == "h2"
        assert pg_source.credentials["password"] == "p"  # kept

    def test_configure_asks_for_tunnel_secrets_only_when_the_declaration_tunnels(
        self, login, org_admin, org, studio_tree, monkeypatch,
    ):
        from apps.datasources import views
        from apps.datasources.models import RepoDataSource

        url = f"/s/{org.slug}/{studio_tree.slug}/settings/datasources"
        RepoDataSource.objects.create(
            studio=studio_tree, name="plain", type="postgres", config={"host": "db"},
            source_file="data-sources/config.yaml",
        )
        RepoDataSource.objects.create(
            studio=studio_tree, name="tunnelled", type="postgres",
            config={"host": "db", "ssh_host": "bastion", "ssh_user": "ops"},
            source_file="data-sources/config.yaml",
        )
        client = login(org_admin)

        def configure_form(name):
            # The dedicated editor contains only the declaration's credential fields.
            html = client.get(f"{url}/{name}/edit").content.decode()
            return html.split('id="ds-editor"')[1].split("</form>")[0]

        assert 'name="ssh_private_key"' not in configure_form("plain")
        html = configure_form("tunnelled")
        assert 'name="ssh_private_key"' in html and 'name="ssh_password"' in html
        assert "bastion" in client.get(f"{url}/tunnelled/edit").content.decode()

        # Saving runs a real connection check; not the point here.
        monkeypatch.setattr(views, "run_state_check", lambda state: (True, "ok"))
        client.post(url, {
            "action": "configure", "name": "tunnelled",
            "user": "u", "password": "p", "ssh_private_key": "PEM",
        })
        ds = DataSource.objects.get(studio=studio_tree, name="tunnelled")
        assert ds.credentials == {"user": "u", "password": "p", "ssh_private_key": "PEM"}

    def test_configure_overrides_repository_setting_and_can_turn_it_off(
        self, login, org_admin, org, studio_tree, monkeypatch
    ):
        from apps.datasources import views
        from apps.datasources.models import RepoDataSource

        url = f"/s/{org.slug}/{studio_tree.slug}/settings/datasources"
        RepoDataSource.objects.create(
            studio=studio_tree, name="warehouse", type="postgres",
            config={"host": "db", "new_connection_per_query": True},
            source_file="data-sources/config.yaml",
        )
        client = login(org_admin)
        html = client.get(f"{url}/warehouse/edit").content.decode()
        checkbox = html.split('type="checkbox" name="new_connection_per_query"', 1)[1]
        assert "checked" in checkbox.split(">", 1)[0]
        assert html.count('id="id_new_connection_per_query"') == 1
        monkeypatch.setattr(views, "run_state_check", lambda _state: (True, "ok"))

        client.post(url, {
            "action": "configure", "name": "warehouse", "user": "u", "password": "p",
            "new_connection_per_query": "on",
        })
        ds = DataSource.objects.get(studio=studio_tree, name="warehouse")
        assert ds.config["new_connection_per_query"] is True

        client.post(url, {
            "action": "configure", "name": "warehouse", "user": "u", "password": "",
            "new_connection_per_query": "false",
        })
        ds.refresh_from_db()
        assert ds.config["new_connection_per_query"] is False

        # A client that predates the checkbox retains the explicit override.
        client.post(url, {"action": "configure", "name": "warehouse", "user": "u"})
        ds.refresh_from_db()
        assert ds.config["new_connection_per_query"] is False

    def test_configure_ignores_unsupported_crafted_option(self, login, org_admin, org, studio_tree, monkeypatch):
        from apps.datasources import views
        from apps.datasources.models import RepoDataSource

        url = f"/s/{org.slug}/{studio_tree.slug}/settings/datasources"
        RepoDataSource.objects.create(
            studio=studio_tree, name="sharepoint", type="onedrive",
            config={"tenant_id": "tid", "client_id": "cid", "site_url": "https://example.com"},
            source_file="data-sources/config.yaml",
        )
        client = login(org_admin)
        html = client.get(f"{url}/sharepoint/edit").content.decode()
        configure_form = html.split('id="ds-editor"', 1)[1].split("</form>", 1)[0]
        assert 'type="checkbox" name="new_connection_per_query"' not in configure_form
        assert 'id="configure_new_connection_per_query"' not in configure_form
        monkeypatch.setattr(views, "run_state_check", lambda _state: (True, "ok"))

        client.post(url, {
            "action": "configure", "name": "sharepoint", "client_secret": "secret",
            "new_connection_per_query": "on",
        })
        ds = DataSource.objects.get(studio=studio_tree, name="sharepoint")
        assert "new_connection_per_query" not in (ds.config or {})

    def test_new_studio_binding_inherits_org_lifecycle_override_on_legacy_configure_post(
        self, login, org_admin, org, studio_tree, monkeypatch
    ):
        from apps.datasources import views
        from apps.datasources.models import RepoDataSource

        url = f"/s/{org.slug}/{studio_tree.slug}/settings/datasources"
        RepoDataSource.objects.create(
            studio=studio_tree, name="warehouse", type="postgres",
            config={"host": "db", "new_connection_per_query": True},
            source_file="data-sources/config.yaml",
        )
        DataSource.objects.create(
            org=org, name="warehouse", type="postgres",
            config={"new_connection_per_query": False},
            credentials={"user": "shared", "password": "pw"},
        )
        monkeypatch.setattr(views, "run_state_check", lambda _state: (True, "ok"))

        response = login(org_admin).post(url, {
            "action": "configure", "name": "warehouse", "user": "studio-user",
            "password": "studio-password",
        })
        assert response.status_code == 302
        ds = DataSource.objects.get(studio=studio_tree, name="warehouse")
        assert ds.config["new_connection_per_query"] is False
        assert ds.credentials == {"user": "studio-user", "password": "studio-password"}
        assert DataSource.objects.get(org=org, name="warehouse").credentials == {
            "user": "shared", "password": "pw",
        }

    def test_delete(self, login, org_admin, org, studio_tree, pg_source):
        url = f"/s/{org.slug}/{studio_tree.slug}/settings/datasources"
        login(org_admin).post(url, {"action": "delete", "id": pg_source.pk})
        assert not DataSource.objects.filter(pk=pg_source.pk).exists()

    def test_developer_cannot_manage(self, login, developer, org, studio_tree):
        url = f"/s/{org.slug}/{studio_tree.slug}/settings/datasources"
        assert login(developer).get(url).status_code == 403

    def test_duplicate_name_rejected(self, login, org_admin, org, studio_tree, pg_source):
        url = f"/s/{org.slug}/{studio_tree.slug}/settings/datasources"
        resp = login(org_admin).post(
            url, {"name": "warehouse", "type": "mysql"},
        )
        assert resp.status_code == 200  # re-rendered with error
        assert DataSource.objects.filter(studio=studio_tree, name="warehouse").count() == 1
