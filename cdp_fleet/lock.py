"""cdp_fleet.lock - per-instance lock file strategies (honor / flock / pidfile).

The manager must never run two Chrome processes on the same profile. Depending
on ``mode`` the InstanceLock either only *observes* whether somebody else holds
the instance ("honor"), holds an exclusive flock while we run it ("flock"), or
creates a pid-file exclusively ("pidfile").

All fcntl usage is imported lazily so this module imports on Windows too; on
platforms without fcntl the flock probe is simply unavailable and the pid-file
hint is used instead.
"""
from __future__ import annotations

import os
import re
from pathlib import Path
from typing import Any, Optional

from . import proc
from .models import InstanceSpec, LockInfo

_PID_RE = re.compile(r"\d+")


class LockConflict(Exception):
    """Raised by acquire() when the lock is held by another process (conflict="fail")."""

    def __init__(self, info: LockInfo, message: str = "") -> None:
        self.info = info
        super().__init__(message or f"instance lock is held by another process: {info.path}")


def _pid_from_text(text: str) -> Optional[int]:
    """First integer found in the lock file content (it "is/contains" a pid)."""
    match = _PID_RE.search(text or "")
    return int(match.group(0)) if match else None


class InstanceLock:
    """Lock file for one InstanceSpec.

    mode:
      honor   - never keeps the lock; observe() reports whether ANOTHER process
                holds it (flock probe + pidfile hint).
      flock   - acquire() takes an exclusive flock(LOCK_EX|LOCK_NB) and keeps
                the fd open (with our pid written inside) until release().
      pidfile - acquire() creates the file exclusively (O_CREAT|O_EXCL) with
                our pid inside; stale files (dead pid) are removed first.
    """

    def __init__(self, spec: InstanceSpec, mode: str, conflict: str = "fail", *, proc_root: str = "/proc") -> None:
        self.spec = spec
        self.mode = mode
        self.conflict = conflict
        self.path = Path(spec.lock_file)
        self._proc_root = proc_root
        self._fd: Optional[int] = None  # flock mode: fd kept open while held
        self._held = False

    # ------------------------------------------------------------------ API
    def observe(self) -> LockInfo:
        """Inspect the lock without taking it; never raises for routine problems."""
        try:
            return self._observe()
        except Exception as exc:  # noqa: BLE001 - observe must not raise
            info = self._base_info()
            info.detail = f"lock observe failed: {exc}"
            return info

    def we_hold_it(self) -> bool:
        return self._held

    def acquire(self) -> LockInfo:
        """Take the lock (except in honor mode); raises LockConflict on conflict="fail"."""
        if self.mode == "honor":
            return self.observe()
        if self.mode == "flock":
            return self._acquire_flock()
        if self.mode == "pidfile":
            return self._acquire_pidfile()
        info = self._base_info()
        info.detail = f"unknown lock mode: {self.mode!r}"
        if self.conflict == "fail":
            raise LockConflict(info, info.detail)
        return info

    def release(self) -> None:
        """Give the lock back; safe to call any number of times."""
        if self.mode == "flock":
            self._release_flock()
        elif self.mode == "pidfile":
            self._release_pidfile()
        self._held = False

    # -------------------------------------------------------------- helpers
    def _base_info(self) -> LockInfo:
        return LockInfo(path=str(self.path), mode=self.mode)

    def _fcntl(self) -> Optional[Any]:
        try:
            import fcntl  # POSIX only; imported lazily
        except ImportError:
            return None
        return fcntl

    def _ensure_dir(self) -> None:
        parent = self.path.parent
        if str(parent):
            parent.mkdir(parents=True, exist_ok=True)

    def _read_pid(self) -> Optional[int]:
        try:
            return _pid_from_text(self.path.read_text(encoding="utf-8", errors="replace"))
        except OSError:
            return None

    def _other_pid_hint(self) -> Optional[int]:
        """Pid from the file when it is alive and not our own."""
        pid = self._read_pid()
        if pid is not None and pid != os.getpid() and proc.pid_alive(pid, self._proc_root):
            return pid
        return None

    # ------------------------------------------------------------- observe
    def _observe(self) -> LockInfo:
        try:
            self._ensure_dir()
        except OSError as exc:
            info = self._base_info()
            info.detail = f"cannot create lock directory: {exc}"
            return info
        if self._held:
            info = self._base_info()
            info.held_by_us = True
            return info
        info = self._base_info()
        held = False
        fcntl = self._fcntl()
        if fcntl is not None:
            # (a) flock probe: take LOCK_EX|LOCK_NB and give it back immediately.
            try:
                fd = os.open(self.path, os.O_RDWR | os.O_CREAT, 0o644)
                try:
                    try:
                        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                        fcntl.flock(fd, fcntl.LOCK_UN)
                    except BlockingIOError:
                        held = True
                        info.detail = "flock is held by another process"
                finally:
                    os.close(fd)
            except OSError as exc:
                info.detail = info.detail or f"flock probe failed: {exc}"
        # (b) pidfile hint.
        pid = self._other_pid_hint()
        if pid is not None:
            info.other_pid = pid
            held = True
        info.held_by_other = held
        return info

    # ------------------------------------------------------------- acquire
    def _acquire_flock(self) -> LockInfo:
        fcntl = self._fcntl()
        info = self._base_info()
        if fcntl is None:
            info.detail = "fcntl/flock is not available on this platform"
            if self.conflict == "fail":
                raise LockConflict(info, info.detail)
            info.held_by_other = True
            return info
        self._ensure_dir()
        fd = os.open(self.path, os.O_RDWR | os.O_CREAT, 0o644)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            os.close(fd)
            info.held_by_other = True
            info.detail = "flock is held by another process"
            if self.conflict == "fail":
                raise LockConflict(info, info.detail)
            return info
        except OSError:
            os.close(fd)
            raise
        os.ftruncate(fd, 0)
        os.write(fd, f"{os.getpid()}\n".encode())
        self._fd = fd
        self._held = True
        info.held_by_us = True
        return info

    def _acquire_pidfile(self) -> LockInfo:
        self._ensure_dir()
        info = self._base_info()
        if self.path.exists():
            pid = self._read_pid()
            if pid is not None and pid != os.getpid() and proc.pid_alive(pid, self._proc_root):
                info.held_by_other = True
                info.other_pid = pid
                info.detail = f"pidfile is held by live pid {pid}"
                if self.conflict == "fail":
                    raise LockConflict(info, info.detail)
                return info
            # stale file (dead pid, unparsable content, or our own leftover)
            try:
                self.path.unlink()
            except OSError:
                pass
        try:
            fd = os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o644)
        except FileExistsError:
            info.held_by_other = True
            info.detail = "pidfile was created concurrently by another process"
            if self.conflict == "fail":
                raise LockConflict(info, info.detail)
            return info
        try:
            os.write(fd, f"{os.getpid()}\n".encode())
        finally:
            os.close(fd)
        self._held = True
        info.held_by_us = True
        return info

    # ------------------------------------------------------------- release
    def _release_flock(self) -> None:
        fd = self._fd
        if fd is None:
            return
        self._fd = None
        try:
            os.ftruncate(fd, 0)
        except OSError:
            pass
        fcntl = self._fcntl()
        if fcntl is not None:
            try:
                fcntl.flock(fd, fcntl.LOCK_UN)
            except OSError:
                pass
        try:
            os.close(fd)
        except OSError:
            pass

    def _release_pidfile(self) -> None:
        # Only remove the file when it still contains OUR pid.
        try:
            if self._read_pid() == os.getpid():
                self.path.unlink()
        except OSError:
            pass
