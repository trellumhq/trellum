"""Fixed-origin clients for the hosted repository providers."""
import base64
import json
import posixpath
import re
import time
from urllib.parse import quote, urlencode, urlsplit

import httpx
import jwt
from django.conf import settings

LABELS = {"github": "GitHub", "gitlab": "GitLab", "bitbucket": "Bitbucket"}
HOSTS = {"github": "github.com", "gitlab": "gitlab.com", "bitbucket": "bitbucket.org"}
API = {
    "github": "https://api.github.com",
    "gitlab": "https://gitlab.com/api/v4",
    "bitbucket": "https://api.bitbucket.org/2.0",
}
OAUTH = {
    "github": ("https://github.com/login/oauth/authorize", "https://github.com/login/oauth/access_token"),
    "gitlab": ("https://gitlab.com/oauth/authorize", "https://gitlab.com/oauth/token"),
    "bitbucket": ("https://bitbucket.org/site/oauth2/authorize", "https://bitbucket.org/site/oauth2/access_token"),
}
MANIFEST = "schema_version: 1\n"
SLUG = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,79}\Z")
DRAFT_TITLE = "Initialize the Trellum project"


class ProviderError(Exception):
    """Fixed public message, with no upstream response or credential text."""


class ProviderUnavailable(ProviderError):
    """Transport failure with a possibly unknown write outcome."""


def config(provider):
    value = getattr(settings, "TRELLUM_REPO_PROVIDERS", {}).get(provider, {})
    origin = urlsplit(getattr(settings, "TRELLUM_REPO_PROVIDER_ORIGIN", ""))
    fields = ("client_id", "client_secret")
    if provider == "github":
        fields += ("app_id", "app_slug", "private_key")
    if (provider in LABELS and origin.scheme == "https" and origin.hostname
            and not (origin.username or origin.password or origin.path.strip("/") or origin.query or origin.fragment)
            and all(value.get(field) for field in fields)):
        return value
    return {}


def authorization_url(provider, callback_url, state, challenge):
    cfg = config(provider)
    query = {
        "client_id": cfg["client_id"], "redirect_uri": callback_url,
        "state": state, "response_type": "code",
    }
    if provider != "bitbucket":
        query.update(code_challenge=challenge, code_challenge_method="S256")
    if provider == "github":
        query["scope"] = "offline_access"
    if provider == "gitlab":
        query["scope"] = "api" if cfg["write"] else "read_api read_repository"
    return OAUTH[provider][0] + "?" + urlencode(query)


def _request(method, url, *, token=None, auth=None, exists=False, empty=False, **kwargs):
    headers = {"Accept": "application/json"}
    if token:
        headers["Authorization"] = "Bearer " + token
    if url.startswith(API["github"] + "/"):
        headers["X-GitHub-Api-Version"] = "2026-03-10"
    try:
        # Fixed destinations, no redirects or environment proxy credentials.
        with httpx.Client(timeout=2.0, trust_env=False) as client:
            with client.stream(method, url, headers=headers, auth=auth, **kwargs) as response:
                if exists and response.status_code == 404:
                    return None
                if response.status_code >= 500 or response.status_code == 429:
                    raise ProviderUnavailable("The repository provider could not confirm the operation.")
                if exists and response.status_code in (301, 302, 307, 308):
                    return {}
                if not response.is_success:
                    raise ProviderError("The provider rejected the request. Check the account, permissions and repository.")
                if exists or empty:
                    return {}
                deadline = time.monotonic() + 2
                data = bytearray()
                for chunk in response.iter_bytes():
                    data.extend(chunk)
                    if len(data) > 2_000_000 or time.monotonic() > deadline:
                        raise ProviderUnavailable("The provider response exceeded Trellum’s limits.")
                return json.loads(data)
    except httpx.HTTPError:
        raise ProviderUnavailable("The repository provider could not confirm the operation.") from None
    except (ValueError, KeyError):
        raise ProviderError("The provider returned an unsupported response.") from None


def api(provider, method, path, token, **kwargs):
    return _request(method, API[provider] + path, token=token, **kwargs)


def exchange(provider, **form):
    cfg = config(provider)
    auth = None
    if provider == "bitbucket":
        auth = (cfg["client_id"], cfg["client_secret"])
    else:
        form.update(client_id=cfg["client_id"], client_secret=cfg["client_secret"])
    raw = _request("POST", OAUTH[provider][1], auth=auth, data=form)
    if not isinstance(raw.get("access_token"), str):
        raise ProviderError("The provider did not grant access.")
    return {
        "token": raw["access_token"],
        "refresh": raw.get("refresh_token", ""),
        "expires": time.time() + int(raw["expires_in"]) if raw.get("expires_in") else None,
    }


def refresh(provider, authorization):
    if not authorization.get("refresh"):
        raise ProviderError("The repository provider authorization expired. Reconnect the provider.")
    return exchange(provider, grant_type="refresh_token", refresh_token=authorization["refresh"])


def repository_key(provider, key):
    parts = key.split("/")
    if not 2 <= len(parts) <= (12 if provider == "gitlab" else 2) or not all(SLUG.fullmatch(part) for part in parts):
        raise ProviderError("Enter a repository path such as owner/repository.")
    if len(key) > 190:
        raise ProviderError("The repository path is too long.")
    return key


def repo_path(provider, key):
    repository_key(provider, key)
    if provider == "gitlab":
        return "/projects/" + quote(key, safe="")
    return ("/repos/" if provider == "github" else "/repositories/") + key


def clone_url(provider, key):
    return f"https://{HOSTS[provider]}/{repository_key(provider, key)}.git"


def _github_access(token, key, repo_id):
    owner = key.split("/", 1)[0].casefold()
    # Read the authenticated user's list, never an installation identifier supplied by a browser.
    for page in range(1, 6):
        result = api("github", "GET", "/user/installations", token, params={"per_page": 100, "page": page})
        for item in result["installations"]:
            if item["account"]["login"].casefold() == owner:
                installation_id = int(item["id"])
                path = f"/user/installations/{installation_id}/repositories"
                for repo_page in range(1, 11):
                    rows = api("github", "GET", path, token, params={"per_page": 100, "page": repo_page})
                    if any(row["id"] == repo_id and row["full_name"].casefold() == key.casefold()
                           for row in rows["repositories"]):
                        return installation_id
                    if len(rows["repositories"]) < 100:
                        break
                break
        if len(result["installations"]) < 100:
            break
    raise ProviderError("Give the GitHub App access to this repository in GitHub and try again.")


def repo_info(provider, key, token):
    raw = api(provider, "GET", repo_path(provider, key), token)
    installation = None
    github_repo_id = None
    if provider == "github":
        key = raw["full_name"]
        github_repo_id = int(raw["id"])
        installation = _github_access(token, key, github_repo_id)
        branch = raw["default_branch"]
        write = raw.get("permissions", {}).get("push", False)
    elif provider == "gitlab":
        key = raw["path_with_namespace"]
        branch = raw.get("default_branch")
        write = max((v["access_level"] for v in raw.get("permissions", {}).values() if v), default=0) >= 30
    else:
        key = raw["full_name"]
        branch = (raw.get("mainbranch") or {}).get("name")
        owner = repository_key(provider, key).split("/", 1)[0]
        permissions = api(provider, "GET", f"/user/workspaces/{owner}/permissions/repositories", token, params={
            "q": f'repository.full_name="{key}"', "pagelen": 5,
        })
        matches = [row for row in permissions["values"] if row["repository"]["full_name"] == key]
        if not matches:
            raise ProviderError("Choose a Bitbucket repository you have been granted access to.")
        write = any(row["permission"] in ("write", "admin") for row in matches)
    return {
        "key": repository_key(provider, key), "installation": installation,
        "github_repo_id": github_repo_id, "branch": branch or "", "write": write,
    }


def list_repos(provider, token):
    if provider == "github":
        installations = api(provider, "GET", "/user/installations", token, params={"per_page": 25})
        rows = []
        for installation in installations["installations"][:5]:
            path = f"/user/installations/{int(installation['id'])}/repositories"
            rows.extend(api(provider, "GET", path, token, params={"per_page": 100})["repositories"])
        keys = (row["full_name"] for row in rows)
    elif provider == "gitlab":
        rows = api(provider, "GET", "/projects", token, params={"membership": "true", "per_page": 100})
        keys = (row["path_with_namespace"] for row in rows)
    else:
        workspaces = api(provider, "GET", "/user/workspaces", token, params={"pagelen": 10})
        rows = []
        for workspace in workspaces["values"][:5]:
            slug = workspace["workspace"]["slug"]
            if SLUG.fullmatch(slug):
                path = f"/user/workspaces/{slug}/permissions/repositories"
                rows.extend(api(provider, "GET", path, token, params={"pagelen": 100})["values"])
        keys = (row["repository"]["full_name"] for row in rows)
    return sorted(set(keys), key=str.casefold)[:500]


def mint_github_token(installation_id, repo_id, *, write=False):
    cfg = config("github")
    if not cfg or (write and not cfg["write"]):
        raise ProviderError("GitHub repository access is unavailable.")
    now = int(time.time())
    signer = jwt.encode({"iat": now - 60, "exp": now + 540, "iss": cfg["app_id"]},
                        cfg["private_key"].replace("\\n", "\n"), algorithm="RS256")
    permissions = {"contents": "write" if write else "read"}
    if write:
        permissions["pull_requests"] = "write"
    raw = api("github", "POST", f"/app/installations/{int(installation_id)}/access_tokens", signer, json={
        "repository_ids": [int(repo_id)], "permissions": permissions,
    })
    return raw["token"]


def create_private(provider, name, workspace, token):
    if not config(provider).get("write") or not SLUG.fullmatch(name):
        raise ProviderError("Enter a valid repository name and enable provider writes.")
    if provider == "github":
        raw = api(provider, "POST", "/user/repos", token, json={"name": name, "private": True, "auto_init": True})
        return repository_key(provider, raw["full_name"])
    if provider == "gitlab":
        raw = api(provider, "POST", "/projects", token, json={
            "name": name, "path": name, "visibility": "private", "initialize_with_readme": True,
        })
        return repository_key(provider, raw["path_with_namespace"])
    key = repository_key(provider, f"{workspace}/{name}")
    raw = api(provider, "POST", repo_path(provider, key), token, json={"scm": "git", "is_private": True})
    return repository_key(provider, raw["full_name"])


def base_head(provider, token, info):
    branch = info["branch"]
    if not branch:
        raise ProviderError("Add a first commit in your provider before proposing Trellum setup.")
    path = repo_path(provider, info["key"])
    branch_ref = quote(branch, safe="")
    if provider == "github":
        raw = api(provider, "GET", path + "/branches/" + branch_ref, token)
        return raw["commit"]["sha"]
    if provider == "gitlab":
        raw = api(provider, "GET", path + "/repository/branches/" + branch_ref, token)
        return raw["commit"]["id"]
    raw = api(provider, "GET", path + "/refs/branches/" + branch_ref, token)
    return raw["target"]["hash"]


def manifest_exists(provider, token, key, head, manifest):
    path = repo_path(provider, key)
    if provider == "github":
        path += "/contents/" + quote(manifest, safe="/")
        params = {"ref": head}
    elif provider == "gitlab":
        path += "/repository/files/" + quote(manifest, safe="")
        params = {"ref": head}
    else:
        path += f"/src/{quote(head, safe='')}/{quote(manifest, safe='/')}"
        params = {}
    return api(provider, "GET", path, token, exists=True, params=params) is not None


def manifest_content(reports_path):
    basename = posixpath.basename(reports_path)
    return MANIFEST if basename == "reports" else MANIFEST + f"reports_path: {json.dumps(basename)}\n"


def propose_manifest(provider, token, info, base, branch):
    manifest = info["manifest"]
    content = manifest_content(info["reports_path"])
    path = repo_path(provider, info["key"])
    target = info["branch"]
    if provider == "github":
        api(provider, "POST", path + "/git/refs", token, json={"ref": "refs/heads/" + branch, "sha": base})
        api(provider, "PUT", path + "/contents/" + quote(manifest, safe="/"), token, json={
            "branch": branch, "message": DRAFT_TITLE, "content": base64.b64encode(content.encode()).decode(),
        })
        result = api(provider, "POST", path + "/pulls", token, json={"title": DRAFT_TITLE, "head": branch, "base": target})
        return f"https://github.com/{info['key']}/pull/{int(result['number'])}"
    if provider == "gitlab":
        api(provider, "POST", path + "/repository/commits", token, json={
            "branch": branch, "start_sha": base, "commit_message": DRAFT_TITLE,
            "actions": [{"action": "create", "file_path": manifest, "content": content}],
        })
        result = api(provider, "POST", path + "/merge_requests", token, json={
            "title": DRAFT_TITLE, "source_branch": branch, "target_branch": target,
        })
        return f"https://gitlab.com/{info['key']}/-/merge_requests/{int(result['iid'])}"
    api(provider, "POST", path + "/src", token, data={
        "branch": branch, "parents": base, "message": DRAFT_TITLE,
    }, empty=True, files={"/" + manifest: ("trellum.yaml", content, "text/yaml")})
    result = api(provider, "POST", path + "/pullrequests", token, json={
        "title": DRAFT_TITLE, "source": {"branch": {"name": branch}},
        "destination": {"branch": {"name": target}},
    })
    return f"https://bitbucket.org/{info['key']}/pull-requests/{int(result['id'])}"
