"""Opt-in bounded synthetic provider qualification, never a default live run.

See docs/customer/portal/assistant-evaluation.md for configuration, finite
limits, authorization and interpretation. Fixed numeric slots prevent secret
configuration values becoming pytest node IDs. Configuration is read only when
executing an opted-in test, never at import or collection.
"""
import json

import pytest

from apps.assistant.tests.qualification_config import (
    MAX_CASES,
    PROVIDER_AUTH_CASES,
    ConfigurationError,
    build_config as _build_config,
    load_campaign,
)
from apps.assistant.tests.qualification_fixtures import built, qualification_box  # noqa: F401


@pytest.fixture(scope="module")
def campaign():
    try:
        selected = load_campaign()
    except ConfigurationError:
        pytest.fail("Invalid explicit qualification configuration; see assistant-evaluation.md.", pytrace=False)
    if selected is None:
        pytest.skip("unverified: synthetic live qualification requires ASSISTANT_RUN_LIVE_TESTS=1")
    return selected


@pytest.mark.parametrize("pair", PROVIDER_AUTH_CASES, ids=[":".join(p) for p in PROVIDER_AUTH_CASES])
def test_live_provider_configuration(campaign, pair):
    cases, _ = campaign
    if not any((c.values["provider"], c.values["auth_mode"]) == pair for c in cases):
        pytest.skip("unverified: no explicitly selected configuration for this provider/auth pair")
    # This checks selection only. It is not a capability pass.


@pytest.mark.parametrize("slot", range(MAX_CASES), ids=[f"case-{i + 1:02}" for i in range(MAX_CASES)])
def test_live_provider_qualification(campaign, slot, request, record_property):
    cases, workload = campaign
    if slot >= len(cases):
        pytest.skip("unverified: qualification slot not configured")
    # Delay even synthetic DB fixtures and production imports until after
    # opt-in and validation of the complete campaign.
    from django.test import override_settings
    from apps.assistant.system_prompt import build_system_prompt
    from apps.assistant.tests.qualification_journey import run_qualification
    box = request.getfixturevalue("qualification_box")
    with override_settings(ASSISTANT_WORKLOAD_IDENTITY_ORGS=workload):
        result = run_qualification(_build_config(cases[slot].values), box, build_system_prompt(box))
    record_property("qualification", json.dumps(result, sort_keys=True))
    failed = [key for key, outcome in result["checks"].items() if outcome != "passed"]
    if failed:
        pytest.fail("Qualification failed or unverified: " + ", ".join(failed), pytrace=False)
