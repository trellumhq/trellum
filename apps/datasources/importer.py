"""Import a legacy ``data-sources/config.yaml`` into DataSource rows.

Secrets were never in that file (it referenced env prefixes / Secrets
Manager), so credentialed sources import as not-configured and an admin
enters user/password in the portal UI afterwards.
"""
from __future__ import annotations

import yaml

from apps.datasources.models import (
    BETA_CONFIG_KEYS, BETA_TYPES, CONFIG_KEYS, FIREBASE_ID_FIELDS, RESTRICTED_CREDENTIAL_TYPES,
    DataSource, beta_declared_config, beta_resource, credential_binding_mismatch, firebase_declared_ids,
)
from apps.datasources.source_mutations import source_binding_mutation


def import_yaml(studio, yaml_path, updated_by=None) -> tuple[list[str], list[str]]:
    """Returns (imported_names, needs_credentials_names)."""
    with open(yaml_path, encoding="utf-8") as fh:
        raw = yaml.safe_load(fh) or {}

    imported: list[str] = []
    needs_creds: list[str] = []
    for name, entry in (raw.get("sources") or {}).items():
        entry = dict(entry or {})
        ds_type = entry.pop("type", "file")
        description = entry.pop("description", "")
        entry.pop("credentials", None)  # env-prefix refs, meaningless now
        entry.pop("local_env", None)
        entry.pop("secret", None)
        entry.pop("name", None)
        if ds_type == "firebase_analytics":
            config = firebase_declared_ids(entry)
        elif ds_type in BETA_TYPES:
            config = beta_declared_config(ds_type, entry)
        else:
            config = {k: v for k, v in entry.items()
                      if k in CONFIG_KEYS and k not in BETA_CONFIG_KEYS and k not in FIREBASE_ID_FIELDS}
        defaults = {
            "type": ds_type,
            "description": description,
            "config": config,
            "updated_by": updated_by,
        }
        with source_binding_mutation(org_id=studio.org_id, name=name):
            previous = DataSource.objects.filter(studio=studio, name=name).values("type", "config").first()
            if previous and previous["type"] != ds_type and RESTRICTED_CREDENTIAL_TYPES.intersection((previous["type"], ds_type)):
                defaults.update(credentials=None, last_check_at=None, last_check_ok=None, last_check_error="")
            if previous and previous["type"] == ds_type and ds_type in BETA_TYPES:
                previous_config = previous["config"] or {}
                if beta_resource(ds_type, previous_config) != beta_resource(ds_type, config):
                    defaults.update(last_check_at=None, last_check_ok=None, last_check_error="")
                if "credential_binding" in previous_config:
                    config["credential_binding"] = previous_config["credential_binding"]
            ds, _ = DataSource.objects.update_or_create(studio=studio, name=name, defaults=defaults)
        imported.append(name)
        if not ds.is_configured or (ds_type in BETA_TYPES and credential_binding_mismatch(None, ds)):
            needs_creds.append(name)
    return imported, needs_creds
