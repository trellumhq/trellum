"""Bounded SSE observation of a workspace turn owned by the web worker."""
import logging
import threading
from collections import deque

from django.db import connections

logger = logging.getLogger(__name__)

slots = threading.BoundedSemaphore(4)
BUFFER_BYTES = 2 * 1024 * 1024
BUFFER_FRAMES = 256


class TurnStream:
    def __init__(self, events):
        self._changed = threading.Condition()
        self._frames = deque()
        self._bytes = 0
        self._closed = False
        self._finished = False
        threading.Thread(target=self._run, args=(events,), name="workspace-chat-turn", daemon=True).start()

    def _run(self, events):
        try:
            for frame in events:
                with self._changed:
                    if self._closed:
                        continue
                    ready = self._changed.wait_for(
                        lambda: self._closed or (
                            len(self._frames) < BUFFER_FRAMES and self._bytes + len(frame) <= BUFFER_BYTES
                        ),
                        timeout=1,
                    )
                    if not ready:
                        self.close()
                    elif not self._closed:
                        self._frames.append(frame)
                        self._bytes += len(frame)
                        self._changed.notify_all()
        except Exception:
            logger.warning("Workspace chat turn stopped unexpectedly")
        finally:
            try:
                connections.close_all()
            finally:
                slots.release()
                with self._changed:
                    self._finished = True
                    self._changed.notify_all()

    def __iter__(self):
        return self

    def __next__(self):
        with self._changed:
            ready = self._changed.wait_for(
                lambda: self._closed or self._finished or self._frames, timeout=5,
            )
            if not ready:
                return b": keepalive\n\n"
            if self._closed or not self._frames:
                raise StopIteration
            frame = self._frames.popleft()
            self._bytes -= len(frame)
            self._changed.notify_all()
            return frame

    def close(self):
        # WSGI closes only this observer. The turn still owns its persisted claim.
        with self._changed:
            self._closed = True
            self._frames.clear()
            self._bytes = 0
            self._changed.notify_all()
