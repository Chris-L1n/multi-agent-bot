"""Process and thread serialization. OS releases locks if a process exits."""
import os
import threading
import time
from contextlib import contextmanager
from pathlib import Path

_guard = threading.Lock()
_locks = {}
_held = threading.local()


@contextmanager
def exclusive(path, timeout=30):
    # Resolve the directory, not the byte-locked file: Windows may return different
    # spellings for a locked file, defeating reentrancy and deadlocking ourselves.
    path = Path(path)
    path = path.parent.resolve() / path.name
    key = os.path.normcase(str(path))
    with _guard:
        local = _locks.setdefault(key, threading.RLock())
    with local:
        held = getattr(_held, 'paths', set())
        if key in held:
            yield
            return
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open('a+b') as stream:
            # Windows permits locking a byte beyond EOF; avoid racing an initial write.
            deadline = time.monotonic() + timeout
            while True:
                try:
                    stream.seek(0)
                    if os.name == 'nt':
                        import msvcrt
                        msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
                    else:
                        import fcntl
                        fcntl.flock(stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except OSError:
                    if time.monotonic() >= deadline:
                        raise TimeoutError('project transaction is busy; retry')
                    time.sleep(.05)
            _held.paths = held | {key}
            try:
                yield
            finally:
                _held.paths = held
                stream.seek(0)
                if os.name == 'nt':
                    msvcrt.locking(stream.fileno(), msvcrt.LK_UNLCK, 1)
                else:
                    fcntl.flock(stream.fileno(), fcntl.LOCK_UN)
