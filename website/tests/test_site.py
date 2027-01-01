import re
import shutil
import struct
from html import escape
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import unquote, urljoin, urlparse

import pytest
from apps.blog import posts as blog
from apps.docs import markdown, nav
from django.conf import settings


@pytest.mark.parametrize(
    "path", ["/", "/privacy/", "/terms/", "/cookies/", "/tour/", "/docs/latest/", "/blog/"]
)
def test_public_pages_render(client, path):
    assert client.get(path).status_code == 200


def test_static_product_contract(client):
    body = client.get("/").content.decode()
    assert "AGPL-3.0-only" in body
    text = " ".join(re.sub("<[^>]+>", " ", body).split())
    assert "Open source Python framework" in text
    assert "From question to published report." in text
    assert "Bring together anything Python can read." in text
    assert "The report lives in your repository." in text
    assert "\u2014" not in body
    prose = re.sub(
        r"<!--.*?-->|<(?:pre|code|script)\b[^>]*>.*?</(?:pre|code|script)>",
        "",
        body,
        flags=re.I | re.S,
    )
    assert "--" not in prose
    assert "cs-beta" not in body
    assert ">Beta<" not in body
    assert 'id="walkthrough"' in body
    assert 'id="walkthrough-video"' in body
    assert 'preload="none"' in body
    assert 'data-tour="0"' in body and 'data-tour="1"' in body
    assert "/static/media/report-walkthrough.mp4" in body
    assert 'poster="/static/media/home/fulfilment.jpg"' in body
    static = Path(settings.BASE_DIR) / "static"
    player = (static / "home.js").read_text(encoding="utf-8")
    media_root = static / "media"
    assert len(list((media_root / "home").glob("chapter-*.jpg"))) == 9
    for suffix in ("-1600", "-1920", "-2560"):
        assert suffix in player
    for media_name in ("portal-tour.mp4", "portal-tour.vtt"):
        assert media_name in player
        assert (media_root / media_name).is_file()
    for media_name in (
        "report-walkthrough.mp4",
        "report-walkthrough-1600.mp4",
        "report-walkthrough-1920.mp4",
        "report-walkthrough-2560.mp4",
        "home/fulfilment.jpg",
        "home/stage-comparison.png",
    ):
        assert (media_root / media_name).is_file()
    for review_shot in ("report-review-before.png", "report-review-after.png"):
        png = (media_root / review_shot).read_bytes()
        assert png[:8] == b"\x89PNG\r\n\x1a\n"
        assert struct.unpack(">II", png[16:24]) == (2880, 2000)
    assert "metrics.yaml" in body
    assert body.count("data-source=") == 4
    assert body.count("data-path=") == 4
    sections = (
        "walkthrough", "sources", "investigate", "git-flow", "framework",
        "workbench", "examples", "features", "governance",
    )
    positions = [body.index(f'id="{section}"') for section in sections]
    assert positions == sorted(positions)
    assert "https://github.com/trellumhq/trellum" in body
    assert 'href="/demo/"' in body
    assert "Explore live demos" in body
    assert "/demo/checkout-findings/" not in body
    assert "demo." + "trellum.dev" not in body
    assert "python -m pip install trellum" in body
    assert 'id="recipe"' in body
    assert 'id="copyRecipe"' in body
    assert "run the relevant checks, and open a live browser review" in body
    assert 'class="htab' not in body
    assert "virtual environment" not in body
    assert "python -m trellum" not in body
    assert "trellum init" not in body
    assert "trellum setup project" in body
    site_js = (Path(settings.BASE_DIR) / "static" / "site.js").read_text(encoding="utf-8")
    assert "btn.dataset.copyLabel" in site_js
    assert "who opened it" not in body
    assert "MFA on every tier" not in body
    assert "One question. Three ways to share it." in body
    assert client.get("/waitlist/").status_code == 404
    assert client.get("/healthz").status_code == 404
    assert settings.MIDDLEWARE == []
    assert settings.DATABASES["default"]["ENGINE"] == "django.db.backends.dummy"


def test_source_showcase_links_each_preview_to_its_original(client):
    body = client.get("/").content.decode()
    gallery = body.split('<div class="source-gallery">', 1)[1].split('class="source-example"', 1)[0]
    for name in ("connector-catalogue.png", "tour/portal-datasources.png"):
        url = f"/static/media/{name}"
        assert f'href="{url}"' in gallery
        assert f'src="{url}"' in gallery
    assert 'href="/docs/latest/portal/connecting-your-data-sources/"' in gallery


def test_tour_page_has_accessible_self_paced_screenshot_slides(client):
    body = client.get("/tour/").content.decode()
    assert 'data-tour-picker' in body
    assert 'data-tour-prev disabled' in body
    assert 'data-tour-next' in body
    assert 'data-tour-position aria-live="polite">1 of 14' in body
    assert 'data-slide="14"' in body
    assert body.count('class="tour-slide"') == 14
    assert body.count('<h3>What to look for</h3>') == 14
    assert body.count('target="_blank"') == 14
    assert body.count('alt="') >= 14
    assert "JavaScript is off. Scroll through the 14 features below" in body
    assert 'alt="The studio’s saved SQLite and CSV sources, with report counts in the Used by column."' in body
    assert 'id="slide-portal-repository"' in body
    assert 'alt="Choose whether to use an existing Git repository or create one."' in body
    assert 'alt="Read the organization-wide rate limit for report live queries."' in body
    assert 'alt="Review the Workspace Chat runtime, AI toggle, and provider connection fields."' in body
    images = re.findall(
        r'<img src="/static/(media/tour/[^"]+\.png)"[^>]*width="(\d+)" height="(\d+)"',
        body,
    )
    assert len(images) == 14
    for relative, width, height in images:
        png = (settings.BASE_DIR / "static" / relative).read_bytes()
        assert png[:8] == b"\x89PNG\r\n\x1a\n"
        assert (int(width), int(height)) == (1280, 720)
        assert struct.unpack(">II", png[16:24]) == (1280, 720)
    assert 'static/tour.js' in body
    assert "/static/media/portal-tour.mp4" not in body
    assert 'autoplay' not in body
    assert "/docs/latest/install/try-it/" in body
    assert "/demo/" in body
    assert "do not depict an agent session" in body
    assert "No remote Git repository, AI assistant provider or email service is configured" in body


def test_legal_pages_describe_the_static_site(client):
    privacy = " ".join(client.get("/privacy/").content.decode().split())
    terms = " ".join(client.get("/terms/").content.decode().split())
    cookies = client.get("/cookies/").content.decode()
    assert "GitHub's privacy statement" in privacy
    for retired_term in ("brevo", "waitlist", "unsubscribe"):
        assert retired_term not in (privacy + terms + cookies).lower()
    assert "AGPL-3.0-only" in terms
    assert "Third-party and contributor notices retain their own terms" in terms
    assert "under MIT" not in terms
    assert "order form" not in terms
    assert "sets no cookies" in cookies
    assert "pending legal review" not in privacy + terms + cookies


def test_robots_and_sitemap(client):
    robots = client.get("/robots.txt").content.decode()
    sitemap = client.get("/sitemap.xml").content.decode()
    assert "Sitemap: https://trellum.dev/sitemap.xml" in robots
    assert "Disallow:" not in robots
    for path in ("/", "/privacy/", "/terms/", "/cookies/", "/tour/", "/docs/latest/"):
        assert f"https://trellum.dev{path}" in sitemap


def test_docs_root_redirects_to_default_version(client):
    response = client.get("/docs/")
    assert response.status_code == 302
    assert response["Location"] == "/docs/latest/"


def test_unreleased_docs_show_their_provenance(client):
    marker = nav.version_root("latest") / ".unreleased"
    body = client.get("/docs/latest/").content.decode()
    assert ("Development documentation" in body) == marker.is_file()


def test_versions_are_stable_semver_and_sorted_numerically(tmp_path, settings):
    for name in ("latest", "v0.9.0", "v0.10.0", "v0.10.0-rc1", "draft"):
        (tmp_path / name).mkdir()
    settings.DOCS_ROOT = tmp_path
    assert nav.versions() == ["latest", "v0.10.0", "v0.9.0"]


@pytest.mark.parametrize("page", nav.pages("latest"), ids=lambda page: page.slug)
def test_every_nav_page_renders(client, page):
    response = client.get(page.url)
    assert response.status_code == 200
    assert escape(page.title) in response.content.decode()


def test_nav_pages_all_have_source_files():
    for version in nav.versions():
        assert nav.pages(version)
        assert all(nav.source_path(version, page.slug) for page in nav.pages(version))


def test_every_referenced_figure_exists():
    for version in nav.versions():
        figures = nav.figures_dir(version)
        for page in nav.pages(version):
            source = nav.source_path(version, page.slug)
            for match in markdown.FIGURE_RE.finditer(source.read_text(encoding="utf-8")):
                assert (figures / f"{match.group('name')}.html").is_file()


def test_internal_doc_links_resolve():
    known = {
        (page.version, page.slug)
        for version in nav.versions()
        for page in nav.pages(version)
    }
    for version in nav.versions():
        for page in nav.pages(version):
            text = nav.source_path(version, page.slug).read_text(encoding="utf-8")
            for match in markdown.DOC_LINK_RE.finditer(text):
                assert (match.group("version"), match.group("slug")) in known
            rendered = markdown.render(nav.source_path(version, page.slug), nav.figures_dir(version))
            for href in re.findall(r'href="([^"]+)"', rendered.html):
                target = urlparse(href)
                if not target.scheme and not target.netloc:
                    assert not target.path.endswith(".md"), (page.url, href)
            if version != "latest":
                assert 'href="/docs/latest/' not in rendered.html


def test_docs_link_repository_screenshots_to_website_media(tmp_path, settings):
    settings.DOCS_ROOT = tmp_path
    source = tmp_path / "latest" / "portal" / "sources.md"
    source.parent.mkdir(parents=True)
    source.write_text(
        "# Data sources\n\n"
        "[![Connector catalogue](../../../website/static/media/connector-catalogue.png)]"
        "(../../../website/static/media/connector-catalogue.png)\n\n"
        "[View saved sources](../../../website/static/media/tour/portal-datasources.png)\n\n"
        "![Unrelated image](../../../docs/diagram.png)\n",
        encoding="utf-8",
    )
    html = markdown.render(source).html
    assert 'src="/static/media/connector-catalogue.png"' in html
    assert 'href="/static/media/connector-catalogue.png"' in html
    assert 'href="/static/media/tour/portal-datasources.png"' in html
    assert 'src="../../../docs/diagram.png"' in html


def test_canonical_latest_docs_render_and_links_resolve(client, tmp_path, settings):
    canonical = Path(__file__).resolve().parents[2] / "docs" / "customer"
    shutil.copytree(canonical, tmp_path / "latest")
    settings.DOCS_ROOT = tmp_path
    settings.DOCS_CACHE = False

    pages = nav.pages("latest")
    listed_slugs = {page.slug for page in pages}
    markdown_slugs = {
        path.relative_to(canonical).with_suffix("").as_posix()
        for path in canonical.rglob("*.md")
    }
    assert listed_slugs == markdown_slugs

    class PageLinks(HTMLParser):
        def __init__(self):
            super().__init__()
            self.links = []
            self.ids = set()

        def handle_starttag(self, tag, attrs):
            attrs = dict(attrs)
            if "id" in attrs:
                self.ids.add(attrs["id"])
            if tag == "a" and attrs.get("href"):
                self.links.append(attrs["href"])

    rendered = {"/docs/latest/": client.get("/docs/latest/")}
    for page in pages:
        rendered[page.url] = client.get(page.url)

    unresolved = re.compile(
        r"\{\{(?:BRAND|AGENT_PROMPT|FRAMEWORK_REPO|DEMO_URL|figure:[a-z0-9-]+)\}\}"
    )
    parsed = {}
    for route, response in rendered.items():
        assert response.status_code == 200, route
        body = response.content.decode()
        assert not unresolved.search(body), route
        parser = PageLinks()
        parser.feed(body)
        parsed[route] = parser

    origin = "https://trellum.dev"
    for route, parser in parsed.items():
        for href in parser.links:
            target = urlparse(urljoin(f"{origin}{route}", href))
            if (
                target.netloc != "trellum.dev"
                or not target.path.startswith("/docs/latest/")
            ):
                continue
            assert target.path in parsed, f"{route}: missing docs route for {href}"
            if target.fragment:
                anchor = unquote(target.fragment)
                assert anchor in parsed[target.path].ids, (
                    f"{route}: missing #{anchor} in {target.path} (from {href})"
                )


def test_relative_doc_link_keeps_the_current_version():
    source = nav.source_path("latest", "operations/data-retention")
    body = markdown.render(source, nav.figures_dir("latest")).html
    assert '/docs/latest/operations/logs-and-monitoring/#the-audit-log' in body


@pytest.mark.parametrize("version", ["latest", "v0.10.0"])
def test_repository_doc_links_use_the_snapshot_revision(tmp_path, settings, version):
    settings.DOCS_ROOT = tmp_path
    version_root = tmp_path / version
    source = version_root / "portal" / "ai-assistant.md"
    source.parent.mkdir(parents=True)
    revision = "080c87aacdce37bf0173b34148fdb2a5972ab2be"
    (version_root / ".trellum-docs-version").write_text(
        f"release v0.10.0 {revision}\n", encoding="utf-8",
    )
    source.write_text(
        "# Assistant\n"
        "[Framework](../../../trellum/docs/COMPATIBILITY.md#optional-canonical-metric-execution)\n"
        "[Portal](../../MIGRATIONS.md#upgrade)\n"
        "[Internal](../install/try-it.md#start)\n"
        "[External](https://github.com/example/docs/blob/main/README.md#readme)\n",
        encoding="utf-8",
    )
    body = markdown.render(source).html
    repository = f"{settings.FRAMEWORK_REPO_URL}/blob/{revision}"
    assert f'href="{repository}/trellum/docs/COMPATIBILITY.md#optional-canonical-metric-execution"' in body
    assert f'href="{repository}/docs/MIGRATIONS.md#upgrade"' in body
    assert f'href="/docs/{version}/install/try-it/#start"' in body
    assert 'href="https://github.com/example/docs/blob/main/README.md#readme"' in body


def test_canonical_repository_doc_link_uses_main_without_a_snapshot(tmp_path, settings):
    settings.DOCS_ROOT = tmp_path
    source = tmp_path / "latest" / "portal" / "ai-assistant.md"
    source.parent.mkdir(parents=True)
    source.write_text("[Guide](../../../trellum/docs/COMPATIBILITY.md)", encoding="utf-8")
    assert (
        f'href="{settings.FRAMEWORK_REPO_URL}/blob/main/trellum/docs/COMPATIBILITY.md"'
        in markdown.render(source).html
    )


def test_doc_links_cannot_escape_the_repository(tmp_path, settings):
    settings.DOCS_ROOT = tmp_path
    source = tmp_path / "latest" / "portal" / "ai-assistant.md"
    source.parent.mkdir(parents=True)
    source.write_text("[Invalid](../../../../outside.md)", encoding="utf-8")
    # Leave invalid links unresolved so the static export gate rejects them.
    assert 'href="../../../../outside.md"' in markdown.render(source).html


def test_repository_doc_link_rejects_invalid_snapshot_provenance(tmp_path, settings):
    settings.DOCS_ROOT = tmp_path
    version_root = tmp_path / "latest"
    version_root.mkdir()
    (version_root / ".trellum-docs-version").write_text(
        "release v0.10.0 invalid\n", encoding="utf-8",
    )
    source = version_root / "index.md"
    source.write_text("[Guide](../../trellum/docs/COMPATIBILITY.md)", encoding="utf-8")
    with pytest.raises(ValueError, match="Invalid documentation provenance"):
        markdown.render(source)


def test_search_index_covers_every_page(client):
    payload = client.get("/docs/latest/search.json").json()
    assert {entry["url"] for entry in payload["pages"]} == {
        page.url for page in nav.pages("latest")
    }


def test_stable_version_routes(client, tmp_path, settings):
    shutil.copytree(nav.version_root("latest"), tmp_path / "v0.3.0")
    settings.DOCS_ROOT = tmp_path
    page = nav.pages("v0.3.0")[0]
    assert client.get("/docs/v0.3.0/").status_code == 200
    assert client.get("/docs/v0.3.0/search.json").json()["version"] == "v0.3.0"
    assert client.get(page.url).status_code == 200


def test_unknown_docs_paths_404(client):
    assert client.get("/docs/nope/").status_code == 404
    assert client.get("/docs/v9.9.9/").status_code == 404
    assert client.get("/docs/latest/not-a-page/").status_code == 404


def test_blog_corpus_renders(client):
    assert blog.posts()
    listing = client.get("/blog/").content.decode()
    for post in blog.posts():
        assert post.url in listing
        body = client.get(post.url).content.decode()
        assert "{{" not in body


def test_blog_feed_builds_without_a_database(client):
    response = client.get("/blog/rss.xml")
    assert response.status_code == 200
    assert response["Content-Type"].startswith("application/rss+xml")


def test_assets_are_cache_busted(client):
    body = client.get("/").content.decode()
    assert re.search(r'/static/home\.css\?v=\d+', body)
    assert re.search(r'/static/home\.js\?v=\d+', body)
    tour = client.get("/tour/").content.decode()
    assert re.search(r'/static/site\.css\?v=\d+', tour)
    assert "/static/home." not in tour
    assert re.search(r'/static/site\.js\?v=\d+', body)


def test_public_site_uses_the_console_palette():
    css = (Path(settings.BASE_DIR) / "static" / "site.css").read_text(encoding="utf-8")
    templates = Path(settings.BASE_DIR) / "templates"
    shell = (templates / "_shell.html").read_text(encoding="utf-8")
    landing = (templates / "pages" / "landing.html").read_text(encoding="utf-8")

    for token in (
        "--bg:#F6F7F8",
        "--bg-card:#FFFFFF",
        "--bg-hover:#EEF1F3",
        "--text:#172126",
        "--text2:#475569",
        "--border:#E2E6EA",
        "--bg:#111315",
        "--bg-card:#181B1F",
        "--bg-hover:#23272D",
        "--text:#F3F4F6",
        "--text2:#A7ADB8",
        "--border:#30363D",
        "--accent:#0F766E",
        "--accent-hover:#115E59",
        "--accent-ink:#2DD4BF",
        "--r-sm:8px; --r-md:8px; --r-lg:10px",
    ):
        assert token in css

    assert "linear-gradient" not in css
    assert "background:var(--scope-studio)" not in css
    assert 'class="strip"' not in shell
    assert all(name not in landing for name in ("cs-hair", "cs-duo", "rp-strip", "hb-dot"))


def test_no_hardcoded_colours_in_templates():
    colour = re.compile(r"#[0-9a-fA-F]{3,8}\b|\brgba?\s*\(")
    root = Path(settings.BASE_DIR) / "templates"
    offenders = [
        path for path in root.rglob("*.html") if colour.search(path.read_text(encoding="utf-8"))
    ]
    assert offenders == []
