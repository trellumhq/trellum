"""Fixed readiness states and installation identity, without a process stub claiming readiness."""
import json

import pytest

from apps.assistant import preview_process as process, preview_readiness as readiness


def test_missing_fixed_installation_never_uses_portal_source(tmp_path, monkeypatch):
    monkeypatch.setattr(process, 'PREFIX', tmp_path / 'missing')
    assert readiness.check() == {'state': 'installation-missing'}


def test_writable_installation_is_incompatible(tmp_path, monkeypatch):
    (tmp_path / 'pyvenv.cfg').write_text('home = /usr/bin')
    monkeypatch.setattr(process, 'PREFIX', tmp_path)
    assert readiness.check() == {'state': 'installation-incompatible'}


def test_fixed_mounts_exclude_portal_and_user_trees():
    command = process._command(process.Installation(process.PREFIX, 'a' * 64, ()))
    assert command[-5:] == ['/runtime/bin/python', '-I', '-B', '-m', 'trellum.preview.worker']
    for forbidden in ('/usr', '/app', '/data', '/home', '/var/run/docker.sock'):
        assert forbidden not in command
    assert '--unshare-all' in command and '--clearenv' in command


def test_identity_ignores_bytecode_but_tracks_same_version_package_and_dependency_changes(tmp_path):
    site = tmp_path / 'site'
    package = site / 'trellum'
    (package / 'preview').mkdir(parents=True)
    (tmp_path / 'bin').mkdir()
    (tmp_path / 'bin/python').write_bytes(b'python')
    (package / 'preview/worker.py').write_text('# synthetic')
    (package / 'preview/script-hashes.json').write_text(json.dumps(["'sha256-" + 'a' * 43 + "='"]))
    metadata = site / 'dependency-1.dist-info'
    metadata.mkdir()
    record = metadata / 'RECORD'
    record.write_text('dependency.py,sha256=first,10')
    first = process._installation(tmp_path, site)
    (package / '__pycache__').mkdir()
    (package / '__pycache__/worker.pyc').write_bytes(b'cache')
    assert process._installation(tmp_path, site) == first
    record.write_text('dependency.py,sha256=second,10')
    second = process._installation(tmp_path, site)
    assert second.fingerprint != first.fingerprint
    (package / 'preview/worker.py').write_text('# changed')
    assert process._installation(tmp_path, site).fingerprint != second.fingerprint


def test_execution_failure_is_unavailable_and_sanitized(monkeypatch):
    installed = process.Installation(process.PREFIX, 'a' * 64, ())
    monkeypatch.setattr(process, 'installation', lambda: installed)
    def blocked(*args, **kwargs):
        raise process.PreviewUnavailable('SECRET raw process body')
    monkeypatch.setattr(process, 'render', blocked)
    result = readiness.check()
    assert result['state'] == 'profile-unavailable'
    assert 'SECRET' not in json.dumps(result)


def test_namespace_denial_reports_only_fixed_reason_and_still_fails(monkeypatch, capsys):
    installed = process.Installation(process.PREFIX, 'a' * 64, ())
    monkeypatch.setattr(process, 'installation', lambda: installed)
    def blocked(*args, **kwargs):
        raise process.NamespaceCreationDenied('SECRET raw process body')
    monkeypatch.setattr(process, 'render', blocked)
    assert readiness.main() == 1
    assert json.loads(capsys.readouterr().out) == {
        'state': 'profile-unavailable', 'reason': 'namespace-creation-denied',
        'fingerprint': installed.fingerprint, 'profile': process.PROFILE,
        'version': readiness.__version__,
    }


def test_cli_failure_is_bounded_sanitized_json(monkeypatch, capsys):
    def broken(**kwargs):
        raise OSError('/secret/config provider credentials')
    monkeypatch.setattr(readiness, 'check', broken)
    assert readiness.main() == 1
    assert json.loads(capsys.readouterr().out) == {'state': 'check-unavailable'}


def test_web_installation_inspection_never_executes_or_claims_readiness(monkeypatch, capsys):
    from django.core.management import call_command
    installed = process.Installation(process.PREFIX, 'a' * 64, ())
    monkeypatch.setattr(process, 'installation', lambda: installed)
    def forbidden(*args, **kwargs):
        pytest.fail('Installation inspection must not launch a renderer')
    monkeypatch.setattr(process, 'render', forbidden)
    assert readiness.main(installation_only=True) == 0
    result = json.loads(capsys.readouterr().out)
    assert result == {'state': 'installed', 'fingerprint': installed.fingerprint,
                      'profile': process.PROFILE, 'version': readiness.__version__}
    call_command('preview_readiness', installation_only=True)
    assert json.loads(capsys.readouterr().out) == result


def test_installed_metadata_and_package_version_must_match_portal(tmp_path, monkeypatch):
    import os
    from pathlib import Path
    from trellum_portal import __version__
    site = tmp_path / 'lib/python3.12/site-packages'
    package = site / 'trellum'
    (package / 'preview').mkdir(parents=True)
    (tmp_path / 'bin').mkdir()
    (tmp_path / 'bin/python').write_bytes(b'python')
    (tmp_path / 'pyvenv.cfg').write_text('synthetic noneditable venv')
    (package / '__init__.py').write_text(f'__version__ = {__version__!r}')
    (package / 'preview/worker.py').write_text('# synthetic installed worker')
    (package / 'preview/script-hashes.json').write_text(json.dumps(["'sha256-" + 'a' * 43 + "='"]))
    metadata = site / f'trellum-{__version__}.dist-info'
    metadata.mkdir()
    (metadata / 'METADATA').write_text(f'Name: trellum\nVersion: {__version__}\n')
    # Model image ownership/modes without chmod/chown of any shared resource.
    original = Path.stat
    def image_stat(path, *args, **kwargs):
        value = original(path, *args, **kwargs)
        if path.is_relative_to(tmp_path):
            fields = list(value)
            fields[0] &= ~0o222
            fields[4] = 0
            return os.stat_result(fields)
        return value
    monkeypatch.setattr(Path, 'stat', image_stat)
    monkeypatch.setattr(process, 'PREFIX', tmp_path)
    installed = process.installation()
    assert installed.prefix == tmp_path
    (package / '__init__.py').write_text('__version__ = "wrong-version"')
    with pytest.raises(process.InstallationIncompatible):
        process.installation()
    (package / '__init__.py').write_text(f'__version__ = {__version__!r}')
    (metadata / 'METADATA').write_text('Name: trellum\nVersion: 0.0.0\n')
    with pytest.raises(process.InstallationIncompatible):
        process.installation()
    (metadata / 'METADATA').write_text(f'Name: trellum\nVersion: {__version__}\n')
    (site / 'editable.pth').write_text('/caller/source')
    with pytest.raises(process.InstallationIncompatible):
        process.installation()


def test_installed_package_includes_analysis_document_scripts(tmp_path, monkeypatch):
    import os
    from pathlib import Path
    from trellum_portal import __version__
    site = tmp_path / 'lib/python3.12/site-packages'
    package = site / 'trellum'
    (package / 'preview').mkdir(parents=True)
    (tmp_path / 'bin').mkdir()
    (tmp_path / 'bin/python').write_bytes(b'python')
    (tmp_path / 'pyvenv.cfg').write_text('synthetic noneditable venv')
    (package / '__init__.py').write_text(f'__version__ = {__version__!r}')
    (package / 'preview/worker.py').write_text('# synthetic installed worker')
    (package / 'preview/script-hashes.json').write_text(json.dumps(["'sha256-" + 'a' * 43 + "='"]))
    analysis_hashes = json.loads((Path(__file__).resolve().parents[3] / 'trellum/preview/analysis-script-hashes.json').read_text())
    (package / 'preview/analysis-script-hashes.json').write_text(json.dumps(analysis_hashes))
    metadata = site / f'trellum-{__version__}.dist-info'
    metadata.mkdir()
    (metadata / 'METADATA').write_text(f'Name: trellum\nVersion: {__version__}\n')
    original = Path.stat
    def image_stat(path, *args, **kwargs):
        value = original(path, *args, **kwargs)
        if path.is_relative_to(tmp_path):
            fields = list(value)
            fields[0] &= ~0o222
            fields[4] = 0
            return os.stat_result(fields)
        return value
    monkeypatch.setattr(Path, 'stat', image_stat)
    monkeypatch.setattr(process, 'PREFIX', tmp_path)
    installed = process.installation()
    assert installed.document_scripts == tuple(sorted(set(analysis_hashes))) and len(installed.document_scripts) == 2


def test_docker_sibling_fallback_only_for_fixed_prefix_on_namespace_denial(tmp_path, monkeypatch):
    fixed = process.Installation(process.PREFIX, 'a' * 64, ())
    temp = process.Installation(tmp_path, 'b' * 64, ())
    assert not process._docker_sibling_available(temp)
    assert not process._docker_sibling_available(None)

    def denied(*args, **kwargs):
        raise process.NamespaceCreationDenied('The trusted preview renderer is unavailable.')

    monkeypatch.setattr(process, '_render_bwrap', denied)
    monkeypatch.setattr(process, '_docker_sibling_available', lambda inst: inst is fixed)
    sentinel = {
        'protocol': 1, 'title': 'Trusted preview readiness',
        'html': '<meta http-equiv="Content-Security-Policy" content="connect-src &#x27;none&#x27;">',
        'runtime': readiness.__version__, 'source_url': 'https://example.invalid',
        'licence': 'AGPL-3.0-only', 'licence_text': 'AGPL',
    }
    calls = []
    monkeypatch.setattr(process, '_render_docker', lambda *args, **kwargs: calls.append(args) or sentinel)
    assert process.render(b'{}', fixed, alive=lambda: True) == sentinel
    assert len(calls) == 1
    with pytest.raises(process.NamespaceCreationDenied):
        process.render(b'{}', temp, alive=lambda: True)

