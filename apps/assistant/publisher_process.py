"""Bounded private pipes and independent kill/reap supervision for the internal one-shot publisher."""
import json
import os
import selectors
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path

from django.views.decorators.debug import sensitive_variables

from .publisher_http import MAX_INPUT, MAX_PROOF, Refused
from .remote_verify_http import document

TIMEOUT = 25
MAX_STDERR = 4096


class TerminationUnconfirmed(RuntimeError):
    """Capacity must remain reserved if kill/reap cannot be established."""



def command():
    return [sys.executable, '-I', '-B', str(Path(__file__).with_name('publisher_http.py').resolve())]


@sensitive_variables()
def run(request, *, alive):
    payload = json.dumps(request, ensure_ascii=True, allow_nan=False).encode()
    if len(payload) > MAX_INPUT:
        raise Refused()
    process = subprocess.Popen(command(), stdin=subprocess.PIPE, stdout=subprocess.PIPE,
        stderr=subprocess.PIPE, env={}, cwd='/', start_new_session=True, close_fds=True)
    lock = threading.Lock()

    def stop():
        with lock:
            if process.returncode is None:
                try:
                    os.killpg(process.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                process.wait(timeout=2)

    def deadline_stop():
        try:
            stop()
        except BaseException:
            # Main supervision will retain the reservation if kill/reap cannot
            # be proved. Never print a timer thread traceback with private locals.
            pass

    watchdog = threading.Timer(TIMEOUT, deadline_stop)
    watchdog.daemon = True
    output, stderr, position = bytearray(), bytearray(), 0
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
                    raise Refused()
                if now >= check_at:
                    if not alive():
                        raise Refused('stale')
                    check_at = now + .25
                for key, event in selector.select(min(.1, deadline - now)):
                    pipe = key.fileobj
                    if event == selectors.EVENT_WRITE:
                        try:
                            position += os.write(pipe.fileno(), payload[position:position + 4096])
                        except BrokenPipeError:
                            position = len(payload)
                        if position == len(payload):
                            selector.unregister(pipe)
                            pipe.close()
                    else:
                        data = os.read(pipe.fileno(), 4096)
                        if not data:
                            selector.unregister(pipe)
                            continue
                        target, limit = (output, MAX_PROOF) if pipe is process.stdout else (stderr, MAX_STDERR)
                        if len(target) + len(data) > limit:
                            raise Refused()
                        target.extend(data)
            process.wait(timeout=max(.01, deadline - time.monotonic()))
            if process.returncode != 0:
                raise Refused()
        value = document(bytes(output))
        if value.get('state') not in ('success', 'failure'):
            raise Refused()
        return value
    except (OSError, ValueError, subprocess.TimeoutExpired):
        raise Refused() from None
    finally:
        watchdog.cancel()
        try:
            stop()  # Capacity must remain owned until this returns.
            watchdog.join(timeout=3)
            if watchdog.is_alive():
                raise TerminationUnconfirmed()
        except BaseException:
            raise TerminationUnconfirmed() from None
        for pipe in (process.stdin, process.stdout, process.stderr):
            pipe.close()
