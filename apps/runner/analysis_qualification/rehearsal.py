"""Bounded protocol rehearsal, NOT an Engine adapter or a real probe entrypoint.

Injected boundaries must enforce absolute deadlines by stopping their own I/O.
A post-return clock check cannot interrupt blocked I/O; no concrete transport is
provided until that prerequisite and the feasibility gates have been reviewed.
Journal intent/unknown records must be durable before a real mutation is sent.
"""
from dataclasses import dataclass
from typing import Protocol, Callable
from .profile import validate
from apps.runner.analysis_backend import digest


@dataclass(frozen=True)
class Binding:
    namespace: str
    profile: str
    attempt: str
    fence: int
    container_id: str
    runtime_id: str
    cgroup_inode: int
    init_starttime: int
    pidfd_token: str
    helper_tokens: tuple[str, ...]
    execution_id: str
    request_sha256: str
    cgroup_path: str
    worker_id: str
    host_boot_id: str

    def __post_init__(self):
        import re
        if (not re.fullmatch(r"[a-f0-9]{64}", self.container_id)
                or not self.runtime_id or not self.attempt or self.fence <= 0
                or self.cgroup_inode <= 0 or self.init_starttime <= 0
                or not self.pidfd_token or not self.helper_tokens
                or not self.execution_id or not re.fullmatch(r"[a-f0-9]{64}", self.request_sha256)
                or not self.cgroup_path.startswith("/") or ".." in self.cgroup_path.split("/")
                or not self.worker_id or not self.host_boot_id):
            raise ValueError("incomplete immutable identity")


@dataclass(frozen=True)
class Stopped:
    binding: Binding
    cgroup_empty: bool
    init_gone: bool
    helpers_gone: bool
    no_mounts_or_writers: bool


class Engine(Protocol):
    def mutate(self, action: str, binding: Binding | None, *, namespace: str,
               deadline: float) -> None: ...


class Observer(Protocol):
    def bind(self, *, namespace: str, profile: str, deadline: float) -> Binding: ...
    def stopped(self, binding: Binding, *, deadline: float) -> Stopped: ...


class Journal(Protocol):
    def record(self, event: str, action: str, binding: Binding | None) -> None: ...


class Rehearsal:
    """Exercise fixed lifecycle over fakes; never delivers outputs/releases capacity.

    Resume is deliberately absent: an unknown write requires operator recovery of
    durable intent and the exact identity, never another call to run(). No DELETE
    is issued: observers retain identities until all-process reconciliation.
    """
    def __init__(self, profile: dict, engine: Engine, observer: Observer,
                 journal: Journal, clock: Callable[[], float]):
        self.profile = validate(profile)
        self.engine, self.observer, self.journal, self.clock = engine, observer, journal, clock
        self.used = False

    def run(self, *, cancelled=lambda: False) -> dict:
        if self.used:
            raise ValueError("rehearsal is single-use; reconcile unknown writes")
        self.used = True
        p = self.profile
        end = self.clock() + p["total_seconds"]
        binding = None
        unknown = False
        termination = False
        actions = []

        def deadline(limit=None):
            remaining = end - self.clock()
            if remaining <= 0:
                raise TimeoutError
            return min(end, self.clock() + (limit or p["call_seconds"]))

        def mutate(action):
            nonlocal unknown
            until = deadline()
            # Record first; a failed journal prevents issuing the operation.
            self.journal.record("intent", action, binding)
            actions.append(action)
            try:
                self.engine.mutate(action, binding, namespace=p["namespace"], deadline=until)
                if self.clock() >= until:
                    raise TimeoutError
            except Exception:
                unknown = True
                self.journal.record("unknown", action, binding)
                raise
            self.journal.record("acknowledged", action, binding)

        try:
            if cancelled():
                raise TimeoutError
            mutate("create")
            until = deadline()
            candidate = self.observer.bind(namespace=p["namespace"], profile=digest(p), deadline=until)
            if (self.clock() >= until or candidate.namespace != p["namespace"]
                    or candidate.profile != digest(p) or candidate.worker_id != p["worker_id"]):
                raise ValueError("stale binding")
            binding = candidate
            # No staging/start is modeled: unsupported sealing/storage/collection
            # gates stop feasibility before guest execution.
        except Exception:
            unknown = True
        finally:
            # Cleanup receives its own finite reconciliation budget after total
            # feasibility deadline, never another create/start/upload attempt.
            cleanup_end = self.clock() + 5
            if binding is not None:
                try:
                    self.journal.record("intent", "kill", binding)
                    actions.append("kill")
                    until = min(cleanup_end, self.clock() + p["call_seconds"])
                    self.engine.mutate("kill", binding, namespace=p["namespace"], deadline=until)
                    if self.clock() >= until:
                        raise TimeoutError
                    until = min(cleanup_end, self.clock() + p["call_seconds"])
                    stopped = self.observer.stopped(binding, deadline=until)
                    termination = (self.clock() < until and stopped.binding == binding
                                   and stopped.cgroup_empty is True and stopped.init_gone is True
                                   and stopped.helpers_gone is True and stopped.no_mounts_or_writers is True)
                    self.journal.record("observed" if termination else "unconfirmed", "termination", binding)
                except Exception:
                    unknown = True
                    try:
                        self.journal.record("unknown", "kill", binding)
                    except Exception:
                        pass  # No further mutation when durable logging is unavailable.
        return {"kind": "fake_boundary_rehearsal", "qualified": False,
                "capacity_released": False, "outputs_deliverable": False,
                "termination_observed": termination, "unknown_write_or_identity": unknown,
                "reconciliation_required": unknown or not termination,
                "actions": actions}
