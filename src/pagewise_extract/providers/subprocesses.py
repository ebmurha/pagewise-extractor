"""Run a trusted provider command with bounded pipes and a deadline."""

import os
import signal
import subprocess
import sys
import threading
import time
from queue import Empty, Queue

from ..exceptions import ProviderError

_TEARDOWN_SECONDS = 2


class CommandFailure(ProviderError):
    """A safe diagnostic from the command boundary."""

    def __init__(self, reason: str, message: str):
        super().__init__(message)
        self.reason = reason


def run_bounded(
    argv: tuple[str, ...], payload: bytes, *, timeout: float, stdout_limit: int, stderr_limit: int,
    cwd=None, env=None, isolate: bool = False,
) -> bytes:
    deadline = time.monotonic() + timeout
    completed: Queue = Queue()
    stdout = bytearray()
    session = isolate and os.name == "posix"
    try:
        process = subprocess.Popen(
            argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            bufsize=0, shell=False, cwd=cwd, env=env, start_new_session=session,
            creationflags=subprocess.CREATE_NEW_PROCESS_GROUP if isolate and os.name == "nt" else 0,
        )
    except (OSError, ValueError):
        raise CommandFailure("launch_failed", "The provider command could not be started.") from None

    def write_request() -> None:
        with process.stdin as stream:
            remaining = memoryview(payload)
            while remaining:
                written = stream.write(remaining)
                if not written:
                    raise OSError
                remaining = remaining[written:]

    def read_pipe(stream, limit: int, name: str, buffer: bytearray | None = None) -> None:
        count = 0
        with stream:
            while True:
                chunk = stream.read(min(64 * 1024, limit - count + 1))
                if not chunk:
                    return
                count += len(chunk)
                if count > limit:
                    raise CommandFailure(f"{name}_limit", f"The provider command exceeded its {name} limit.")
                if buffer is not None:
                    buffer.extend(chunk)

    def worker(action, *args) -> None:
        error = None
        try:
            action(*args)
        except CommandFailure as exc:
            error = exc
        except (OSError, ValueError):
            error = CommandFailure("pipe_failed", "The provider command did not complete its pipe exchange.")
        finally:
            completed.put(error)

    workers = (
        threading.Thread(target=worker, args=(write_request,), daemon=True),
        threading.Thread(target=worker, args=(read_pipe, process.stdout, stdout_limit, "stdout", stdout), daemon=True),
        threading.Thread(target=worker, args=(read_pipe, process.stderr, stderr_limit, "stderr"), daemon=True),
    )
    try:
        for thread in workers:
            thread.start()
        for _ in workers:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise Empty
            error = completed.get(timeout=remaining)
            if error is not None:
                raise error
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise Empty
        if process.wait(timeout=remaining):
            raise CommandFailure("exit_failed", "The provider command exited unsuccessfully.")
        return bytes(stdout)
    except (Empty, subprocess.TimeoutExpired):
        raise CommandFailure("timeout", "The provider command timed out.") from None
    finally:
        # Preserve the active exception, including Ctrl+C, when cleanup fails.
        original = sys.exc_info()[1]
        try:
            if session and original is not None and process.returncode is None:
                _stop_group(process)
            else:
                _reap(process)
        except (OSError, subprocess.TimeoutExpired):
            failure = CommandFailure("cleanup_failed", "The provider command could not be reaped.")
            if original is not None:
                raise original from failure
            raise failure from None
        finally:
            for stream in (process.stdin, process.stdout, process.stderr):
                try:
                    stream.close()
                except OSError:
                    pass


def _stop_group(process):
    # Keep the leader unreaped until the last signal. Its PID reserves the
    # group ID even if the leader exited while a descendant held a pipe open.
    try:
        try:
            os.killpg(process.pid, signal.SIGTERM)
        except ProcessLookupError:
            return
        try:
            time.sleep(_TEARDOWN_SECONDS)
        finally:
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
    finally:
        process.wait(timeout=_TEARDOWN_SECONDS)


def _reap(process):
    if process.poll() is not None:
        return
    for action in (process.terminate, process.kill):
        try:
            action()
        except OSError:
            if process.poll() is None:
                raise
        try:
            process.wait(timeout=_TEARDOWN_SECONDS)
            return
        except subprocess.TimeoutExpired:
            continue
    raise subprocess.TimeoutExpired(process.args, _TEARDOWN_SECONDS)
