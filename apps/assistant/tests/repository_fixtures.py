"""Persist the verification metadata expected from a completed repository sync."""

from apps.studios.models import StudioRepo


def ready_repo(studio, **configuration):
    repo, created = StudioRepo.objects.get_or_create(
        studio_id=studio.pk, defaults={"repo_url": "https://example.invalid/reports.git", **configuration},
    )
    if not created and configuration:
        for name, value in configuration.items():
            setattr(repo, name, value)
        repo.save(update_fields=configuration)
        repo.refresh_from_db()
    repo.last_synced_sha = repo.last_synced_sha or "a" * 40
    repo.verified_sha = repo.last_synced_sha
    repo.verified_generation = repo.configuration_generation
    repo.initialization_state = "legacy"
    repo.save(update_fields=[
        "last_synced_sha", "verified_sha", "verified_generation",
        "initialization_state",
    ])
    relation = StudioRepo._meta.get_field("studio").remote_field
    if relation.is_cached(studio):
        relation.delete_cached_value(studio)
    return repo
