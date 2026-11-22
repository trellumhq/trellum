"""No optional SDK, Django database or real execution required."""
import asyncio
from dataclasses import FrozenInstanceError, replace
from datetime import datetime, timedelta, timezone
import hashlib
from uuid import uuid4

import pytest

from apps.runner.analysis_backend import (
    AnalysisError, AnalysisRequest, Assessment, Code, ConformanceEvidence, Control,
    ControlEvidence, Identity, InputFile, Limits, Operation, OutputFile, Profile, digest,
)
from apps.runner.analysis_opensandbox import BackendConfig, OpenSandboxAttempt
from trellum import __version__

NOW = datetime(2026, 11, 15, tzinfo=timezone.utc)
ENDPOINT = "https://sandbox.test"
IMAGE = "registry.test/analysis@sha256:" + "a" * 64


def profile(**changes):
    return replace(Profile("analysis-v1", "worker-v1", "4ae99691", IMAGE, __version__,
                           "runsc", "isolated-worker-deny-all", "b" * 64, digest(ENDPOINT)), **changes)


def request(p=None, **changes):
    p = p or profile()
    data = b"print('analysis source is DATA')"
    files = (InputFile("analysis.py", hashlib.sha256(data).hexdigest(), data),)
    return replace(AnalysisRequest(Identity(uuid4(), uuid4(), 1), uuid4(),
                                   digest([(f.path, f.sha256, len(f.data)) for f in files]),
                                   p.image, p.profile_id, Operation.PYTHON, files,
                                   (OutputFile("result.json", "application/json"),)), **changes)


def evidence(p):
    # Synthetic contract fixture only. This is not deployment attestation.
    return ConformanceEvidence(p.sha256, "c" * 64, NOW - timedelta(minutes=1), NOW + timedelta(hours=1),
                               tuple(ControlEvidence(c, Assessment.PROVEN, "d" * 64) for c in Control))


class FixtureAuthority:
    """Test-only trusted boundary, never shipped as an activation authority."""
    def __init__(self, value):
        self.value = value

    def resolve(self, p):
        return self.value


async def discard(receipt):
    pass


def attempt(p=None, *, authority=None, config=True, **kwargs):
    p = p or profile()
    return OpenSandboxAttempt(request(p), BackendConfig(p, ENDPOINT, "test-backend-secret") if config else None,
                              persist=discard, conformance=authority, deadline=NOW + timedelta(minutes=2),
                              clock=lambda: NOW, **kwargs)


def test_default_unavailable_does_not_import_optional_sdk(monkeypatch):
    def forbidden(*args):
        pytest.fail("No SDK discovery needed without conformance")
    monkeypatch.setattr("apps.runner.analysis_opensandbox.importlib.metadata.version", forbidden)
    for a in (attempt(), attempt(config=False)):
        assert asyncio.run(a.availability()) is Code.UNAVAILABLE
        with pytest.raises(AnalysisError, match="analysis_unavailable"):
            asyncio.run(a.prepare())
        assert a.receipt is None


@pytest.mark.parametrize("changes", [{"runtime": "runc"}, {"runtime": "gvisor"}, {"runtime": "vm-user-name"},
                                       {"network": "host"}, {"network": "egress-sidecar"},
                                       {"trellum_version": "0.0.0"}])
def test_runtime_network_and_package_fail_closed(changes):
    p = profile(**changes)
    a = attempt(p, authority=FixtureAuthority(evidence(p)))
    assert asyncio.run(a.availability()) is Code.UNAVAILABLE


@pytest.mark.parametrize("control", list(Control))
def test_each_unverified_control_rejects_start(control):
    p = profile()
    e = evidence(p)
    e = replace(e, controls=tuple(replace(c, assessment=Assessment.UNVERIFIED) if c.control == control else c for c in e.controls))
    a = attempt(p, authority=FixtureAuthority(e))
    with pytest.raises(AnalysisError, match="analysis_unavailable"):
        asyncio.run(a.prepare())


def test_no_verified_flag_or_stale_conformance_bypass():
    p = profile()
    for e in (replace(evidence(p), profile_sha256="e"*64),
              replace(evidence(p), expires_at=NOW), replace(evidence(p), controls=())):
        with pytest.raises(AnalysisError, match="analysis_unavailable"):
            asyncio.run(attempt(p, authority=FixtureAuthority(e)).prepare())
    with pytest.raises(TypeError):
        Profile(**{**p.__dict__, "verified": True})


def test_missing_or_wrong_sdk_safe(monkeypatch):
    p = profile()
    monkeypatch.setattr("apps.runner.analysis_opensandbox.importlib.metadata.version", lambda _: "0.1.0")
    a = attempt(p, authority=FixtureAuthority(evidence(p)))
    assert asyncio.run(a.availability()) is Code.UNAVAILABLE
    with pytest.raises(AnalysisError, match="analysis_unavailable"):
        asyncio.run(a.prepare())
    from importlib.metadata import PackageNotFoundError
    def missing(_):
        raise PackageNotFoundError("opensandbox")
    monkeypatch.setattr("apps.runner.analysis_opensandbox.importlib.metadata.version", missing)
    assert asyncio.run(a.availability()) is Code.UNAVAILABLE
    with pytest.raises(AnalysisError, match="analysis_unavailable"):
        asyncio.run(a.prepare())


def test_identity_and_content_are_immutable_and_bound():
    r = request()
    with pytest.raises(FrozenInstanceError):
        r.identity.fence = 2
    with pytest.raises(FrozenInstanceError):
        r.files[0].data = b"changed"
    with pytest.raises(AnalysisError):
        replace(r.files[0], data=b"changed")
    for changed in (replace(r, identity=replace(r.identity, fence=2)),
                    replace(r, input_revision=uuid4()), replace(r, operation=Operation.TRELLUM_BUILD),
                    replace(r, outputs=(OutputFile("other.txt", "text/plain"),))):
        assert changed.sha256 != r.sha256
    assert "analysis source" not in repr(r)


@pytest.mark.parametrize("url", ["http://sandbox.test", "https://user:password@sandbox.test", "https://sandbox.test/path",
                                  "https://sandbox.test?next=x", "https://sandbox.test#fragment"])
def test_configuration_cannot_redirect_credentials(url):
    with pytest.raises(AnalysisError):
        BackendConfig(profile(), url, "secret")
    assert "secret" not in repr(BackendConfig(profile(), ENDPOINT, "secret"))


@pytest.mark.parametrize("changes", [{"call_seconds": float("inf")}, {"total_seconds": float("nan")},
                                      {"files": 10000}, {"depth": 999}, {"file_bytes": -1}])
def test_operator_budgets_have_hard_ceilings(changes):
    with pytest.raises(AnalysisError):
        Limits(**changes)
