"""Run a trusted provider command with bounded pipes and a deadline."""

import subprocess
import threading
import time
from queue import Empty, Queue

from ..exceptions import ProviderError


def run_bounded(
    argv: tuple[str, ...], payload: bytes, *, timeout: float, stdout_limit: int, stderr_limit: int
) -> bytes:
    deadline = time.monotonic() + timeout
    completed: Queue = Queue()
    stdout = bytearray()
    try:
        process = subprocess.Popen(
            argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            bufsize=0, shell=False,
        )
    except (OSError, ValueError):
        raise ProviderError("The provider command could not be started.") from None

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
                    raise ProviderError(f"The provider command exceeded its {name} limit.")
                if buffer is not None:
                    buffer.extend(chunk)

    def worker(action, *args) -> None:
        error = None
        try:
            action(*args)
        except ProviderError as exc:
            error = str(exc)
        except OSError:
            error = "The provider command did not complete its pipe exchange."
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
                raise ProviderError(error)
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise Empty
        if process.wait(timeout=remaining):
            raise ProviderError("The provider command exited unsuccessfully.")
        return bytes(stdout)
    except (Empty, subprocess.TimeoutExpired):
        raise ProviderError("The provider command timed out.") from None
    finally:
        if process.poll() is None:
            process.kill()
        process.wait()
