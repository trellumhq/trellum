"""Container-per-run sandbox for tenant report code.

Report code (``reports/<slug>/generator.py``) is arbitrary Python authored
outside the portal's trust boundary. Running it as a subprocess of the worker —
same uid, same PID namespace, same view of the ``/data`` volume — means it can
read the worker's environment (``/proc/<pid>/environ`` → ``DATABASE_URL``, the
encryption key), every other studio's files, and reach the internal Postgres.

In ``docker`` mode each build instead runs in a throwaway sibling container:

    * non-root, read-only rootfs, all capabilities dropped, no-new-privileges
    * only that run's directories mounted (its sandbox copy rw, the studio
      project ro, its output dir rw) — never the git checkout, never another
      studio, never the docker socket
    * memory / cpu / pids limited
    * on a bridge network segregated from the compose-internal network, so
      stolen warehouse credentials cannot reach Postgres or the web tier

The worker holds the Docker socket; tenant code never does. ``SandboxProc`` is
a ``subprocess.Popen``-shaped facade so the Executor's monitor loop (poll,
send_signal, kill, the timeout ladder, peak-memory sampling) is unchanged.
"""
from __future__ import annotations

import logging
import shlex
import socket
import time
from pathlib import Path, PurePosixPath
from uuid import UUID

from django.conf import settings
from django.core.exceptions import ImproperlyConfigured

from apps.core.docs import docs_url

logger = logging.getLogger("trellum.sandbox")

#: Every sandbox container carries this label so orphans can be swept.
SANDBOX_LABEL = "trellum.sandbox"
RUN_ID_LABEL = "trellum.run-id"

#: A container that outlived the upgrade can still wear the old labels.
LEGACY_SANDBOX_LABEL = "bi.sandbox"
LEGACY_RUN_ID_LABEL = "bi.run-id"


def _sandbox_run_id(labels: dict) -> str | None:
    """Read a complete label pair, with agreement if both versions are present."""
    run_id = None
    for sandbox_label, run_label in (
        (SANDBOX_LABEL, RUN_ID_LABEL), (LEGACY_SANDBOX_LABEL, LEGACY_RUN_ID_LABEL),
    ):
        if sandbox_label not in labels and run_label not in labels:
            continue
        value = labels.get(run_label)
        if labels.get(sandbox_label) != "1" or not isinstance(value, str):
            return None
        try:
            if str(UUID(value)) != value or (run_id is not None and run_id != value):
                return None
        except ValueError:
            return None
        run_id = value
    return run_id


#: Minimum Docker Engine API for `volume-subpath` mounts (Engine 26 / 1.45).
_MIN_VOLUME_API = (1, 45)
_MIN_BIND_API = (1, 44)


class SandboxError(RuntimeError):
    """A sandbox could not be prepared or started. The message is written for
    an operator (what to mount / build / set), not for a tenant."""


#: The only two isolation modes. Anything else is a configuration error, not a
#: third behaviour.
SANDBOX_DOCKER = "docker"
SANDBOX_OFF = "off"
_SANDBOX_MODES = (SANDBOX_DOCKER, SANDBOX_OFF)


def sandbox_mode() -> str:
    """The configured isolation mode, normalised, failing closed.

    Every caller branches on ``== "docker"``, so an unrecognised value used to
    select the host-subprocess path silently: ``TRELLUM_SANDBOX=Docker``, ``=on``,
    ``=true`` or a trailing space all ran tenant code unsandboxed in the worker
    container, announced by nothing louder than a boot warning. That is the
    wrong direction for a typo to fail in — the whole point of the setting is
    that the unsafe mode must be chosen deliberately.

    Case and surrounding whitespace are forgiven because they carry no intent.
    Anything else raises, which surfaces as a failed boot on a runner, a failed
    run in the executor, and a red `report sandbox` check in doctor / /system.
    DEBUG stays lenient so a dev box with a stray value still runs.
    """
    raw = getattr(settings, "TRELLUM_SANDBOX", SANDBOX_OFF)
    mode = str(raw).strip().lower()
    if mode in _SANDBOX_MODES:
        return mode
    if settings.DEBUG:
        return SANDBOX_OFF
    raise ImproperlyConfigured(
        f"TRELLUM_SANDBOX={raw!r} is not a valid isolation mode. "
        f"Use 'docker' (production) or 'off' (development only — tenant report "
        f"code then runs unsandboxed in the worker container)."
    )


def _rel_to_data(path) -> str:
    """Path relative to DATA_DIR, as forward-slash POSIX (the sandbox is
    Linux). Raises if the path escapes DATA_DIR — a guard against ever
    mounting something outside the data volume."""
    data = Path(settings.DATA_DIR).resolve()
    rel = Path(path).resolve().relative_to(data)
    return rel.as_posix()


# ── the Popen-shaped facade ─────────────────────────────────────────────────
class SandboxProc:
    """Duck-types the slice of ``subprocess.Popen`` the Executor touches:
    ``pid``, ``poll()``, ``send_signal()``, ``kill()``. Adds ``oom_killed``,
    ``peak_rss_mb()`` and ``cleanup()`` which the Executor uses opportunistically
    via ``getattr``."""

    pid = None  # containers have no host pid; read_peak_rss_mb(None) is a no-op

    def __init__(self, container, run_id: str | None = None):
        self._c = container
        self.container_id = container.id
        self.run_id = str(run_id or "")
        self._exit: int | None = None
        self._oom = False
        self._inspection_unavailable = False
        self._termination_confirmed = False
        self._last_stats_at: float | None = None
        self._stats_interval_s: float = 10.0

    def poll(self) -> int | None:
        if self._exit is not None:
            return self._exit
        try:
            self._c.reload()
        except Exception as exc:  # noqa: BLE001 - Docker can be temporarily unavailable
            import docker.errors

            if isinstance(exc, docker.errors.NotFound):
                self._exit = 1
                logger.warning(
                    "Sandbox container is missing during inspection",
                    extra={
                        "run_id": self.run_id,
                        "container_id": self.container_id,
                        "reason": "container_missing",
                    },
                )
                return self._exit
            if not self._inspection_unavailable:
                logger.warning(
                    "Sandbox container inspection failed; will retry on the next poll",
                    extra={
                        "run_id": self.run_id,
                        "container_id": self.container_id,
                        "reason": "inspection_unavailable",
                        "error_type": type(exc).__name__,
                    },
                    exc_info=True,
                )
                self._inspection_unavailable = True
            return None
        if self._inspection_unavailable:
            logger.info(
                "Sandbox container inspection recovered",
                extra={
                    "run_id": self.run_id,
                    "container_id": self.container_id,
                    "reason": "inspection_recovered",
                },
            )
            self._inspection_unavailable = False
        state = self._c.attrs.get("State", {})
        if state.get("Running") is not False:
            return None
        self._termination_confirmed = True
        self._oom = bool(state.get("OOMKilled"))
        try:
            self._exit = int(state.get("ExitCode", 1))
        except (TypeError, ValueError):
            self._exit = 1
        return self._exit

    def send_signal(self, sig) -> None:
        # The Executor only ever sends SIGTERM here; map anything to a graceful
        # stop. Raise OSError on failure, which is what the loop already swallows.
        try:
            self._c.kill(signal="SIGTERM")
        except Exception as exc:  # noqa: BLE001
            raise OSError(str(exc)) from exc

    def kill(self) -> None:
        try:
            self._c.kill()
        except Exception as exc:  # noqa: BLE001
            raise OSError(str(exc)) from exc

    @property
    def termination_confirmed(self) -> bool:
        # Missing containers and inspection failures do not prove termination.
        return self._termination_confirmed

    @property
    def oom_killed(self) -> bool:
        return self._oom

    def peak_rss_mb(self) -> int | None:
        """Best-effort peak memory from container stats. None on any failure —
        the field is informational (shown on failures), never load-bearing."""
        if self._inspection_unavailable:
            return None
        now = time.monotonic()
        if self._last_stats_at is not None and (now - self._last_stats_at) < self._stats_interval_s:
            return None
        self._last_stats_at = now
        try:
            try:
                stats = self._c.stats(stream=False, one_shot=True)
            except TypeError:
                stats = self._c.stats(stream=False)
            mem = stats.get("memory_stats", {})
            peak = mem.get("max_usage") or mem.get("peak") or mem.get("usage")
            return int(peak) // (1024 * 1024) if peak else None
        except Exception:  # noqa: BLE001
            return None

    def cleanup(self) -> None:
        try:
            self._c.remove(force=True)
        except Exception:  # noqa: BLE001 - already gone is success
            pass


# ── the sandbox controller ──────────────────────────────────────────────────
class DockerSandbox:
    def __init__(self, client=None):
        self._client = client

    @property
    def client(self):
        if self._client is None:
            import docker

            self._client = docker.from_env()
        return self._client

    # ── boot-time checks ─────────────────────────────────────────────────
    def preflight(self) -> None:
        """Verify the daemon, image, data volume and network are usable.
        Raises ``SandboxError`` with an operator-actionable message; the worker
        turns that into a fail-closed exit rather than run tenant code loose."""
        try:
            self.client.ping()
        except Exception as exc:  # noqa: BLE001
            raise SandboxError(
                "[SANDBOX] cannot reach the Docker daemon "
                f"({type(exc).__name__}: {exc}). Mount /var/run/docker.sock into "
                "the worker/runner service and set DOCKER_GID to the host docker "
                "group id (getent group docker). See "
                f"{docs_url('install/docker-compose/')}."
            ) from exc

        kind, _ = self.data_volume()
        self._check_api_version(kind)
        self._check_image()
        self.ensure_network()

    def _check_api_version(self, kind: str) -> None:
        minimum = _MIN_BIND_API if kind == "bind" else _MIN_VOLUME_API
        storage = "bind-backed /data" if kind == "bind" else "named-volume /data"
        try:
            api = self.client.version().get("ApiVersion")
            version_parts = api.split(".") if isinstance(api, str) else []
            if len(version_parts) != 2 or not all(
                part.isascii() and part.isdigit() for part in version_parts
            ):
                raise ValueError(f"invalid ApiVersion {api!r}")
            parts = tuple(int(part) for part in version_parts)
        except Exception as exc:  # noqa: BLE001 - version is a trust boundary
            raise SandboxError(
                f"[SANDBOX] cannot determine the Docker API version for {storage} "
                f"({type(exc).__name__}: {exc}). Upgrade Docker or check that the "
                f"daemon is reachable. See {docs_url('install/docker-compose/')}."
            ) from exc
        if parts < minimum:
            setup = (
                "Upgrade Docker on this host to Engine 25 or newer"
                if kind == "bind"
                else "Upgrade Docker on this host or configure the documented "
                "bind-backed /data setup"
            )
            raise SandboxError(
                f"[SANDBOX] Docker Engine API {api} is too old for {storage}; "
                f"need {minimum[0]}.{minimum[1]}+ "
                f"({'Engine 26+' if kind == 'volume' else 'Docker Engine 25+'}). "
                f"{setup}: {docs_url('install/docker-compose/')}"
            )

    def _check_image(self) -> None:
        import docker.errors

        image = settings.TRELLUM_SANDBOX_IMAGE
        try:
            self.client.images.get(image)
            return
        except docker.errors.ImageNotFound:
            pass
        # Only try a pull for registry-qualified refs; a bare local tag
        # (trellum-runner:dev) can only come from a local build.
        if "/" in image.split(":")[0]:
            try:
                self.client.images.pull(image)
                return
            except Exception as exc:  # noqa: BLE001
                raise SandboxError(
                    f"[SANDBOX] runner image {image!r} is not present and could "
                    f"not be pulled ({exc})."
                ) from exc
        raise SandboxError(
            f"[SANDBOX] runner image {image!r} is not present. Build it with "
            "`docker compose build sandbox-image` (or set TRELLUM_SANDBOX_IMAGE)."
        )

    def data_volume(self, *, client=None) -> tuple[str, str]:
        """Resolve what backs ``/data`` so a run's directories can be mounted
        into the sibling container by subpath. Returns ``("volume", name)`` or
        ``("bind", host_path)``."""
        override = settings.TRELLUM_DATA_VOLUME
        if override:
            return ("volume", override)
        try:
            client = self.client if client is None else client
            me = client.containers.get(socket.gethostname())
            mounts = [mount for mount in me.attrs.get("Mounts", []) if mount.get("Destination") == "/data"]
            if len(mounts) == 1:
                mount = mounts[0]
                if mount.get("Type") == "volume":
                    return ("volume", mount["Name"])
                if mount.get("Type") == "bind":
                    return ("bind", mount["Source"])
        except Exception as exc:  # noqa: BLE001 - fail closed with context
            raise SandboxError(
                "[SANDBOX] could not inspect the worker's /data mount "
                f"({type(exc).__name__}: {exc}). Set TRELLUM_DATA_VOLUME to a "
                f"named volume or configure the documented bind-backed /data "
                f"setup: {docs_url('install/docker-compose/')}"
            ) from exc
        raise SandboxError(
            "[SANDBOX] could not discover the Docker volume backing /data. "
            "Set TRELLUM_DATA_VOLUME to the volume name (docker volume ls), or "
            "configure the documented bind-backed /data setup: "
            f"{docs_url('install/docker-compose/')}"
        )

    def ensure_network(self) -> None:
        import docker.errors

        name = settings.TRELLUM_SANDBOX_NETWORK
        try:
            network = self.client.networks.get(name)
            self._validate_network(network, name)
            return
        except docker.errors.NotFound:
            pass
        from docker.types import IPAMConfig, IPAMPool

        try:
            network = self.client.networks.create(
                name,
                driver="bridge",
                # internal=True is the default: report code is arbitrary tenant
                # Python, and decrypted warehouse credentials are injected into
                # it as TRELLUM_DS_*. With outbound access those credentials — and
                # every row the report reads — can leave the building, and the
                # only thing that stood between a sandbox and the cloud metadata
                # endpoint was a firewall script nobody was required to run.
                #
                # A report that legitimately needs a third-party API should
                # declare it as an API data source, so the allowlist derives
                # from configuration rather than from a blanket door. Until that
                # connector exists, TRELLUM_SANDBOX_EGRESS=open is the escape hatch,
                # and it is a deliberate, visible choice.
                internal=settings.TRELLUM_SANDBOX_EGRESS != "open",
                ipam=IPAMConfig(pool_configs=[IPAMPool(subnet="172.30.100.0/24")]),
                # Sandboxes must not talk to each other either.
                options={"com.docker.network.bridge.enable_icc": "false"},
            )
            self._validate_network(network, name)
        except docker.errors.APIError:
            # A racing runner created it between our get and create; re-get.
            self._validate_network(self.client.networks.get(name), name)

    @staticmethod
    def _validate_network(network, name: str) -> None:
        try:
            network.reload()
        except AttributeError:
            pass
        attrs = getattr(network, "attrs", {}) or {}
        # Docker's built-in null driver gives containers only a loopback device.
        if name == "none" and attrs.get("Name") == "none" and attrs.get("Driver") == "null":
            return
        internal = settings.TRELLUM_SANDBOX_EGRESS != "open"
        options = attrs.get("Options", {}) or {}
        if attrs.get("Driver") != "bridge" or attrs.get("Internal") is not internal or options.get(
            "com.docker.network.bridge.enable_icc"
        ) != "false":
            raise SandboxError(
                f"[SANDBOX] Docker network {name!r} does not match the configured "
                f"egress policy (Internal={internal}, inter-container communication disabled). "
                "Stop sandbox jobs, then deliberately remove and recreate this network "
                "with the configured policy; it was left untouched."
            )

    # ── spawn ────────────────────────────────────────────────────────────
    def start(
        self,
        *,
        run,
        cmd_flags: list[str],
        run_report_dir: str,
        run_dir_base: str,
        log_dir: str,
        output_dir: str,
        project_root,
        extra_ro_paths: list | None = None,
        env: dict,
        stdout_path: str,
        stderr_path: str,
        memory_mb: int,
        cpus: float,
    ) -> SandboxProc:
        import os

        from docker.types import Mount

        os.makedirs(output_dir, exist_ok=True)

        kind, source = self.data_volume()

        def _mount(target, read_only):
            rel = _rel_to_data(target)
            if kind == "volume":
                # docker-py's Mount() has no `subpath` kwarg yet; the Engine
                # API takes it under VolumeOptions.Subpath (Engine 26+). Mount
                # is a dict, so inject it directly.
                m = Mount(
                    target=str(target), source=source, type="volume",
                    read_only=read_only,
                )
                m.setdefault("VolumeOptions", {})["Subpath"] = rel
                return m
            return Mount(
                target=str(target),
                # `source` is a host path the Docker Engine resolves on the
                # Linux host; join it POSIX-style so a runner on a Windows
                # dev box doesn't emit backslashes into a Linux mount source.
                source=str(PurePosixPath(source) / rel),
                type="bind",
                read_only=read_only,
            )

        project_ro = not settings.TRELLUM_SANDBOX_PROJECT_RW
        mounts = [
            _mount(run_dir_base, read_only=False),
            _mount(log_dir, read_only=False),
            _mount(str(Path(project_root).resolve()), read_only=project_ro),
            # Nested rw over the (usually) ro project mount: Docker orders
            # mounts by destination depth, so output stays writable.
            _mount(output_dir, read_only=False),
        ]
        # Data the studio may read but does not own — today, the organization's
        # shared data-source files, which live outside any studio project.
        # Read-only: a build gets at the bytes, never at replacing them.
        for extra in extra_ro_paths or []:
            mounts.append(_mount(str(Path(extra).resolve()), read_only=True))

        # The child appends to the very log files the web UI tails; keeping the
        # redirect in the shell means no streaming threads and identical
        # behaviour across a worker restart.
        inner = (
            f"exec python -m trellum.run {shlex.quote(run_report_dir)} "
            f"{' '.join(shlex.quote(f) for f in cmd_flags)} "
            f">> {shlex.quote(stdout_path)} 2>> {shlex.quote(stderr_path)}"
        )

        child_env = dict(env)
        # Read-only rootfs + a nobody-style user: anything writing to $HOME
        # (matplotlib config, etc.) must be pointed at the tmpfs.
        child_env.setdefault("HOME", "/tmp")
        child_env.setdefault("MPLCONFIGDIR", "/tmp")

        mem_cap_mb = max(256, int(memory_mb * settings.TRELLUM_JOB_MEMORY_HEADROOM))

        try:
            container = self.client.containers.run(
                image=settings.TRELLUM_SANDBOX_IMAGE,
                command=["/bin/sh", "-c", inner],
                name=f"trellum-run-{run.id}",
                labels={SANDBOX_LABEL: "1", RUN_ID_LABEL: str(run.id)},
                environment=child_env,
                working_dir="/app",  # bundled source wins sys.path
                user="10001:10001",
                read_only=True,
                tmpfs={"/tmp": "rw,size=512m,mode=1777"},
                cap_drop=["ALL"],
                security_opt=["no-new-privileges:true"],
                network=settings.TRELLUM_SANDBOX_NETWORK,
                mem_limit=f"{mem_cap_mb}m",
                memswap_limit=f"{mem_cap_mb}m",  # == mem_limit → no swap
                nano_cpus=int(cpus * 1_000_000_000),
                pids_limit=256,
                init=True,  # reap tenant subprocess zombies
                mounts=mounts,
                detach=True,
            )
        except Exception as exc:  # noqa: BLE001
            raise SandboxError(
                f"[SANDBOX] failed to start container for run {run.id}: "
                f"{type(exc).__name__}: {exc}"
            ) from exc
        return SandboxProc(container, run_id=str(run.id))

    # ── housekeeping ─────────────────────────────────────────────────────
    def stop_orphan(self, run) -> bool:
        """Stop only this run's positively identified sandbox, then inspect it.

        Never infer death from NotFound: the owner may use another daemon.
        The short-lived recovery client keeps stop/kill/inspection bounded
        without altering the normal executor client's timeout.
        """
        import docker

        client = self._client
        owned_client = client is None
        try:
            if owned_client:
                client = docker.from_env(timeout=2)
            # Docker get() already inspects the exact container.
            container = client.containers.get(run.container_id or f"trellum-run-{run.pk}")
            if (_sandbox_run_id(container.labels) != str(run.pk)
                    or (run.container_id and container.id != run.container_id)):
                return False
            kind, source = self.data_volume(client=client)
            if not self._owns_run_mount(container.attrs, str(run.pk), kind, source):
                return False
            if container.attrs.get("State", {}).get("Running") is not False:
                try:
                    container.stop(timeout=1)
                except Exception:  # noqa: BLE001 - inspect and escalate below
                    pass
                container.reload()
                if container.attrs.get("State", {}).get("Running") is not False:
                    container.kill()
                    container.reload()
            return container.attrs.get("State", {}).get("Running") is False
        except Exception:  # noqa: BLE001 - retain admission fence and retry later
            return False
        finally:
            if owned_client and client is not None:
                try:
                    client.close()
                except Exception:  # noqa: BLE001 - cleanup must not lose stop evidence
                    pass

    @staticmethod
    def _owns_run_mount(attrs: dict, run_id: str, kind: str, source: str) -> bool:
        # The writable log directory is mounted per attempt in both the
        # legacy and current sandbox layouts.
        relative = PurePosixPath("tmp", "runs", run_id)
        target = str(Path(settings.DATA_DIR) / relative)
        mounts = [m for m in attrs.get("Mounts") or [] if m.get("Destination") == target]
        if len(mounts) != 1 or mounts[0].get("Type") != kind or mounts[0].get("RW") is not True:
            return False
        mount = mounts[0]
        if kind == "bind":
            root = PurePosixPath(source)
            return root.is_absolute() and ".." not in root.parts and mount.get("Source") == str(root / relative)
        if not source or mount.get("Name") != source:
            return False
        # Docker's resolved volume mount omits the subpath. The inspected
        # request in HostConfig identifies the exact directory it mounted.
        configured = [
            m for m in (attrs.get("HostConfig") or {}).get("Mounts") or []
            if m.get("Target") == target
        ]
        if len(configured) != 1:
            return False
        config = configured[0]
        return (config.get("Type") == "volume" and config.get("Source") == source
                and (config.get("VolumeOptions") or {}).get("Subpath") == str(relative))

    def sweep_orphans(self) -> int:
        """Remove inactive sandboxes whose per-run mount belongs to this deployment."""
        from apps.runner.models import Run

        removed = 0
        containers = []
        # LEGACY_* too: a container started by the previous release carries the
        # old label, and the sweep is the only thing that will ever remove it.
        # Filtering on the new label alone would strand those on the host until
        # someone noticed by hand.
        seen: set[str] = set()
        for label in (SANDBOX_LABEL, LEGACY_SANDBOX_LABEL):
            try:
                found = self.client.containers.list(
                    all=True, filters={"label": f"{label}=1"}
                )
            except Exception:  # noqa: BLE001
                return 0
            for c in found:
                if c.id not in seen:
                    seen.add(c.id)
                    containers.append(c)
        if not containers:
            return 0
        kind, source = self.data_volume()
        candidates = []
        for c in containers:
            run_id = _sandbox_run_id(c.labels)
            if run_id is not None and self._owns_run_mount(c.attrs, run_id, kind, source):
                candidates.append((c, run_id))
        # Check liveness after listing: a build may have started during the list.
        runs = {
            str(pk): (status, container_id)
            for pk, status, container_id in Run.objects.filter(
                pk__in=[run_id for _, run_id in candidates],
            ).values_list("pk", "status", "container_id")
        }
        for c, run_id in candidates:
            status, container_id = runs.get(run_id, (None, ""))
            if status in Run.ACTIVE_STATUSES or (container_id and c.id != container_id):
                continue
            try:
                c.remove(force=True)
                removed += 1
                logger.warning(
                    "Removed orphan sandbox: its run is no longer active",
                    extra={"run_id": run_id, "container_id": c.id,
                           "reason": "orphan_cleanup"},
                )
            except Exception:  # noqa: BLE001
                logger.exception(
                    "Could not remove orphan sandbox",
                    extra={"run_id": run_id, "container_id": c.id,
                           "reason": "orphan_cleanup"},
                )
        return removed
