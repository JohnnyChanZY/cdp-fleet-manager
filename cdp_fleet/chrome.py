"""cdp_fleet.chrome - launching, adopting and terminating real Chrome instances.

ChromeRunner knows how to:
  * build the Chrome command line for a shop (mandatory flags + extras),
  * spawn / adopt / terminate the browser process tree,
  * wait until the DevTools endpoint answers and belongs to our process,
  * collect live metrics (pids, memory, tabs, CDP liveness, external clients).

Platform notes: signal names degrade gracefully on non-POSIX hosts, and all
procfs access goes through ``cdp_fleet.proc`` / ``cdp_fleet.sysinfo`` with an
injectable ``proc_root`` so the logic is testable off-Linux.
"""
from __future__ import annotations

import asyncio
import logging
import os
import signal
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

from . import cdp, proc, sysinfo
from .cdp import CdpHttpClient
from .config import AppConfig
from .models import InstanceSpec, InstanceStats

_log = logging.getLogger(__name__)

#: Chrome per-profile singleton files that can be left behind by a killed instance.
SINGLETON_FILES = ("SingletonLock", "SingletonSocket", "SingletonCookie")


class RunnerError(Exception):
    """The Chrome runner failed to launch, verify or terminate an instance."""


@dataclass
class ProcessHandle:
    """Identifies one managed Chrome main process."""

    pid: int
    start_time: int = 0  # /proc/<pid>/stat starttime; guards against PID reuse
    proc: Optional[asyncio.subprocess.Process] = None  # set only when we spawned it
    adopted: bool = False
    spawned_at: float = field(default_factory=time.time)


class ChromeRunner:
    """Spawns and supervises one Chrome process per InstanceSpec."""

    #: The five flags required on every Chrome command line (values are filled
    #: in by build_command for the first two).
    MANDATORY_FLAGS = (
        "--remote-debugging-port",
        "--user-data-dir",
        "--no-first-run",
        "--no-proxy-server",
        "--disable-gpu",
    )

    def __init__(self, config: AppConfig, *, http: Optional[CdpHttpClient] = None, proc_root: str = "/proc") -> None:
        self._config = config
        self._proc_root = proc_root
        self._http = http
        self._owns_http = http is None

    @property
    def http(self) -> CdpHttpClient:
        """The DevTools HTTP client, created on first use."""
        if self._http is None:
            self._http = CdpHttpClient()
        return self._http

    # ------------------------------------------------------------ command
    def build_command(self, spec: InstanceSpec) -> list[str]:
        """The exact Chrome command line: binary, five mandatory flags (in
        order), config defaults, per-instance extras, optional headless, URL."""
        # 2026-12-10: start each instance on its own merchant home (login_probe.url)
        # instead of about:blank -- the window shows the store page after (re)starts,
        # and the login probe reuses this tab (url_prefixes match) instead of
        # churning background tabs.
        startup = str(getattr(self._config.login_probe, "url", "") or "")
        if not startup.startswith(("http://", "https://")):
            startup = "about:blank"
        return [
            spec.chrome_path,
            f"--remote-debugging-port={spec.port}",
            f"--user-data-dir={spec.profile_dir}",
            "--no-first-run",
            "--no-proxy-server",
            "--disable-gpu",
            *self._config.chrome.default_args,
            *spec.extra_args,
            *(["--headless=new"] if spec.headless else []),
            startup,
        ]

    def log_path(self, spec: InstanceSpec) -> Path:
        """Per-instance Chrome stdout/stderr file: {log_dir}/jd{store}.log."""
        return Path(self._config.paths.log_dir) / f"jd{spec.store}.log"

    def ensure_dirs(self, spec: InstanceSpec) -> None:
        """mkdir -p the profile dir and lock dir (required), log dir and state
        dir (best effort: a read-only log path must not prevent launching)."""
        spec.profile_dir.mkdir(parents=True, exist_ok=True)
        spec.lock_file.parent.mkdir(parents=True, exist_ok=True)
        for name in ("log_dir", "state_dir"):
            try:
                Path(getattr(self._config.paths, name)).mkdir(parents=True, exist_ok=True)
            except OSError as exc:
                _log.warning("cannot create %s %s: %s", name, getattr(self._config.paths, name), exc)

    # ----------------------------------------------------------- singleton
    def clean_stale_singleton(self, spec: InstanceSpec) -> list[str]:
        """Remove Singleton* files/symlinks left behind by a killed Chrome.

        A singleton is stale when its referenced pid is dead, or when that pid
        is alive but is NOT a Chrome process using this profile. Unparsable
        links and plain leftover files are treated as stale. Returns the names
        that were removed.
        """
        removed: list[str] = []
        profile = Path(spec.profile_dir)
        for name in SINGLETON_FILES:
            path = profile / name
            try:
                if not path.exists() and not path.is_symlink():
                    continue
                if path.is_symlink():
                    try:
                        target = os.readlink(str(path))
                    except OSError:
                        target = ""
                    parsed = proc.singleton_target(target)
                    if parsed is not None:
                        _host, pid = parsed
                        if proc.pid_alive(pid, self._proc_root) and self._carries_marker(pid, spec):
                            continue  # a live Chrome of this profile owns it
                # stale: dead/unparsable pid, or a plain leftover file
                try:
                    path.unlink()
                    removed.append(name)
                except OSError as exc:
                    _log.warning("cannot remove stale %s: %s", path, exc)
            except Exception as exc:  # noqa: BLE001 - cleanup must never break the launch
                _log.warning("singleton cleanup failed for %s: %s", path, exc)
        return removed

    def _carries_marker(self, pid: int, spec: InstanceSpec) -> bool:
        try:
            return spec.profile_marker in proc.read_cmdline(pid, self._proc_root)
        except Exception:  # noqa: BLE001
            return False

    # ---------------------------------------------------------------- port
    async def check_port_free(self, spec: InstanceSpec) -> Optional[str]:
        """Human-readable problem text when spec.port is already LISTENing and
        the owner is NOT a process carrying this profile's marker; else None."""
        try:
            entries = sysinfo.read_tcp_tables(self._proc_root)
        except Exception:  # noqa: BLE001 - cannot inspect -> assume free
            return None
        usage = sysinfo.port_usage(entries, spec.port)
        if not usage.listening:
            return None
        owner = self._listen_owner_pid(usage)
        if owner is None:
            return f"port {spec.port} is already in use by another process"
        if self._carries_marker(owner, spec):
            return None  # our own Chrome holds the port
        return f"port {spec.port} is already in use by pid {owner}"

    def _listen_owner_pid(self, usage: sysinfo.PortUsage) -> Optional[int]:
        if usage.listen_inode is None:
            return None
        try:
            owners = proc.socket_owner_pids({usage.listen_inode}, self._proc_root)
        except Exception:  # noqa: BLE001
            return None
        return owners.get(usage.listen_inode)

    # -------------------------------------------------------------- launch
    async def launch(self, spec: InstanceSpec) -> ProcessHandle:
        """Start a fresh Chrome for this profile; raises RunnerError on any
        problem (port busy, binary missing, spawn failure)."""
        self.ensure_dirs(spec)
        problem = await self.check_port_free(spec)
        if problem:
            raise RunnerError(f"cannot launch instance {spec.store}: {problem}")
        if self._config.chrome.clean_stale_singleton:
            removed = self.clean_stale_singleton(spec)
            if removed:
                _log.info("instance %s: removed stale singleton %s", spec.store, ", ".join(removed))
        cmd = self.build_command(spec)
        env = dict(os.environ)
        env.update({key: value for key, value in (self._config.chrome.env or {}).items()})
        log_fh = None
        try:
            log_fh = open(self.log_path(spec), "ab")
        except OSError as exc:
            _log.warning("instance %s: cannot open log file, using DEVNULL: %s", spec.store, exc)
        try:
            chrome_proc = await asyncio.create_subprocess_exec(
                *cmd,
                stdin=asyncio.subprocess.DEVNULL,
                stdout=log_fh if log_fh is not None else asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.STDOUT,
                start_new_session=True,
                cwd=str(spec.profile_dir),
                env=env,
            )
        except (FileNotFoundError, PermissionError, OSError) as exc:
            raise RunnerError(f"cannot launch chrome binary {spec.chrome_path}: {exc}") from exc
        finally:
            if log_fh is not None:
                log_fh.close()  # the child owns its dup; drop our copy
        return ProcessHandle(pid=chrome_proc.pid, start_time=0, proc=chrome_proc, adopted=False)

    # --------------------------------------------------------------- ready
    async def ready(self, spec: InstanceSpec, handle: ProcessHandle, timeout: Optional[float] = None) -> tuple[bool, Optional[str]]:
        """Wait until the DevTools endpoint answers AND the listening socket is
        owned by handle.pid (an inconclusive owner lookup is accepted).
        Returns (True, None) or (False, problem text)."""
        timeout = float(self._config.chrome.start_timeout if timeout is None else timeout)
        deadline = time.monotonic() + max(0.0, timeout)
        while True:
            if not self.alive(handle):
                code = handle.proc.returncode if handle.proc is not None else None
                detail = "process exited early" if code is None else f"process exited early (code {code})"
                return False, detail
            try:
                await self.http.version(spec.port)
            except Exception:  # noqa: BLE001 - not up yet, keep polling
                pass
            else:
                owner = self._devtools_owner_pid(spec)
                if owner is None or owner == handle.pid:
                    return True, None
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return False, f"DevTools endpoint did not answer within {timeout:g}s"
            await asyncio.sleep(min(0.25, remaining))

    def _devtools_owner_pid(self, spec: InstanceSpec) -> Optional[int]:
        """Owner pid of the LISTEN socket on spec.port; None = inconclusive."""
        try:
            entries = sysinfo.read_tcp_tables(self._proc_root)
            usage = sysinfo.port_usage(entries, spec.port)
        except Exception:  # noqa: BLE001
            return None
        if not usage.listening or usage.listen_inode is None:
            return None  # table lag after HTTP answered -> accept
        try:
            owners = proc.socket_owner_pids({usage.listen_inode}, self._proc_root)
        except Exception:  # noqa: BLE001
            return None
        return owners.get(usage.listen_inode)

    # --------------------------------------------------------------- alive
    def alive(self, handle: ProcessHandle) -> bool:
        """Whether the Chrome main process identified by the handle is alive."""
        if handle.proc is not None:
            if handle.proc.returncode is not None:
                return False
            return proc.pid_alive(handle.pid, self._proc_root)
        if not proc.pid_alive(handle.pid, self._proc_root):
            return False
        if handle.start_time:
            start = proc.start_time(handle.pid, self._proc_root)
            if start is not None and start != handle.start_time:
                return False  # pid was reused by another process
        return True

    # ----------------------------------------------------------- terminate
    async def terminate(self, spec: InstanceSpec, handle: ProcessHandle, timeout: Optional[float] = None) -> None:
        """Stop the browser tree: Browser.close, then SIGTERM, then SIGKILL.
        Raises RunnerError only when something is still alive at the very end."""
        timeout = float(self._config.chrome.stop_timeout if timeout is None else timeout)
        sig_term = getattr(signal, "SIGTERM", 15)
        sig_kill = getattr(signal, "SIGKILL", 9)

        # 1) graceful: ask the browser to exit.
        try:
            ws_url = await self.http.browser_ws_url(spec.port)
            await cdp.browser_close(ws_url)
        except Exception:  # noqa: BLE001 - no endpoint / no websocket -> fine
            pass
        grace = min(10.0, max(0.0, timeout * 0.5))
        await self._wait_pids_gone({handle.pid}, grace)

        # 2) SIGTERM the whole tree (marker processes + descendants of main).
        tree = self._tree_pids(spec, handle.pid)
        proc.signal_pids(tree, sig_term)
        if not await self._wait_pids_gone(set(tree), 5.0):
            # 3) SIGKILL whatever survived.
            tree = self._tree_pids(spec, handle.pid)
            proc.signal_pids(tree, sig_kill)
            await self._wait_pids_gone(set(tree), 5.0)

        # Reap the child we spawned so asyncio does not warn about it.
        if handle.proc is not None and handle.proc.returncode is None:
            try:
                await asyncio.wait_for(handle.proc.wait(), timeout=5.0)
            except Exception:  # noqa: BLE001 - already reaped or unwatchable
                pass

        # 4) final sweep: anything carrying the marker must be gone.
        leftovers = [p for p in self._tree_pids(spec, handle.pid) if proc.pid_alive(p, self._proc_root)]
        if leftovers:
            proc.signal_pids(leftovers, sig_kill)  # one last hard sweep
            await self._wait_pids_gone(set(leftovers), 2.0)
            leftovers = [p for p in leftovers if proc.pid_alive(p, self._proc_root)]
        if leftovers:
            raise RunnerError(
                f"instance {spec.store}: chrome processes still alive after terminate: {leftovers[:8]}"
            )

    def _tree_pids(self, spec: InstanceSpec, main_pid: int) -> list[int]:
        """Main pid + descendants + every process carrying the profile marker."""
        pids = {main_pid}
        try:
            entries = proc.iter_proc(self._proc_root)
        except Exception:  # noqa: BLE001
            entries = []
        for entry in entries:
            if spec.profile_marker in entry.cmdline:
                pids.add(entry.pid)
        pids.update(proc.descendants(main_pid, entries))
        return sorted(pids)

    async def _wait_pids_gone(self, pids: set[int], timeout: float) -> bool:
        deadline = time.monotonic() + max(0.0, timeout)
        while True:
            if not any(proc.pid_alive(p, self._proc_root) for p in pids):
                return True
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return False
            await asyncio.sleep(min(0.1, remaining))

    # -------------------------------------------------------- find existing
    async def find_existing(self, spec: InstanceSpec) -> tuple[Optional[ProcessHandle], Optional[str]]:
        """Look for a Chrome already running with this profile (adoption).
        Never kills anything; returns (handle, None) or (None, problem text)."""
        try:
            entries = [e for e in proc.iter_proc(self._proc_root) if spec.profile_marker in e.cmdline]
        except Exception:  # noqa: BLE001
            entries = []
        if not entries:
            return None, None
        exact_port_flag = f"--remote-debugging-port={spec.port}"
        main: Optional[proc.ProcEntry] = None
        with_port: Optional[proc.ProcEntry] = None
        for entry in entries:
            for arg in entry.cmdline:
                if arg == exact_port_flag and main is None:
                    main = entry
                if arg.startswith("--remote-debugging-port") and with_port is None:
                    with_port = entry
        if main is None:
            main = with_port
        if main is None:
            main = min(entries, key=lambda e: e.pid)  # lowest pid as last resort
        # The DevTools endpoint must answer.
        try:
            await self.http.version(spec.port)
        except Exception:  # noqa: BLE001
            return None, (
                f"profile {spec.profile_dir} is in use by pid {main.pid} "
                f"but DevTools port {spec.port} is not answering"
            )
        # ... and must belong to that process (inconclusive lookup is accepted).
        owner = self._devtools_owner_pid(spec)
        if owner is not None and owner != main.pid:
            return None, (
                f"DevTools port {spec.port} is owned by pid {owner}, "
                f"not by the process using this profile (pid {main.pid})"
            )
        return ProcessHandle(pid=main.pid, start_time=main.start_time, adopted=True), None

    # ---------------------------------------------------------------- misc
    async def sweep_orphans(self, spec: InstanceSpec) -> int:
        """Kill leftover processes carrying the profile marker (after a crash
        or before a fresh launch). Returns how many were signalled."""
        try:
            entries = [e for e in proc.iter_proc(self._proc_root) if spec.profile_marker in e.cmdline]
        except Exception:  # noqa: BLE001
            return 0
        pids = [e.pid for e in entries]
        if not pids:
            return 0
        proc.signal_pids(pids, getattr(signal, "SIGTERM", 15))
        await self._wait_pids_gone(set(pids), 1.0)
        alive = [p for p in pids if proc.pid_alive(p, self._proc_root)]
        if alive:
            proc.signal_pids(alive, getattr(signal, "SIGKILL", 9))
            await self._wait_pids_gone(set(alive), 1.0)
        return len(pids)

    async def stats(self, spec: InstanceSpec, handle: Optional[ProcessHandle] = None) -> InstanceStats:
        """Live metrics of one instance; never raises (errors go into .error)."""
        result = InstanceStats(checked_at=time.time())
        running = handle is not None and self.alive(handle)
        main_pid = handle.pid if handle is not None else None
        if running and main_pid is not None:
            try:
                entries = proc.iter_proc(self._proc_root)
            except Exception:  # noqa: BLE001
                entries = []
            marker_pids = [e.pid for e in entries if spec.profile_marker in e.cmdline and e.pid != main_pid]
            seen = {main_pid}
            pids = [main_pid]
            for pid in [*proc.descendants(main_pid, entries), *marker_pids]:
                if pid not in seen:
                    seen.add(pid)
                    pids.append(pid)
            result.pid = main_pid
            result.pids = pids
            rss_total = pss_total = 0.0
            for pid in pids[:64]:  # cap the scan cost on pathological trees
                try:
                    rss, pss = proc.memory_mb(pid, self._proc_root)
                except Exception:  # noqa: BLE001
                    rss = pss = 0.0
                rss_total += rss
                # PSS is the meaningful number; fall back to RSS per process.
                pss_total += pss if pss > 0 else rss
            result.rss_mb = rss_total
            result.pss_mb = pss_total
        try:
            info = await self.http.version(spec.port)
            result.cdp_ok = True
            ws_url = info.get("webSocketDebuggerUrl") if isinstance(info, dict) else None
            result.ws_url = str(ws_url) if ws_url else None
            try:
                targets = await self.http.targets(spec.port)
                result.tab_count = len(cdp.page_targets(targets))
            except Exception:  # noqa: BLE001
                pass
        except Exception as exc:  # noqa: BLE001
            result.cdp_ok = False
            result.error = f"DevTools endpoint not answering: {exc}"
        if not running:
            result.pid = None
            result.pids = []
        # External CDP clients: client-side ESTABLISHED sockets to the port
        # that are not owned by this very process (our own HTTP probes).
        try:
            entries = sysinfo.read_tcp_tables(self._proc_root)
            usage = sysinfo.port_usage(entries, spec.port)
            clients = usage.client_established_inodes
            if clients:
                owners = proc.socket_owner_pids(set(clients), self._proc_root)
                mine = os.getpid()
                result.external_connections = sum(
                    1 for inode in clients if owners.get(inode) != mine
                )
            else:
                result.external_connections = 0
        except Exception:  # noqa: BLE001
            pass
        return result

    async def aclose(self) -> None:
        """Release the HTTP client if we own it."""
        if self._http is not None and self._owns_http:
            try:
                await self._http.aclose()
            except Exception:  # noqa: BLE001
                pass
            self._http = None
