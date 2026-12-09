"""cdp_fleet.proc - Linux /proc walkers used to find and inspect Chrome processes.

Every function takes a ``proc_root`` parameter (default "/proc") so the parsers
and walkers can be exercised from any platform (including Windows) against a
temporary directory that mimics procfs. Nothing here shells out or sends
signals other than the explicit ``signal_pids`` helper.
"""
from __future__ import annotations

import os
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Optional


@dataclass
class ProcEntry:
    """One process as seen in /proc/<pid>."""

    pid: int
    ppid: int
    state: str
    start_time: int  # field 22 of /proc/<pid>/stat, ticks since boot
    cmdline: list[str]


def parse_stat(text: str) -> tuple[str, int, int]:
    """Parse /proc/<pid>/stat -> (state, ppid, starttime).

    The comm field (second) may contain spaces and parentheses, so everything
    up to the LAST ")" is treated as "pid (comm)".
    """
    idx = text.rindex(")")
    rest = text[idx + 1:].split()
    if len(rest) < 20:
        raise ValueError(f"stat line too short: {text[:80]!r}")
    return rest[0], int(rest[1]), int(rest[19])


def read_cmdline(pid: int, proc_root: str = "/proc") -> list[str]:
    """argv of a process (NUL-separated in /proc/<pid>/cmdline); [] if unreadable."""
    path = Path(proc_root) / str(pid) / "cmdline"
    try:
        raw = path.read_bytes()
    except OSError:
        return []
    out: list[str] = []
    for part in raw.split(b"\0"):
        text = part.decode("utf-8", "replace")
        if text:
            out.append(text)
    return out


def iter_proc(proc_root: str = "/proc") -> list[ProcEntry]:
    """List all processes; pids that vanish mid-scan or are unreadable are skipped."""
    root = Path(proc_root)
    try:
        names = os.listdir(root)
    except OSError:
        return []
    entries: list[ProcEntry] = []
    for name in names:
        if not name.isdigit():
            continue
        pid = int(name)
        try:
            text = (root / name / "stat").read_text(encoding="utf-8", errors="replace")
            state, ppid, start = parse_stat(text)
            cmdline = read_cmdline(pid, proc_root)
        except (OSError, ValueError, IndexError):
            continue
        entries.append(ProcEntry(pid=pid, ppid=ppid, state=state, start_time=start, cmdline=cmdline))
    return entries


def find_by_marker(marker: str, proc_root: str = "/proc") -> list[ProcEntry]:
    """Processes whose argv contains ``marker`` as an exact element
    (e.g. "--user-data-dir=/home/pc/cdp-profiles/jd41")."""
    return [entry for entry in iter_proc(proc_root) if marker in entry.cmdline]


def pid_alive(pid: int, proc_root: str = "/proc") -> bool:
    """True when /proc/<pid>/stat is readable and the process is not a zombie."""
    path = Path(proc_root) / str(pid) / "stat"
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
        state, _ppid, _start = parse_stat(text)
    except (OSError, ValueError, IndexError):
        return False
    return state != "Z"


def start_time(pid: int, proc_root: str = "/proc") -> Optional[int]:
    """field 22 of /proc/<pid>/stat, or None when the pid is unreadable."""
    path = Path(proc_root) / str(pid) / "stat"
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
        _state, _ppid, start = parse_stat(text)
    except (OSError, ValueError, IndexError):
        return None
    return start


def descendants(pid: int, entries: list[ProcEntry]) -> list[int]:
    """All descendant pids of ``pid`` (every level), excluding the root itself."""
    children: dict[int, list[int]] = {}
    for entry in entries:
        children.setdefault(entry.ppid, []).append(entry.pid)
    out: list[int] = []
    stack = [pid]
    while stack:
        current = stack.pop()
        for child in children.get(current, ()):
            out.append(child)
            stack.append(child)
    return out


_SMAPS_LINE = re.compile(r"^([A-Za-z]\w*):\s+(\d+)\s*kB\s*$")


def parse_smaps_rollup(text: str) -> dict[str, int]:
    """Parse /proc/<pid>/smaps_rollup -> {"VmRSS": 1234, "Pss": 987, ...} (kB)."""
    out: dict[str, int] = {}
    for line in text.splitlines():
        match = _SMAPS_LINE.match(line.strip())
        if match:
            out[match.group(1)] = int(match.group(2))
    return out


def page_size() -> int:
    """OS memory page size in bytes (4096 when os.sysconf is unavailable)."""
    sysconf = getattr(os, "sysconf", None)
    if sysconf is not None:
        try:
            return int(sysconf("SC_PAGE_SIZE"))
        except (ValueError, OSError, AttributeError):
            pass
    return 4096


def memory_mb(pid: int, proc_root: str = "/proc") -> tuple[float, float]:
    """(rss_mb, pss_mb) of one process.

    Prefers smaps_rollup (VmRSS / Pss); falls back to statm's resident field
    for both values; returns (0.0, 0.0) when nothing is readable.
    """
    base = Path(proc_root) / str(pid)
    try:
        data = parse_smaps_rollup((base / "smaps_rollup").read_text(encoding="utf-8", errors="replace"))
        rss_kb = data.get("VmRSS", data.get("Rss"))
        if rss_kb is not None:
            pss_kb = data.get("Pss", 0)
            return rss_kb / 1024.0, pss_kb / 1024.0
    except OSError:
        pass
    try:
        fields = (base / "statm").read_text(encoding="utf-8", errors="replace").split()
        resident_pages = int(fields[1])
        mb = resident_pages * page_size() / 1024.0 / 1024.0
        return mb, mb
    except (OSError, ValueError, IndexError):
        return 0.0, 0.0


def socket_owner_pids(inodes: set[int], proc_root: str = "/proc") -> dict[int, int]:
    """Map socket inode -> pid by scanning /proc/<pid>/fd/* for socket:[N] links.

    Unreadable fd directories are skipped; the first pid found for an inode wins.
    """
    wanted = set(inodes)
    out: dict[int, int] = {}
    if not wanted:
        return out
    root = Path(proc_root)
    try:
        names = os.listdir(root)
    except OSError:
        return out
    for name in names:
        if not name.isdigit():
            continue
        fd_dir = root / name / "fd"
        try:
            fds = os.listdir(fd_dir)
        except OSError:
            continue
        for fd in fds:
            try:
                target = os.readlink(str(fd_dir / fd))
            except OSError:
                continue
            if not (target.startswith("socket:[") and target.endswith("]")):
                continue
            try:
                inode = int(target[len("socket:["):-1])
            except ValueError:
                continue
            if inode in wanted and inode not in out:
                out[inode] = int(name)
    return out


def signal_pids(pids, sig: int) -> int:
    """Send ``sig`` to every pid; returns how many were actually signalled.

    ProcessLookupError / PermissionError (and any other OSError, which covers
    platform quirks on non-Linux hosts) are ignored.
    """
    count = 0
    for pid in sorted(set(int(p) for p in pids)):
        try:
            os.kill(pid, sig)
            count += 1
        except OSError:
            continue
    return count


def singleton_target(link_text: str) -> Optional[tuple[str, int]]:
    """Parse a Chrome SingletonLock symlink target "<hostname>-<pid>".

    Returns (hostname, pid) or None when the text is unparsable. The hostname
    may itself contain dashes, hence the split at the LAST dash.
    """
    text = (link_text or "").strip()
    if not text:
        return None
    host, sep, pid_part = text.rpartition("-")
    if not sep or not host or not pid_part.isdigit():
        return None
    return host, int(pid_part)
