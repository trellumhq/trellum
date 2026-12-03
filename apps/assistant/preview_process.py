"""Fixed, isolated installed-package renderer. No report paths enter here."""
from __future__ import annotations

import ast
from dataclasses import dataclass
import hashlib
from importlib.metadata import PathDistribution
import itertools
import json
import os
from pathlib import Path
import selectors
import signal
import subprocess
import sys
import sysconfig
import threading
import time

MAX_INPUT = 8 * 1024 * 1024
MAX_OUTPUT = 16 * 1024 * 1024
MAX_DOCUMENT_INPUT = 4 * 1024 * 1024
MAX_DOCUMENT_OUTPUT = 8 * 1024 * 1024
MAX_STDERR = 16 * 1024
TIMEOUT = 25
PROFILE = 'native-private-1:bwrap-v2:protocol-1'
PREFIX = Path('/opt/trellum-preview')


class PreviewUnavailable(ValueError):
    pass


class InstallationMissing(PreviewUnavailable):
    pass


class InstallationIncompatible(PreviewUnavailable):
    pass


class NamespaceCreationDenied(PreviewUnavailable):
    """Fixed launcher diagnostic; does not identify the denying host policy."""


@dataclass(frozen=True)
class Installation:
    prefix: Path
    fingerprint: str
    scripts: tuple[str, ...]
    document_scripts: tuple[str, ...] = ()


@dataclass
class Supervision:
    """Conservative stop evidence shared with the durable reservation owner."""
    may_be_running: bool = False


def installation():
    """Resolve the immutable image-owned installation, never import search.

    Editable/source checkouts are intentionally unavailable. Upgrades invalidate
    every prepared document, even when the human-readable version is unchanged.
    No caller or Django setting selects this path or the executable.
    """
    site = PREFIX / 'lib/python3.12/site-packages'
    if not (PREFIX / 'pyvenv.cfg').is_file():
        raise InstallationMissing('The trusted preview installation is missing.')
    try:
        # The shipped profile is immutable to every runtime role.
        for index, path in enumerate(itertools.chain((PREFIX,), PREFIX.rglob('*'))):
            if index >= 30000:
                raise InstallationIncompatible('The trusted preview installation is incompatible.')
            if path.is_symlink():
                raise InstallationIncompatible('The trusted preview installation is incompatible.')
            stat = path.stat()
            if stat.st_uid != 0 or stat.st_mode & 0o222:
                raise InstallationIncompatible('The trusted preview installation is incompatible.')
        from trellum_portal import __version__
        metadata = list(site.glob('trellum-*.dist-info'))
        if len(metadata) != 1 or PathDistribution(metadata[0]).version != __version__:
            raise InstallationIncompatible('The trusted preview package version is incompatible.')
        tree = ast.parse((site / 'trellum/__init__.py').read_text())
        versions = [node.value.value for node in tree.body if isinstance(node, ast.Assign)
                    and any(isinstance(target, ast.Name) and target.id == '__version__' for target in node.targets)
                    and isinstance(node.value, ast.Constant)]
        if versions != [__version__]:
            raise InstallationIncompatible('The trusted preview package version is incompatible.')
        if any(site.glob('*.pth')) or any(site.glob('*.egg-link')):
            raise InstallationIncompatible('The trusted preview installation is incompatible.')
        return _installation(PREFIX, site)
    except (OSError, SyntaxError, ValueError):
        raise InstallationIncompatible('The trusted preview installation is incompatible.') from None


def _installation(prefix, site):
    """Inspect the fixed installation; separate helper permits temporary test wheels."""
    package = site / 'trellum'
    if (prefix == Path(sys.base_prefix).resolve() or not site.is_relative_to(prefix)
            or package.is_symlink() or not (package / 'preview/worker.py').is_file()
            or not (prefix / 'bin/python').is_file()):
        raise InstallationIncompatible('The trusted preview package is incompatible.')
    digest = hashlib.sha256((PROFILE + sys.version).encode())
    for path in (prefix / 'bin/python', prefix / 'pyvenv.cfg', prefix / 'lib/libpython3.12.so.1.0'):
        if path.is_file():
            digest.update(path.name.encode())
            digest.update(hashlib.sha256(path.read_bytes()).digest())
    entries = list(package.rglob('*'))
    if any(p.is_symlink() for p in entries):
        raise InstallationIncompatible('The trusted preview package is incompatible.')
    paths = sorted(p for p in entries if p.is_file() and '__pycache__' not in p.parts
                   and p.suffix not in {'.pyc', '.pyo'})
    if len(paths) > 10000 or sum(p.stat().st_size for p in paths) > 512 * 1024 * 1024:
        raise InstallationIncompatible('The trusted preview package is incompatible.')
    for path in paths:
        if path.is_symlink() or not path.resolve().is_relative_to(package):
            raise InstallationIncompatible('The trusted preview package is incompatible.')
        digest.update(str(path.relative_to(site)).encode())
        digest.update(hashlib.sha256(path.read_bytes()).digest())
    # Installed dependency identity participates in invalidation too. The fixed
    # process uses this read-only venv; no PYTHONPATH or user site is inherited.
    for path in sorted(site.glob('*.dist-info/RECORD')):
        digest.update(path.parent.name.encode())
        digest.update(hashlib.sha256(path.read_bytes()).digest())
    import re
    hash_re = re.compile(r"^'sha256-[A-Za-z0-9+/]{43}='$")
    try:
        scripts = json.loads((package / 'preview/script-hashes.json').read_bytes())
        if (type(scripts) is not list or not 1 <= len(scripts) <= 64
                or any(type(s) is not str or not hash_re.fullmatch(s) for s in scripts)):
            raise ValueError('Manifest')
        doc_path = package / 'preview/analysis-script-hashes.json'
        doc_scripts = ()
        if doc_path.is_file():
            raw_doc = json.loads(doc_path.read_bytes())
            if (type(raw_doc) is not list or not 1 <= len(raw_doc) <= 64
                    or any(type(s) is not str or not hash_re.fullmatch(s) for s in raw_doc)):
                raise ValueError('Analysis manifest')
            doc_scripts = tuple(raw_doc)
    except (OSError, ValueError):
        raise InstallationIncompatible('The trusted preview package is incompatible.') from None
    return Installation(prefix, digest.hexdigest(), tuple(scripts), doc_scripts)


def _command(installed):
    # Namespace setup counts the operator UID's other host threads. The fixed
    # entrypoint lowers NPROC to 16 inside the namespace before reading input.
    return ['/usr/bin/prlimit', '--as=1610612736', '--cpu=20', '--nproc=4096',
            '--nofile=64', '--fsize=0', '--core=0', '--', '/usr/bin/bwrap',
            '--unshare-all', '--die-with-parent', '--cap-drop', 'ALL',
            '--symlink', 'usr/lib', '/lib',
            '--ro-bind', '/usr/lib/' + sysconfig.get_config_var('MULTIARCH'),
                         '/usr/lib/' + sysconfig.get_config_var('MULTIARCH'),
            *(['--ro-bind', '/usr/lib64', '/usr/lib64', '--symlink', 'usr/lib64', '/lib64']
              if Path('/usr/lib64').exists() else []),
            '--ro-bind', sys._base_executable, sys._base_executable,
            '--ro-bind', sysconfig.get_path('stdlib'), sysconfig.get_path('stdlib'),
            # Hide the portal's installed dependencies under the base stdlib.
            *(['--tmpfs', sysconfig.get_path('stdlib') + '/site-packages']
              if Path(sysconfig.get_path('stdlib'), 'site-packages').exists() else []),
            '--ro-bind', str(installed.prefix), '/runtime',
            '--proc', '/proc', '--dev', '/dev', '--tmpfs', '/tmp', '--chdir', '/tmp',
            '--clearenv', '--setenv', 'PATH', '/usr/bin', '--setenv', 'LC_ALL', 'C.UTF-8',
            '--setenv', 'OPENBLAS_NUM_THREADS', '1', '--setenv', 'OMP_NUM_THREADS', '1',
            '/runtime/bin/python', '-I', '-B', '-m', 'trellum.preview.worker']


def render(payload, installed, *, alive, supervision=None, max_input=MAX_INPUT, max_output=MAX_OUTPUT):
    """Bound all pipes while checking cancellation; kill and reap before return.

    The process group and private PID namespace die together. Capacity belongs
    to the caller until this finally block has reaped the supervisor, regardless
    of lease expiry, permission loss or erasure. stderr is never disclosed.
    """
    effective_input = min(int(max_input), MAX_INPUT)
    effective_output = min(int(max_output), MAX_OUTPUT)
    if type(payload) is not bytes or len(payload) > effective_input:
        raise PreviewUnavailable('The preview input exceeds its limit.')
    supervision = supervision if supervision is not None else Supervision()
    termination_lock = threading.Lock()
    def terminate():
        with termination_lock:
            # A watchdog may already have reaped this exact supervisor. Do not
            # signal its numeric process group again after possible PID reuse.
            if process.returncode is None:
                try:
                    os.killpg(process.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                process.wait()
            supervision.may_be_running = False
    # Independently enforce wall time even if a current-policy DB read stalls.
    watchdog = threading.Timer(TIMEOUT, terminate)
    watchdog.daemon = True
    out, err, position = bytearray(), bytearray(), 0
    command = _command(installed)
    supervision.may_be_running = True
    try:
        process = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.PIPE, env={}, cwd='/', start_new_session=True, close_fds=True)
    except (FileNotFoundError, PermissionError, BlockingIOError):
        # CPython reports a failed local fork/exec only after reaping any failed
        # exec child. Only known launch failures release capacity here; other
        # constructor errors can be uncertain and retain the reservation.
        supervision.may_be_running = False
        raise PreviewUnavailable('The trusted preview renderer is unavailable.') from None
    try:
        watchdog.start()
        deadline, check_at = time.monotonic() + TIMEOUT, 0
        with selectors.DefaultSelector() as selector:
            for pipe, event in ((process.stdin, selectors.EVENT_WRITE),
                                (process.stdout, selectors.EVENT_READ), (process.stderr, selectors.EVENT_READ)):
                os.set_blocking(pipe.fileno(), False)
                selector.register(pipe, event)
            while selector.get_map():
                now = time.monotonic()
                if now >= deadline:
                    raise PreviewUnavailable('Preview preparation exceeded its time limit.')
                if now >= check_at:
                    if not alive():
                        raise PreviewUnavailable('Preview preparation was cancelled.')
                    check_at = now + .25
                for key, event in selector.select(min(.1, deadline - now)):
                    pipe = key.fileobj
                    if event == selectors.EVENT_WRITE:
                        try:
                            position += os.write(pipe.fileno(), payload[position:position + 65536])
                        except BrokenPipeError:
                            position = len(payload)
                        if position == len(payload):
                            selector.unregister(pipe)
                            pipe.close()
                    else:
                        data = os.read(pipe.fileno(), 65536)
                        if not data:
                            selector.unregister(pipe)
                            continue
                        target, limit = (out, effective_output) if pipe is process.stdout else (err, MAX_STDERR)
                        if len(target) + len(data) > limit:
                            raise PreviewUnavailable('Preview preparation exceeded its output limit.')
                        target.extend(data)
            try:
                os.waitid(os.P_PID, process.pid, os.WEXITED | os.WNOWAIT)
            except ChildProcessError:
                pass
            with termination_lock:
                if process.returncode is None:
                    try:
                        process.wait(timeout=max(.01, deadline - time.monotonic()))
                    except subprocess.TimeoutExpired:
                        pass
                if process.returncode is not None:
                    supervision.may_be_running = False
            if process.returncode is None:
                raise PreviewUnavailable('Preview preparation exceeded its time limit.')
            if process.returncode != 0:
                if err.startswith(b'bwrap: No permissions to create a new namespace,'):
                    raise NamespaceCreationDenied('The trusted preview renderer is unavailable.')
                raise PreviewUnavailable('The trusted preview renderer is unavailable.')
        result = json.loads(out)
        if type(result) is not dict or result.get('protocol') != 1:
            raise ValueError('Protocol')
        if 'error' in result:
            messages = {'unsupported-content': 'This report uses unsupported native preview content.',
                        'unsupported-version': 'This report needs a supported preview format.',
                        'invalid-preview': 'This report does not match the native preview format.',
                        'resource-limit': 'This report exceeds native preview limits.'}
            raise PreviewUnavailable(messages.get(result['error'], 'Preview preparation failed.'))
        if set(result) != {'protocol', 'title', 'html', 'runtime', 'source_url', 'licence', 'licence_text'}:
            raise ValueError('Protocol')
        if any(type(result[k]) is not str for k in ('title', 'html', 'runtime', 'source_url', 'licence', 'licence_text')):
            raise ValueError('Protocol')
        if len(result['title']) > 512 or len(result['runtime']) > 64 or len(result['source_url']) > 2048:
            raise ValueError('Protocol')
        if result['licence'] != 'AGPL-3.0-only' or len(result['licence_text']) > 50000:
            raise ValueError('Protocol')
        return result
    except (ValueError, OSError, subprocess.TimeoutExpired) as exc:
        if isinstance(exc, PreviewUnavailable):
            raise
        raise PreviewUnavailable('Preview preparation failed.') from None
    finally:
        watchdog.cancel()
        try:
            terminate()
        finally:
            if watchdog.ident is not None:
                watchdog.join(timeout=1)
            for pipe in (process.stdin, process.stdout, process.stderr):
                pipe.close()
