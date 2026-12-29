"""cdp_fleet.supervisor - the fleet manager: lifecycle, guard, adoption, events.

InstanceManager is the object the daemon and REST API talk to. It owns one
Chrome instance per shop (through a ChromeRunner-shaped runner), supervises
them (crash restart, CDP-dead restart, on-demand idle stop, memory guard),
adopts browsers that are already running, and reports status.

Design rules:
  * one asyncio.Lock per instance guards all lifecycle operations; tick()
    simply skips instances whose lifecycle task is in progress;
  * stop wins over an in-flight start (desired_up is flipped first);
  * nothing in tick()/refresh_metrics()/memory_guard_pass() may raise: per
    instance errors are recorded in last_error and reported as events.
"""
from __future__ import annotations

import asyncio
import copy as _copy
import logging
import time
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable, Optional

from . import sysinfo
from .chrome import ChromeRunner, ProcessHandle, RunnerError
from .config import AppConfig
from .lock import InstanceLock, LockConflict
from .models import (
    InstanceMode,
    InstanceSpec,
    InstanceState,
    InstanceStats,
    InstanceStatus,
    LockInfo,
    LoginState,
    LoginStatus,
    ManagerEvent,
    SystemStats,
)

_log = logging.getLogger(__name__)

#: Event kind -> severity used by the daemon for logs and alerts.
EVENT_LEVELS = {
    "start": "info",
    "stop": "info",
    "crash": "warning",
    "restart_failed": "warning",
    "crash_loop": "critical",
    "port_conflict": "critical",
    "guard_stop": "warning",
    "guard_resume": "info",
    "idle_stop": "info",
    "hung": "warning",
}

#: Reasons that count as automatic restarts (bump the ``restarts`` counter).
AUTO_RESTART_REASONS = ("crash", "retry")


@dataclass
class _Inst:
    """Mutable runtime state of one instance."""

    spec: InstanceSpec
    lock: InstanceLock
    state: InstanceState = InstanceState.STOPPED
    desired_up: bool = False
    guard_hold: bool = False
    handle: Optional[ProcessHandle] = None
    started_at: Optional[float] = None
    stopped_by: Optional[str] = None
    last_error: Optional[str] = None
    restarts: int = 0
    adopted: bool = False
    last_seen_at: Optional[float] = None
    last_activity_at: Optional[float] = None
    login: LoginState = field(default_factory=LoginState)
    fail_times: list[float] = field(default_factory=list)  # failures inside the crash-loop window
    next_retry_at: Optional[float] = None
    crash_loop_fired: bool = False
    stats: Optional[InstanceStats] = None
    cdp_dead_since: Optional[float] = None
    task: Optional[asyncio.Task] = None
    lock_op: asyncio.Lock = field(default_factory=asyncio.Lock)


class InstanceManager:
    """Supervises the fleet of per-shop Chrome instances."""

    def __init__(
        self,
        config: AppConfig,
        *,
        runner: Optional[Any] = None,
        clock: Callable[[], float] = time.time,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        memory_reader: Optional[Callable[[], tuple[int, int]]] = None,
    ) -> None:
        self.config = config
        self._config = config  # alias used throughout the internal helpers
        self._clock = clock
        self._sleep = sleep
        self.runner = runner if runner is not None else ChromeRunner(config)
        self._memory_reader = memory_reader
        self._specs: list[InstanceSpec] = config.instance_specs()
        self._insts = [_Inst(spec=s, lock=InstanceLock(s, config.lock.mode, config.lock.conflict)) for s in self._specs]
        self._by_store = {inst.spec.store: inst for inst in self._insts}
        self._callbacks: list[Callable[[ManagerEvent], Awaitable[None]]] = []
        self._tasks: set[asyncio.Task] = set()
        self._stats_cache: Optional[SystemStats] = None
        self._sim_pct: Optional[float] = None
        self._shutting_down = False

    # ------------------------------------------------------------ lookups
    @property
    def specs(self) -> list[InstanceSpec]:
        return list(self._specs)

    def spec(self, store: str) -> InstanceSpec:
        return self._instance(store).spec

    def has(self, store: str) -> bool:
        try:
            self._instance(store)
        except KeyError:
            return False
        return True

    def _instance(self, store: str) -> _Inst:
        # Store ids are strings (possibly with leading zeros) and are never
        # int-converted: "05" and "5" are different shops.
        key = store.strip() if isinstance(store, str) else str(store)
        inst = self._by_store.get(key)
        if inst is None:
            raise KeyError(f"unknown store: {store!r}")
        return inst

    # ------------------------------------------------------------ events
    def on_event(self, callback: Callable[[ManagerEvent], Awaitable[None]]) -> None:
        """Register an async callback; it is invoked fire-and-forget."""
        self._callbacks.append(callback)

    def _emit(self, kind: str, message: str, store: Optional[str] = None, level: Optional[str] = None) -> None:
        event = ManagerEvent(
            kind=kind,
            message=message,
            store=store,
            level=level or EVENT_LEVELS.get(kind, "info"),
            time=self._clock(),
        )
        for callback in list(self._callbacks):
            try:
                asyncio.ensure_future(self._safe_callback(callback, event))
            except RuntimeError:  # no running loop; lifecycle ops are always async
                _log.warning("dropped %s event (no running loop): %s", kind, message)

    async def _safe_callback(self, callback: Callable[[ManagerEvent], Awaitable[None]], event: ManagerEvent) -> None:
        try:
            await callback(event)
        except Exception:  # noqa: BLE001 - a broken callback must not hurt the fleet
            _log.exception("event callback failed for %s event", event.kind)

    # ------------------------------------------------------ status surface
    def status(self, store: str) -> InstanceStatus:
        inst = self._instance(store)  # raises KeyError for unknown stores
        try:
            return self._build_status(inst)
        except Exception:  # noqa: BLE001 - status must never raise beyond KeyError
            _log.exception("failed to build status for store %s", store)
            return self._minimal_status(inst)

    def statuses(self) -> list[InstanceStatus]:
        out = []
        for inst in self._insts:
            try:
                out.append(self._build_status(inst))
            except Exception:  # noqa: BLE001
                _log.exception("failed to build status for store %s", inst.spec.store)
                out.append(self._minimal_status(inst))
        return out

    def _minimal_status(self, inst: _Inst) -> InstanceStatus:
        return InstanceStatus(
            store=inst.spec.store,
            mode=inst.spec.mode,
            state=inst.state,
            desired_up=inst.desired_up,
            port=inst.spec.port,
            profile_dir=str(inst.spec.profile_dir),
            lock_file=str(inst.spec.lock_file),
        )

    def _build_status(self, inst: _Inst) -> InstanceStatus:
        spec = inst.spec
        now = self._clock()
        stats = inst.stats
        active = (
            inst.state is InstanceState.RUNNING
            and inst.last_activity_at is not None
            and (now - inst.last_activity_at) <= self._config.ondemand.active_window
        )
        uptime = int(now - inst.started_at) if inst.state is InstanceState.RUNNING and inst.started_at is not None else None
        try:
            lock_info = inst.lock.observe()
        except Exception as exc:  # noqa: BLE001
            lock_info = LockInfo(path=str(spec.lock_file), mode=self.config.lock.mode, detail=f"observe failed: {exc}")
        return InstanceStatus(
            store=spec.store,
            mode=spec.mode,
            state=inst.state,
            desired_up=inst.desired_up,
            port=spec.port,
            profile_dir=str(spec.profile_dir),
            lock_file=str(spec.lock_file),
            pid=inst.handle.pid if inst.handle is not None else None,
            tabs=stats.tab_count if stats else None,
            memory_mb=stats.rss_mb if stats else None,
            login_state=_copy.copy(inst.login),
            last_seen_at=inst.last_seen_at,
            started_at=inst.started_at,
            uptime_s=uptime,
            restarts=inst.restarts,
            last_error=inst.last_error,
            stopped_by=inst.stopped_by,
            guard_hold=inst.guard_hold,
            active=active,
            last_activity_at=inst.last_activity_at,
            lock=lock_info,
            adopted=inst.adopted,
            headless=spec.headless,
            label=spec.label,
            ws_url=stats.ws_url if stats else None,
            rss_mb=stats.rss_mb if stats else None,
            pss_mb=stats.pss_mb if stats else None,
            process_count=len(stats.pids) if stats else 0,
        )

    # ------------------------------------------------------ activity / login
    def mark_activity(self, store: str, source: str = "api") -> None:
        """Record a touch of the instance (API call or observed CDP client)."""
        try:
            inst = self._instance(store)
        except KeyError:
            return  # unknown store: ignore, never raise from a touch
        inst.last_activity_at = self._clock()

    def set_login_state(self, store: str, state: LoginState) -> None:
        self._instance(store).login = _copy.copy(state)

    def get_login_state(self, store: str) -> LoginState:
        return _copy.copy(self._instance(store).login)

    # ------------------------------------------------------------ memory
    def set_memory_simulation(self, usage_pct: Optional[float]) -> None:
        """Force synthetic memory readings (percent used); None reverts to real."""
        self._sim_pct = None if usage_pct is None else float(usage_pct)
        self._stats_cache = None  # recompute so the flag takes effect immediately

    def _read_memory(self) -> tuple[int, int]:
        """(total_kb, available_kb); the simulated reader derives both from the
        real total (8192 MB when unreadable)."""
        if self._sim_pct is not None:
            pct = min(100.0, max(0.0, self._sim_pct))
            try:
                total_kb = sysinfo.read_meminfo().total_kb
            except Exception:  # noqa: BLE001
                total_kb = 8192 * 1024
            return int(total_kb), int(round(total_kb * (1.0 - pct / 100.0)))
        if self._memory_reader is not None:
            return self._memory_reader()
        info = sysinfo.read_meminfo()
        return info.total_kb, info.available_kb

    def _compute_stats(self) -> SystemStats:
        total_kb, available_kb = self._read_memory()
        used_kb = max(0, total_kb - available_kb)
        pct = (used_kb / total_kb * 100.0) if total_kb > 0 else 0.0
        guard = self._config.memory_guard
        return SystemStats(
            mem_total_mb=int(round(total_kb / 1024.0)),
            mem_available_mb=int(round(available_kb / 1024.0)),
            mem_used_mb=int(round(used_kb / 1024.0)),
            mem_usage_pct=pct,
            threshold_pct=guard.high_pct,
            resume_pct=guard.resume_pct,
            guard_active=guard.enabled and pct >= guard.high_pct,
            simulated=self._sim_pct is not None,
            checked_at=self._clock(),
        )

    def system_stats(self) -> SystemStats:
        if self._stats_cache is None:
            try:
                self._stats_cache = self._compute_stats()
            except Exception as exc:  # noqa: BLE001
                _log.warning("cannot read memory info: %s", exc)
                return SystemStats(checked_at=self._clock())
        return self._stats_cache

    # -------------------------------------------------------------- start
    async def start(self, store: str, *, reason: str = "user", wait: bool = True, timeout: Optional[float] = None) -> InstanceStatus:
        self._guard_shutdown()
        inst = self._instance(store)
        if reason not in AUTO_RESTART_REASONS:  # manual start resets failure tracking
            inst.restarts = 0
            inst.guard_hold = False
            inst.next_retry_at = None
            inst.fail_times.clear()
            inst.crash_loop_fired = False
        inst.desired_up = True
        inst.stopped_by = None
        inst.last_activity_at = self._clock()
        if wait:
            async with inst.lock_op:
                await self._start_locked(inst, reason=reason, timeout=timeout)
            return self._build_status(inst)
        self._spawn(inst, self._run_bg(inst, "start", reason, timeout))
        return self._build_status(inst)

    async def _start_locked(self, inst: _Inst, *, reason: str, timeout: Optional[float] = None) -> InstanceStatus:
        spec = inst.spec
        if inst.state is InstanceState.RUNNING and inst.handle is not None and self._runner_alive(inst.handle):
            return self._build_status(inst)  # already up, nothing to do
        if not inst.desired_up:
            return self._build_status(inst)  # a stop won the race before we began
        inst.state = InstanceState.STARTING
        inst.last_error = None
        try:
            inst.lock.acquire()
        except LockConflict as exc:
            self._on_start_failure(inst, f"lock conflict: {exc}")
            return self._build_status(inst)
        sweep = getattr(self.runner, "sweep_orphans", None)
        if sweep is not None:
            try:
                await sweep(spec)
            except Exception as exc:  # noqa: BLE001
                _log.warning("instance %s: orphan sweep failed: %s", spec.store, exc)
        try:
            handle = await self.runner.launch(spec)
        except Exception as exc:  # noqa: BLE001 - RunnerError or anything else
            self._release_lock_quiet(inst)
            self._on_start_failure(inst, str(exc) or repr(exc))
            return self._build_status(inst)
        inst.handle = handle
        ok, err = await self._runner_ready(spec, handle, timeout)
        if ok and not inst.desired_up:
            # A stop() flipped desired_up while we were launching: tear the
            # fresh process down again instead of emitting "start".
            await self._teardown_handle(inst, handle)
            self._release_lock_quiet(inst)
            inst.handle = None
            inst.state = InstanceState.STOPPED
            self._after_stop(inst)
            self._emit("stop", f"instance {spec.store} stopped (reason: {inst.stopped_by})", spec.store)
            return self._build_status(inst)
        if not ok:
            await self._teardown_handle(inst, handle)
            self._release_lock_quiet(inst)
            inst.handle = None
            self._on_start_failure(inst, err or "start failed")
            return self._build_status(inst)
        now = self._clock()
        inst.state = InstanceState.RUNNING
        inst.started_at = now
        inst.last_seen_at = now
        inst.last_activity_at = now
        inst.adopted = bool(getattr(handle, "adopted", False))
        inst.stopped_by = None
        inst.last_error = None
        inst.fail_times.clear()
        inst.next_retry_at = None
        inst.crash_loop_fired = False
        self._emit(
            "start",
            f"instance {spec.store} started (pid {handle.pid}, CDP port {spec.port}, reason: {reason})",
            spec.store,
        )
        return self._build_status(inst)

    def _on_start_failure(self, inst: _Inst, error: str) -> None:
        now = self._clock()
        n = self._record_failure(inst, now)
        delay = self._backoff_delay(inst, n)
        inst.state = InstanceState.ERROR
        inst.last_error = error
        inst.next_retry_at = now + delay
        self._emit("restart_failed", f"instance {inst.spec.store} start failed: {error}", inst.spec.store, "warning")

    # --------------------------------------------------------------- stop
    async def stop(self, store: str, *, reason: str = "user", wait: bool = True, timeout: Optional[float] = None) -> InstanceStatus:
        inst = self._instance(store)
        # The memory guard only parks persistent instances; tick() brings them
        # back once memory frees up (guard_resume clears guard_hold).
        keep_desired = reason == "guard" and inst.spec.mode is InstanceMode.PERSISTENT
        if not keep_desired:
            inst.desired_up = False
        if reason == "guard":
            inst.guard_hold = True
        else:
            inst.guard_hold = False  # an explicit stop cancels a pending guard resume
        inst.stopped_by = reason
        if wait:
            async with inst.lock_op:
                await self._stop_locked(inst, reason, timeout)
            return self._build_status(inst)
        self._spawn(inst, self._run_bg(inst, "stop", reason, timeout))
        return self._build_status(inst)

    async def _stop_locked(self, inst: _Inst, reason: str, timeout: Optional[float]) -> None:
        spec = inst.spec
        was_up = inst.state in (InstanceState.STARTING, InstanceState.RUNNING, InstanceState.STOPPING)
        if was_up and inst.handle is not None:
            inst.state = InstanceState.STOPPING
            await self._teardown_handle(inst, inst.handle)
            inst.handle = None
        inst.stopped_by = reason  # also covers tick-initiated stops (idle, guard)
        inst.state = InstanceState.STOPPED
        inst.next_retry_at = None
        self._release_lock_quiet(inst)
        if was_up:
            self._after_stop(inst)
            self._emit("stop", f"instance {spec.store} stopped (reason: {reason})", spec.store)

    def _after_stop(self, inst: _Inst) -> None:
        inst.login = LoginState(
            status=LoginStatus.OFFLINE,
            expected_shop_name=inst.spec.expected_shop_name,
            checked_at=self._clock(),
        )
        # The last poll's figures belong to a dead process: refresh_metrics
        # skips non-running instances, so leaving them here freezes stale
        # memory/tab/pid counts in the API and web UI forever.
        inst.stats = None

    async def _teardown_handle(self, inst: _Inst, handle: ProcessHandle) -> None:
        """Terminate the process tree and sweep leftovers; never raises."""
        try:
            await self.runner.terminate(inst.spec, handle)
        except Exception as exc:  # noqa: BLE001
            _log.warning("instance %s: terminate failed: %s", inst.spec.store, exc)
        sweep = getattr(self.runner, "sweep_orphans", None)
        if sweep is not None:
            try:
                await sweep(inst.spec)
            except Exception as exc:  # noqa: BLE001
                _log.warning("instance %s: orphan sweep failed: %s", inst.spec.store, exc)
        self._release_lock_quiet(inst)

    # ------------------------------------------------------------ restart
    async def restart(self, store: str, *, reason: str = "user", wait: bool = True, timeout: Optional[float] = None) -> InstanceStatus:
        self._guard_shutdown()
        inst = self._instance(store)
        inst.last_activity_at = self._clock()
        if wait:
            async with inst.lock_op:
                await self._restart_locked(inst, reason, timeout)
            return self._build_status(inst)
        self._spawn(inst, self._run_bg(inst, "restart", reason, timeout))
        return self._build_status(inst)

    async def _restart_locked(self, inst: _Inst, reason: str, timeout: Optional[float]) -> None:
        inst.desired_up = False
        await self._stop_locked(inst, reason, timeout)
        if reason not in AUTO_RESTART_REASONS:
            inst.restarts = 0
            inst.guard_hold = False
            inst.next_retry_at = None
            inst.fail_times.clear()
            inst.crash_loop_fired = False
        inst.desired_up = True
        inst.stopped_by = None
        await self._start_locked(inst, reason=reason, timeout=timeout)

    # ---------------------------------------------------------- start/stop all
    async def start_all(self, *, scope: str = "persistent") -> list[InstanceStatus]:
        """Start several instances concurrently ("persistent" = autostart specs,
        "all" = every spec) and return their statuses once they settled."""
        self._guard_shutdown()
        if scope == "persistent":
            selected = [s for s in self._specs if s.autostart]
        elif scope == "all":
            selected = list(self._specs)
        else:
            raise ValueError(f"unknown start_all scope: {scope!r}")
        results = await asyncio.gather(
            *(self.start(s.store, reason="user", wait=True) for s in selected),
            return_exceptions=True,
        )
        out: list[InstanceStatus] = []
        for spec, result in zip(selected, results):
            if isinstance(result, BaseException):
                _log.warning("start_all: instance %s failed: %s", spec.store, result)
            out.append(result if isinstance(result, InstanceStatus) else self.status(spec.store))
        return out

    async def stop_all(self, *, reason: str = "user") -> list[InstanceStatus]:
        results = await asyncio.gather(
            *(self.stop(s.store, reason=reason, wait=True) for s in self._specs),
            return_exceptions=True,
        )
        for spec, result in zip(self._specs, results):
            if isinstance(result, BaseException):
                _log.warning("stop_all: instance %s failed: %s", spec.store, result)
        return self.statuses()

    # --------------------------------------------------------------- tick
    async def tick(self) -> None:
        """One supervisor pass: crash detection, retries, cdp-dead, idle stops."""
        now = self._clock()
        for inst in self._insts:
            try:
                if inst.lock_op.locked() or (inst.task is not None and not inst.task.done()):
                    continue  # a lifecycle operation is in progress
                async with inst.lock_op:
                    await self._tick_one(inst, now)
            except Exception as exc:  # noqa: BLE001 - one broken instance must not kill the loop
                _log.exception("supervisor pass failed for store %s", inst.spec.store)
                inst.last_error = f"supervisor pass failed: {exc}"

    async def _tick_one(self, inst: _Inst, now: float) -> None:
        spec = inst.spec
        if inst.state is InstanceState.RUNNING and inst.handle is not None:
            if not self._runner_alive(inst.handle):
                if not inst.desired_up:
                    return  # a stop is (about to be) in flight; it will converge
                await self._handle_unexpected_exit(inst)
                return
            # CDP-dead detection, based on the last refresh_metrics() snapshot.
            stats = inst.stats
            if stats is not None and not stats.cdp_ok:
                if inst.cdp_dead_since is None:
                    inst.cdp_dead_since = now
                elif now - inst.cdp_dead_since >= self._config.supervisor.cdp_dead_after:
                    if not inst.desired_up:
                        return
                    await self._handle_cdp_dead(inst)
                    return
            else:
                inst.cdp_dead_since = None
            # On-demand idle stop.
            if (
                spec.mode is InstanceMode.ONDEMAND
                and inst.last_activity_at is not None
                and now - inst.last_activity_at > spec.idle_ttl
                and not self._observe_lock(inst).held_by_other
            ):
                inst.desired_up = False  # an idle-stopped instance stays down
                self._emit("idle_stop", f"instance {spec.store} idle for {spec.idle_ttl}s, stopping", spec.store)
                await self._stop_locked(inst, "idle", None)
            return
        if inst.state is InstanceState.ERROR:
            if inst.desired_up and inst.next_retry_at is not None and now >= inst.next_retry_at:
                inst.restarts += 1  # automatic retry
                await self._start_locked(inst, reason="retry")
            return
        if inst.state is InstanceState.STOPPED:
            # Instances parked by the memory guard come back here once the
            # guard cleared their hold (desired_up stayed True).
            if inst.desired_up and not inst.guard_hold and inst.next_retry_at is None:
                await self._start_locked(inst, reason="guard_resume")

    async def _handle_unexpected_exit(self, inst: _Inst) -> None:
        spec = inst.spec
        pid = inst.handle.pid if inst.handle is not None else None
        self._emit("crash", f"instance {spec.store} crashed (pid {pid})", spec.store, "warning")
        await self._teardown_handle(inst, inst.handle)
        inst.handle = None
        inst.cdp_dead_since = None
        now = self._clock()
        n = self._record_failure(inst, now)
        delay = self._backoff_delay(inst, n)
        if delay <= 0:
            inst.restarts += 1  # automatic restart right away (same tick)
            await self._start_locked(inst, reason="crash")
        else:
            inst.state = InstanceState.ERROR
            inst.last_error = "chrome process exited unexpectedly"
            inst.next_retry_at = now + delay

    async def _handle_cdp_dead(self, inst: _Inst) -> None:
        spec = inst.spec
        dead_for = int(self._clock() - (inst.cdp_dead_since or self._clock()))
        self._emit(
            "hung",
            f"instance {spec.store} is hung: DevTools port {spec.port} dead for {dead_for}s, restarting",
            spec.store,
            "warning",
        )
        inst.cdp_dead_since = None
        await self._teardown_handle(inst, inst.handle)
        inst.handle = None
        now = self._clock()
        n = self._record_failure(inst, now)
        delay = self._backoff_delay(inst, n)
        if delay <= 0:
            inst.restarts += 1
            await self._start_locked(inst, reason="crash")
        else:
            inst.state = InstanceState.ERROR
            inst.last_error = f"DevTools endpoint dead for {dead_for}s"
            inst.next_retry_at = now + delay

    def _record_failure(self, inst: _Inst, now: float) -> int:
        """Count a failure inside the crash-loop window; emit crash_loop once."""
        window = self._config.supervisor.crash_loop_window
        inst.fail_times.append(now)
        inst.fail_times = [t for t in inst.fail_times if now - t <= window]
        n = len(inst.fail_times)
        threshold = self._config.supervisor.crash_loop_threshold
        if n >= threshold and not inst.crash_loop_fired:
            inst.crash_loop_fired = True
            self._emit(
                "crash_loop",
                f"instance {inst.spec.store} is crash-looping ({n} failures within {window}s)",
                inst.spec.store,
                "critical",
            )
        elif n < threshold:
            inst.crash_loop_fired = False
        return n

    def _backoff_delay(self, inst: _Inst, n: int) -> float:
        backoff = list(self._config.supervisor.restart_backoff) or [0.0]
        index = min(max(n - 1, 0), len(backoff) - 1)
        return float(backoff[index])

    # ------------------------------------------------------ refresh metrics
    async def refresh_metrics(self) -> list[InstanceStatus]:
        """Update per-instance process/CDP metrics; never raises."""
        for inst in self._insts:
            try:
                if inst.state is not InstanceState.RUNNING or inst.handle is None:
                    continue
                if inst.lock_op.locked():
                    continue
                stats = await self.runner.stats(inst.spec, inst.handle)
                inst.stats = stats
                if stats.cdp_ok:
                    inst.last_seen_at = self._clock()
                    inst.cdp_dead_since = None
                elif inst.cdp_dead_since is None:
                    inst.cdp_dead_since = self._clock()
                if stats.external_connections > 0:
                    inst.last_activity_at = self._clock()
            except Exception as exc:  # noqa: BLE001
                _log.warning("metrics refresh failed for store %s: %s", inst.spec.store, exc)
        return self.statuses()

    # --------------------------------------------------------- memory guard
    async def memory_guard_pass(self) -> SystemStats:
        """Read memory, cache SystemStats, stop ONE inactive instance when the
        high watermark is reached, release holds at/below the resume level."""
        try:
            stats = self._compute_stats()
        except Exception as exc:  # noqa: BLE001
            _log.warning("memory guard: cannot read memory: %s", exc)
            return self.system_stats()
        self._stats_cache = stats
        guard = self._config.memory_guard
        if not guard.enabled:
            return stats
        if stats.mem_usage_pct >= guard.high_pct:
            inst = self._pick_guard_candidate()
            if inst is not None:
                await self.stop(inst.spec.store, reason="guard", wait=True)
                self._emit(
                    "guard_stop",
                    f"memory guard stopped instance {inst.spec.store} "
                    f"(memory usage {stats.mem_usage_pct:.1f}% >= {guard.high_pct:.0f}%)",
                    inst.spec.store,
                    "warning",
                )
        elif stats.mem_usage_pct <= guard.resume_pct:
            held = [i for i in self._insts if i.guard_hold]
            if held:
                for i in held:
                    i.guard_hold = False
                names = ", ".join(i.spec.store for i in held)
                self._emit(
                    "guard_resume",
                    f"memory usage back to {stats.mem_usage_pct:.1f}%: instances {names} may start again",
                    None,
                    "info",
                )
        return stats

    def _pick_guard_candidate(self) -> Optional[_Inst]:
        """One still-RUNNING inactive instance: on-demand first, then persistent
        (when enabled), oldest activity first (None counts as oldest)."""
        now = self._clock()
        window = self._config.ondemand.active_window

        def is_active(inst: _Inst) -> bool:
            if inst.last_activity_at is not None and now - inst.last_activity_at <= window:
                return True
            if inst.stats is not None and inst.stats.external_connections > 0:
                return True
            return self._observe_lock(inst).held_by_other  # honor mode: in use

        def sort_key(inst: _Inst) -> float:
            return inst.last_activity_at if inst.last_activity_at is not None else float("-inf")

        ordered = sorted((i for i in self._insts if i.spec.mode is InstanceMode.ONDEMAND), key=sort_key)
        if self._config.memory_guard.include_persistent:
            ordered += sorted((i for i in self._insts if i.spec.mode is InstanceMode.PERSISTENT), key=sort_key)
        for inst in ordered:
            if (
                inst.state is InstanceState.RUNNING
                and inst.handle is not None
                and not inst.guard_hold
                and not is_active(inst)
            ):
                return inst
        return None

    # ------------------------------------------------------------- adoption
    async def adopt_existing(self) -> list[InstanceStatus]:
        """Adopt Chrome processes that are already running (after a manager
        restart). Never kills anything."""
        for inst in self._insts:
            try:
                handle, problem = await self._runner_find_existing(inst.spec)
                now = self._clock()
                if handle is not None:
                    inst.handle = handle
                    inst.state = InstanceState.RUNNING
                    inst.adopted = True
                    inst.desired_up = True
                    inst.started_at = now
                    inst.last_seen_at = now
                    inst.last_activity_at = now
                    inst.stopped_by = None
                    inst.last_error = None
                    inst.restarts = 0
                    if self.config.lock.mode != "honor":
                        try:
                            inst.lock.acquire()
                        except LockConflict:
                            pass  # someone else holds it; we still adopted the browser
                    self._emit(
                        "start",
                        f"instance {inst.spec.store} adopted (pid {handle.pid}, CDP port {inst.spec.port})",
                        inst.spec.store,
                    )
                elif problem:
                    inst.state = InstanceState.ERROR
                    inst.last_error = problem
                    inst.desired_up = False
                    self._emit("port_conflict", problem, inst.spec.store, "critical")
            except Exception as exc:  # noqa: BLE001
                _log.warning("adoption failed for store %s: %s", inst.spec.store, exc)
        return self.statuses()

    # ------------------------------------------------------------ shutdown
    async def shutdown(self) -> None:
        """Stop background work, optionally stop all instances, release locks."""
        self._shutting_down = True
        pending = [inst.task for inst in self._insts if inst.task is not None and not inst.task.done()]
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)
        if self._config.supervisor.shutdown_stop_instances:
            await asyncio.gather(
                *(self.stop(s.store, reason="system", wait=True) for s in self._specs),
                return_exceptions=True,
            )
        for inst in self._insts:
            try:
                inst.lock.release()
            except Exception:  # noqa: BLE001
                pass

    # -------------------------------------------------------------- helpers
    def _guard_shutdown(self) -> None:
        if self._shutting_down:
            raise RuntimeError("manager is shutting down")

    def _spawn(self, inst: _Inst, coro) -> None:
        task = asyncio.ensure_future(coro)
        inst.task = task
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def _run_bg(self, inst: _Inst, action: str, reason: str, timeout: Optional[float]) -> None:
        try:
            async with inst.lock_op:
                if action == "start":
                    await self._start_locked(inst, reason=reason, timeout=timeout)
                elif action == "stop":
                    await self._stop_locked(inst, reason, timeout)
                elif action == "restart":
                    await self._restart_locked(inst, reason, timeout)
        except Exception as exc:  # noqa: BLE001
            _log.exception("background %s of instance %s failed", action, inst.spec.store)
            inst.last_error = f"background {action} failed: {exc}"
            if action in ("start", "restart"):
                self._emit(
                    "restart_failed",
                    f"instance {inst.spec.store} {action} failed: {exc}",
                    inst.spec.store,
                    "warning",
                )

    def _runner_alive(self, handle: ProcessHandle) -> bool:
        try:
            return bool(self.runner.alive(handle))
        except Exception:  # noqa: BLE001 - assume alive rather than kill on a false positive
            _log.warning("runner.alive(%s) raised", getattr(handle, "pid", "?"), exc_info=True)
            return True

    async def _runner_ready(self, spec: InstanceSpec, handle: ProcessHandle, timeout: Optional[float]) -> tuple[bool, Optional[str]]:
        try:
            return await self.runner.ready(spec, handle, timeout)
        except Exception as exc:  # noqa: BLE001
            return False, f"ready check failed: {exc}"

    async def _runner_find_existing(self, spec: InstanceSpec) -> tuple[Optional[ProcessHandle], Optional[str]]:
        try:
            handle, problem = await self.runner.find_existing(spec)
        except Exception as exc:  # noqa: BLE001
            return None, f"adoption check failed: {exc}"
        return handle, problem

    def _observe_lock(self, inst: _Inst) -> LockInfo:
        try:
            return inst.lock.observe()
        except Exception as exc:  # noqa: BLE001
            return LockInfo(
                path=str(inst.spec.lock_file),
                mode=self.config.lock.mode,
                detail=f"observe failed: {exc}",
            )

    def _release_lock_quiet(self, inst: _Inst) -> None:
        try:
            inst.lock.release()
        except Exception:  # noqa: BLE001
            pass
