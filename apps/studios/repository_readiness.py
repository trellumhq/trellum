"""Persisted verification of a studio's repository-backed authoring target."""

from apps.studios.models import StudioRepo

INITIALIZED = frozenset({"manifest", "legacy"})


def repo_is_ready(repo: StudioRepo | None) -> bool:
    return bool(
        repo and repo.repo_url
        and repo.initialization_state in INITIALIZED
        and repo.verified_sha and repo.verified_sha == repo.last_synced_sha
        and repo.verified_generation == repo.configuration_generation
    )


def repository_ready(studio) -> bool:
    """Check once per studio. Callers can join Studio.repo with select_related."""
    try:
        repo = studio.repo
    except StudioRepo.DoesNotExist:
        return False
    return repo_is_ready(repo)
