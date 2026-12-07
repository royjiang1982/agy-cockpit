"""Parent monitoring and per-installation Sidecar ownership."""
from __future__ import annotations

from contextlib import contextmanager, suppress
import fcntl
import hashlib
import json
import os
from pathlib import Path
import signal
import time

from cockpit_io import atomic_write_text


STOP_SIGNALS = (signal.SIGTERM, signal.SIGINT) + ((signal.SIGHUP,) if hasattr(signal, 'SIGHUP') else ())
_RELOAD_LEASE = 'STATUSLINE_RELOAD_LEASE'


def _try_lock(fd):
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        return False
    return True


def _wait_for_unlock(fd, timeout):
    deadline = time.monotonic() + timeout
    while not _try_lock(fd):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return False
        time.sleep(min(remaining, 0.05))
    return True


class SidecarLifecycle:
    def __init__(self, install_dir, state_dir, *, initial_ppid=None):
        self.initial_ppid = os.getppid() if initial_ppid is None else initial_ppid
        self._parent_exited = False
        self.pid = os.getpid()
        self.install_dir = str(Path(install_dir).resolve())
        key = hashlib.sha256(os.fsencode(self.install_dir)).hexdigest()
        self._base = Path(state_dir) / f'cockpit-{key}'
        self._record = self._base.with_suffix('.json')
        self._lease = None

    def check_parent(self, stop):
        if not self._parent_exited and self.initial_ppid > 1 and os.getppid() != self.initial_ppid:
            self._parent_exited = True
            stop()

    @contextmanager
    def _startup_lock(self, *, blocking=True):
        fd = os.open(self._base.with_suffix('.lock'), os.O_CREAT | os.O_RDWR, 0o600)
        try:
            if blocking:
                fcntl.flock(fd, fcntl.LOCK_EX)
                yield True
            else:
                yield _try_lock(fd)
        finally:
            os.close(fd)

    def _recorded_pid(self):
        try:
            record = json.loads(self._record.read_text(encoding='utf-8'))
        except (FileNotFoundError, ValueError):
            return None
        if isinstance(record, dict) and record.get('install_dir') == self.install_dir:
            pid = record.get('pid')
            if type(pid) is int and pid > 1:
                return pid
        return None

    def _lease_path(self, pid):
        return self._base.with_suffix(f'.{pid}.lease')

    def _retire(self, pid):
        # Only this installation's Sidecar can have locked its own PID lease
        # under the startup lock. A stale record or recycled PID has no lease.
        path = self._lease_path(pid)
        try:
            lease = path.open('rb+')
        except FileNotFoundError:
            return
        with lease:
            fd = lease.fileno()
            for sig, timeout in ((signal.SIGTERM, 2.0), (signal.SIGKILL, 1.0)):
                if _try_lock(fd):
                    break
                with suppress(ProcessLookupError):
                    os.kill(pid, sig)
                if _wait_for_unlock(fd, timeout):
                    break
            else:
                raise RuntimeError(f'Cockpit instance {pid} did not stop')
        path.unlink()

    def _adopt_reload_lease(self):
        inherited = os.environ.pop(_RELOAD_LEASE, '')
        with suppress(ValueError, OSError):
            pid, fd, ppid = map(int, inherited.split(':'))
            if pid == self.pid and fd >= 3 and os.path.samestat(os.fstat(fd), self._lease_path(pid).stat()):
                os.set_inheritable(fd, False)
                self.initial_ppid = ppid
                return fd
        return None

    def __enter__(self):
        self._base.parent.mkdir(parents=True, exist_ok=True)
        with self._startup_lock():
            old = self._recorded_pid()
            if old == self.pid:
                self._lease = self._adopt_reload_lease()
                if self._lease is not None:
                    return self
            elif old is not None:
                self._retire(old)
            fd = os.open(self._lease_path(self.pid), os.O_CREAT | os.O_RDWR, 0o600)
            try:
                if not _try_lock(fd):
                    raise RuntimeError('Cockpit already holds this PID lease')
                atomic_write_text(self._record, json.dumps({'pid': self.pid, 'install_dir': self.install_dir}))
            except Exception:
                os.close(fd)
                raise
            self._lease = fd
        return self

    def __exit__(self, *exc):
        with self._startup_lock(blocking=False) as locked:
            if not locked:
                # The successor will replace the record once the kernel has
                # released this lease on process exit, not just on shutdown.
                return
            try:
                if self._recorded_pid() == self.pid:
                    self._record.unlink()
                self._lease_path(self.pid).unlink(missing_ok=True)
            finally:
                os.close(self._lease)
                self._lease = None

    def prepare_reload(self):
        if self._lease is not None:
            os.set_inheritable(self._lease, True)
            os.environ[_RELOAD_LEASE] = f'{self.pid}:{self._lease}:{self.initial_ppid}'

    def cancel_reload(self):
        os.environ.pop(_RELOAD_LEASE, None)
        if self._lease is not None:
            os.set_inheritable(self._lease, False)
