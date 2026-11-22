# ruff: noqa: F401,F811
"""Targeted PostgreSQL cross-connection promotion/erase serialization."""
import threading
from unittest.mock import patch

import pytest
from django.db import close_old_connections, connections

from apps.assistant import native_activation as activation, publisher, work
from apps.assistant.tests.test_native_activation import (
    ready, native, make_review, backend, ctx, fast_renderer, installed_package, trusted_install,
    action_authority, source_context, succeeded_query, prepare,
)
from apps.reports.native_models import NativeReportArtifact
from apps.reports import quarantine

pytestmark = [pytest.mark.django_db(transaction=True), pytest.mark.heavy]


def admitted(ready):
    row = prepare(ready)
    publisher.run_once(row.pk, **ready[0])
    return activation.admit(row.pk, browser={'session': 'synthetic'}, **ready[0])


def threaded(function, outcomes):
    def run():
        close_old_connections()
        try:
            function()
            outcomes.append('done')
        except BaseException as exc:
            outcomes.append(exc)
        finally:
            connections.close_all()
    thread = threading.Thread(target=run)
    thread.start()
    return thread


def test_duplicate_finalizer_and_promotion_winning_private_erase(ready, monkeypatch):
    monkeypatch.setattr('apps.assistant.publication_operations.browser_current', lambda *a: None)
    op = admitted(ready)
    entered, release = threading.Event(), threading.Event()
    real = activation._audit
    def audit(row, ctx):
        if row.state == 'activated':
            entered.set()
            assert release.wait(10)
        return real(row, ctx)
    monkeypatch.setattr(activation, '_audit', audit)
    outcomes, erased = [], []
    promoter = threaded(lambda: activation.finalize(op.pk), outcomes)
    eraser = None
    try:
        assert entered.wait(10)
        # No incomplete report/artifact is visible before final audit commits.
        assert not NativeReportArtifact.objects.exists()
        from apps.reports.scan import sync_studio_registry
        with pytest.raises(quarantine.QuarantineBusy):
            sync_studio_registry(ready[0]['studio'])
        with pytest.raises(quarantine.QuarantineBusy):
            activation.finalize(op.pk)
        eraser = threaded(lambda: work.discard_work(ready[1], **ready[0]), erased)
    finally:
        release.set()
        promoter.join(15)
        if eraser:
            eraser.join(15)
    assert not promoter.is_alive() and eraser and not eraser.is_alive()
    assert outcomes == erased == ['done']
    assert NativeReportArtifact.objects.count() == 1
    assert not activation.Output.objects.exists()
    assert not activation.Operation.objects.exists()


def test_private_erase_winning_promotion_refuses(ready, monkeypatch):
    monkeypatch.setattr('apps.assistant.publication_operations.browser_current', lambda *a: None)
    op = admitted(ready)
    entered, release = threading.Event(), threading.Event()
    real = work._audit
    def audit(row, event, **kwargs):
        if event == 'discarded':
            entered.set()
            assert release.wait(10)
        return real(row, event, **kwargs)
    monkeypatch.setattr(work, '_audit', audit)
    outcomes = []
    eraser = threaded(lambda: work.discard_work(ready[1], **ready[0]), outcomes)
    try:
        assert entered.wait(10)
        with pytest.raises(activation.reviews.ReviewBusy):
            activation.finalize(op.pk)
    finally:
        release.set()
        eraser.join(15)
    assert not eraser.is_alive() and outcomes == ['done']
    assert not NativeReportArtifact.objects.exists()
    assert not activation.Output.objects.exists()


def test_cancel_losing_to_final_commit_cannot_erase_studio_output(ready, monkeypatch):
    monkeypatch.setattr('apps.assistant.publication_operations.browser_current', lambda *a: None)
    op = admitted(ready)
    entered, release = threading.Event(), threading.Event()
    real = activation._audit
    def audit(row, ctx):
        if row.state == 'activated':
            entered.set()
            assert release.wait(10)
        return real(row, ctx)
    monkeypatch.setattr(activation, '_audit', audit)
    outcomes, cancelled = [], []
    promoter = threaded(lambda: activation.finalize(op.pk), outcomes)
    stopper = None
    try:
        assert entered.wait(10)
        stopper = threaded(lambda: activation.cancel(op.output_id, **ready[0]), cancelled)
    finally:
        release.set()
        promoter.join(15)
        if stopper:
            stopper.join(15)
    assert not promoter.is_alive() and stopper and not stopper.is_alive()
    assert outcomes == cancelled == ['done']
    assert NativeReportArtifact.objects.count() == 1
    op.refresh_from_db()
    assert op.state == 'activated'


def test_committed_policy_revocation_precedes_final_authorization(ready, monkeypatch, assistant_config):
    from django.core.exceptions import PermissionDenied
    from apps.orgs.models import OrgAssistantConfig
    monkeypatch.setattr('apps.assistant.publication_operations.browser_current', lambda *a: None)
    op = admitted(ready)
    entered, release = threading.Event(), threading.Event()
    real = activation.validate
    def validate(*args, **kwargs):
        if kwargs.get('prepared') is not None:
            entered.set()
            assert release.wait(10)
        return real(*args, **kwargs)
    monkeypatch.setattr(activation, 'validate', validate)
    outcomes = []
    promoter = threaded(lambda: activation.finalize(op.pk), outcomes)
    try:
        assert entered.wait(10)
        OrgAssistantConfig.objects.filter(pk=assistant_config.pk).update(actions_enabled=False)
    finally:
        release.set()
        promoter.join(15)
    assert not promoter.is_alive() and len(outcomes) == 1
    assert isinstance(outcomes[0], (PermissionDenied, work.WorkError))
    activation.process_next()
    op.refresh_from_db()
    assert op.state == 'refused' and not NativeReportArtifact.objects.exists()
