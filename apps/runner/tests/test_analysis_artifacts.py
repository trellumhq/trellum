import asyncio
from dataclasses import replace
import hashlib

import pytest

from apps.runner.analysis_artifacts import QuarantineBuilder, relative_path, validate_request
from apps.runner.analysis_backend import AnalysisError, Limits, OutputFile, Receipt, digest
from .test_analysis_backend import NOW, profile, request


@pytest.mark.parametrize("path", ["/etc/passwd", "C:/secret", "../secret", "a/../secret", "a//b", "a/./b", "a/", "a\\b", "a\0b",
                                   ".git/config", "a/.GIT/config", ".env", "a/.env.local", ".ssh/id_ed25519", "credentials.json",
                                   "keys/server.pem", "a/secrets.json", "a\nb", " a", "a ", "café.txt", "a%2fb", "//a"])
def test_reject_paths_and_credential_files(path):
    with pytest.raises(AnalysisError):
        relative_path(path, Limits())


def test_input_manifest_rejects_aliases_and_honors_byte_depth_count_bounds():
    r = request()
    assert relative_path("snapshots/sales-2026.csv", Limits()) == "snapshots/sales-2026.csv"
    f = r.files[0]
    for files in ((f, f), (f, replace(f, path="ANALYSIS.py")), (f, replace(f, path="analysis.py/child"))):
        changed = replace(r, files=files, content_hash=digest([(v.path,v.sha256,len(v.data)) for v in files]))
        with pytest.raises(AnalysisError):
            validate_request(changed, Limits())
    with pytest.raises(AnalysisError, match="analysis_limit"):
        validate_request(r, Limits(file_bytes=2))
    with pytest.raises(AnalysisError, match="analysis_limit"):
        relative_path("a/b/c", Limits(depth=2))
    changed = replace(r, outputs=(OutputFile("generated.html", "text/html"),))
    with pytest.raises(AnalysisError):
        validate_request(changed, Limits())


def builder(outputs, limits=Limits()):
    r, p = request(), profile()
    receipt = Receipt(r.identity, r.sha256, r.input_revision, r.content_hash, "opensandbox", p.deployment_id,
                      p.sha256, "c"*64, NOW.replace(year=2027), NOW, sandbox_id="sbx-1")
    return QuarantineBuilder(receipt, outputs, limits)


async def chunks(*parts):
    for part in parts:
        yield part


def test_quarantine_hashes_exact_bytes_without_any_host_file_access(monkeypatch):
    def forbidden(*args, **kwargs):
        pytest.fail("Remote output must never become a local filesystem path")
    monkeypatch.setattr("builtins.open", forbidden)
    monkeypatch.setattr("os.open", forbidden)
    spec = OutputFile("data/result.json", "application/json")
    b = builder((spec,))
    asyncio.run(b.add(spec, chunks(b'{"x":', b'1}')))
    q = b.finish()
    assert q.artifacts[0].data == b'{"x":1}'
    assert q.artifacts[0].sha256 == hashlib.sha256(b'{"x":1}').hexdigest()
    assert q.sha256 and not hasattr(q, "committable")
    assert '"x"' not in repr(q)
    with pytest.raises(AnalysisError):
        b.finish()


@pytest.mark.parametrize("parts,limits", [((b"123",b"456"), Limits(file_bytes=5)),
                                         ((b"12345",), Limits(file_bytes=5,total_bytes=5)),
                                         ((b"\xff",), Limits()), ((b"a\0b",), Limits())])
def test_failed_or_oversized_quarantine_cannot_be_released(parts, limits):
    specs = (OutputFile("first.txt", "text/plain"), OutputFile("second.txt", "text/plain"))
    b = builder(specs, limits)
    async def collect():
        await b.add(specs[0], chunks(b"1"))
        await b.add(specs[1], chunks(*parts))
    with pytest.raises(AnalysisError):
        asyncio.run(collect())
    with pytest.raises(AnalysisError):
        b.finish()


def test_unsupported_generated_code_and_mismatched_types_rejected():
    for spec in (OutputFile("generated.py", "text/plain"), OutputFile("archive.zip", "application/zip"),
                 OutputFile("image.png", "text/plain")):
        with pytest.raises(AnalysisError):
            builder((spec,))
    spec = OutputFile("image.png", "image/png")
    b = builder((spec,))
    with pytest.raises(AnalysisError):
        asyncio.run(b.add(spec, chunks(b"not a png")))


@pytest.mark.parametrize('change', ['directory', 'traversal', 'case', 'sibling', 'yaml_slug', 'yaml_alias', 'output'])
def test_preserved_layout_contract_refuses_ambiguous_inputs(change):
    from apps.runner.analysis_backend import InputFile, Operation
    data = {'reports/fresh/report.yaml': b'slug: fresh\n', 'reports/fresh/generator.py': b'pass'}
    directory = 'reports/fresh'
    outputs = (OutputFile('result.json', 'application/json'),)
    if change == 'directory': directory = 'reports/other'
    if change == 'traversal': directory = 'reports/../fresh'
    if change == 'case': data['reports/fresh/GENERATOR.py'] = b'pass'
    if change == 'sibling': data['reports/other/helper.py'] = b'pass'
    if change == 'yaml_slug': data['reports/fresh/report.yaml'] = b'slug: other\n'
    if change == 'yaml_alias': data['reports/fresh/report.yaml'] = b'slug: &s fresh\nname: *s\n'
    if change == 'output': outputs = (OutputFile('other.json', 'application/json'),)
    files = tuple(InputFile(p, hashlib.sha256(v).hexdigest(), v) for p,v in sorted(data.items()))
    r = request(operation=Operation.TRELLUM_BUILD_LAYOUT_V1, files=files,
                content_hash=digest([(f.path, f.sha256, len(f.data)) for f in files]),
                report_directory=directory, outputs=outputs)
    with pytest.raises(AnalysisError):
        validate_request(r, Limits())
