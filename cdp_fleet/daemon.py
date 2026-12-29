"""cdp_fleet.daemon - wires the supervisor, the login prober and the alert hub together.

The daemon owns four background loops (all started from the FastAPI lifespan):

* supervisor pass every ``supervisor.tick_interval`` s  - crash detection / restarts / idle stops
* metrics refresh every ``metrics.interval`` s          - tabs, memory, CDP liveness, activity
* memory-guard pass every ``memory_guard.check_interval`` s
* login-state sweep every ``login_probe.interval`` s    - expiry detection + Feishu alerts
"""
from __future__ import annotations

import asyncio
import logging
import time
from typing import Any, Awaitable, Callable, Optional

from .alerter import AlertHub
from .config import AppConfig
from .models import (
    Alert,
    AlertKind,
    InstanceSpec,
    InstanceState,
    LoginState,
    LoginStatus,
    ManagerEvent,
    ProbeResult,
    SystemStats,
)
from .probe import PageGateway
from .models import InstanceState
from .probe import LoginProber, normalize_name
from .supervisor import InstanceManager

log = logging.getLogger("cdp_fleet.daemon")

# supervisor event kind -> (alert kind, level, AlertsConfig switch that enables it)
EVENT_ALERTS: dict[str, tuple[AlertKind, str, str]] = {
    "restart_failed": (AlertKind.START_FAILED, "warning", "alert_on_start_failed"),
    "crash_loop": (AlertKind.CRASH_LOOP, "critical", "alert_on_crash_loop"),
    "port_conflict": (AlertKind.PORT_CONFLICT, "critical", "alert_on_start_failed"),
    "guard_stop": (AlertKind.MEMORY_GUARD_STOP, "warning", "alert_on_guard"),
    "guard_resume": (AlertKind.MEMORY_GUARD_RESUME, "info", "alert_on_guard"),
}

_SIMULATABLE = tuple(status for status in LoginStatus if status is not LoginStatus.OFFLINE)

# Chinese headline per supervisor event; the supervisor's own (English) detail is kept in brackets.
EVENT_TITLES = {
    "restart_failed": "启动失败，正在退避重试",
    "crash_loop": "反复崩溃",
    "port_conflict": "实例无法接管",
    "guard_stop": "内存占用超阈值，实例已被守护停止",
    "guard_resume": "内存占用回落，实例可以重新启动",
}


class Daemon:
    """Long-running core behind the REST API (one instance per process)."""

    def __init__(
        self,
        config: AppConfig,
        *,
        manager: Optional[InstanceManager] = None,
        prober: Optional[LoginProber] = None,
        alert_hub: Optional[AlertHub] = None,
        clock: Callable[[], float] = time.time,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        self.config = config
        self.clock = clock
        self._sleep = sleep
        self.manager = manager if manager is not None else InstanceManager(config)
        self.prober = prober if prober is not None else LoginProber(config)
        self.alerts = alert_hub if alert_hub is not None else AlertHub.from_config(config)
        self._tasks: list[asyncio.Task] = []
        self._stopping = asyncio.Event()
        self._probe_busy: set[str] = set()
        self._simulations: dict[str, LoginStatus] = {}
        self.started_at: Optional[float] = None
        self.manager.on_event(self._on_manager_event)

    # ------------------------------------------------------------------ lifecycle

    async def start(self) -> None:
        """Adopt already-running shops, autostart the persistent ones, launch the loops."""
        await self.manager.adopt_existing()
        for spec in self.manager.specs:
            if spec.autostart:
                await self.manager.start(spec.store, reason="system", wait=False)
        interval = self.config.login_probe.interval
        self._tasks = [
            self._spawn("supervisor", self.config.supervisor.tick_interval, self.manager.tick),
            # 2026-12-11: janitor loop removed — running it in-process with the daemon
            # empirically drags the main process down (its gateway connection stalls the
            # daemon; the restart cycle ≈ its 120s period). Tab hygiene is fixed at the
            # source (read-only probes / lookup retries / single startup page); a
            # standalone-process janitor is the way if ever needed.
            # self._spawn("tab-janitor", 120.0, self.tab_janitor, initial_delay=30.0),
            self._spawn("metrics", self.config.metrics.interval, self.manager.refresh_metrics),
            self._spawn("memory-guard", self.config.memory_guard.check_interval, self._guard_pass),
            self._spawn(
                "login-probe",
                interval,
                self.probe_sweep,
                initial_delay=min(60, interval),
            ),
        ]
        self.started_at = self.clock()
        log.info(
            "daemon started: %d instance(s) configured, %d autostart",
            len(self.manager.specs),
            sum(1 for spec in self.manager.specs if spec.autostart),
        )

    async def shutdown(self) -> None:
        self._stopping.set()
        for task in self._tasks:
            task.cancel()
        if self._tasks:
            await asyncio.gather(*self._tasks, return_exceptions=True)
        self._tasks = []
        await self.manager.shutdown()
        await self.prober.aclose()
        log.info("daemon stopped")

    def _spawn(
        self,
        name: str,
        interval: float,
        fn: Callable[[], Awaitable[Any]],
        initial_delay: float = 0.0,
    ) -> asyncio.Task:
        return asyncio.create_task(self._loop(name, interval, fn, initial_delay), name=f"cdp-fleet-{name}")

    async def _loop(self, name: str, interval: float, fn: Callable[[], Awaitable[Any]], initial_delay: float) -> None:
        if initial_delay:
            await self._interruptible_sleep(initial_delay)
        while not self._stopping.is_set():
            try:
                await fn()
            except asyncio.CancelledError:
                raise
            except Exception:  # a failing pass must never kill its loop
                log.exception("%s pass failed", name)
            await self._interruptible_sleep(interval)

    async def _interruptible_sleep(self, seconds: float) -> None:
        try:
            await asyncio.wait_for(self._stopping.wait(), timeout=max(0.0, seconds))
        except asyncio.TimeoutError:
            pass

    async def _guard_pass(self) -> SystemStats:
        return await self.manager.memory_guard_pass()

    # ------------------------------------------------------------------ status helpers

    def system_stats(self) -> SystemStats:
        return self.manager.system_stats()

    async def set_memory_simulation(self, usage_pct: Optional[float]) -> SystemStats:
        """Test hook for the memory guard: fake WSL memory usage (None = back to real readings)."""
        self.manager.set_memory_simulation(usage_pct)
        return await self.manager.memory_guard_pass()

    # ------------------------------------------------------------------ login probing

    def simulation(self, store: str) -> Optional[LoginStatus]:
        return self._simulations.get(store)

    async def simulate_login(self, store: str, status: Optional[LoginStatus]) -> LoginState:
        """Force a login state for one shop (acceptance tests), or clear it with None.

        A probe runs immediately so the state change (and its alert) happens right away.
        """
        spec = self.manager.spec(store)
        if status is None:
            self._simulations.pop(store, None)
        elif status not in _SIMULATABLE:
            raise ValueError(f"status {status.value!r} cannot be simulated")
        else:
            self._simulations[store] = status
        await self.probe_store(spec)
        return self.manager.get_login_state(store)

    async def probe_sweep(self) -> dict[str, ProbeResult]:
        """Probe every configured instance once (instances are staggered)."""
        stagger = self.config.login_probe.stagger_seconds
        results: dict[str, ProbeResult] = {}
        for index, spec in enumerate(self.manager.specs):
            if index and stagger:
                await self._interruptible_sleep(stagger)
                if self._stopping.is_set():
                    break
            results[spec.store] = await self.probe_store(spec)
        return results

    async def tab_janitor(self) -> dict:
        """2026-12-11 页签清道夫：同 URL 去重（留 1）、about:blank 只留 1、总页签上限 6。

        防任何来源的页签爆炸（探针自建泄漏 / 崩溃会话恢复 / 采集脚本在
        /json/list 偶发空回包时重复开页）。全身异常兜底——清道夫绝不杀守护进程
        （2026-12-11 实锢：state() 笔误曾引发服务重启循环）。
        """
        closed: dict = {}
        try:
            gw = getattr(self, "_janitor_gw", None) or PageGateway()
            self._janitor_gw = gw
            for spec in self.manager.specs:
                try:
                    st = self.manager.status(spec.store)
                    if st.state != InstanceState.RUNNING:
                        continue
                    targets = await gw.page_targets(spec.port)
                except Exception:
                    continue
                pages = [t for t in targets if t.get("type") == "page"]
                seen: dict = {}
                kill: list = []
                for t in pages:
                    url = str(t.get("url") or "")
                    key = url if url else "__blank__"
                    seen[key] = seen.get(key, 0) + 1
                    if seen[key] > 1:
                        kill.append(t)
                if len(pages) - len(kill) > 6:
                    for t in pages[6:]:
                        if t not in kill:
                            kill.append(t)
                n = 0
                for t in kill:
                    try:
                        await gw.close_tab(spec.port, str(t.get("id")))
                        n += 1
                    except Exception:
                        pass
                if n:
                    closed[spec.store] = n
                    log.info("tab-janitor closed %d duplicate tab(s) on jd%s", n, spec.store)
        except Exception as exc:
            log.warning("tab-janitor pass skipped: %s", exc)
        return closed

    async def probe_store(self, spec: InstanceSpec) -> ProbeResult:
        """Probe one instance now and apply the result (skipped if a probe is already running)."""
        store = spec.store
        if store in self._probe_busy:
            return ProbeResult(self.manager.get_login_state(store).status)
        self._probe_busy.add(store)
        try:
            simulated = self._simulations.get(store)
            if simulated is not None:
                result = ProbeResult(simulated, error="simulated login state (acceptance test)")
            elif self.manager.status(store).state is not InstanceState.RUNNING:
                result = ProbeResult(LoginStatus.OFFLINE)
            else:
                try:
                    result = await self.prober.probe(spec.port, spec)
                except Exception as exc:  # the prober contract says "never raise" - guard anyway
                    result = ProbeResult(LoginStatus.UNKNOWN, error=f"probe crashed: {exc}")
            result = self._cross_check(result, spec)
            self._apply_probe(spec, result, simulated=simulated is not None)
            return result
        finally:
            self._probe_busy.discard(store)

    @staticmethod
    def _cross_check(result: ProbeResult, spec: InstanceSpec) -> ProbeResult:
        """The prober already compares the shop name; check it again so a wrong shop is never
        reported as healthy, whatever produced the result."""
        expected = spec.expected_shop_name
        if result.status is LoginStatus.LOGGED_IN and expected and result.shop_name:
            if normalize_name(expected) not in normalize_name(result.shop_name):
                return ProbeResult(LoginStatus.WRONG_ACCOUNT, shop_name=result.shop_name, url=result.url, selector=result.selector)
        return result

    def _apply_probe(self, spec: InstanceSpec, result: ProbeResult, *, simulated: bool) -> None:
        previous = self.manager.get_login_state(spec.store)
        unknown = result.status is LoginStatus.UNKNOWN
        consecutive = (previous.consecutive_unknown + 1) if unknown else 0
        state = LoginState(
            status=result.status,
            shop_name=result.shop_name,
            expected_shop_name=spec.expected_shop_name,
            url=result.url,
            selector=result.selector,
            checked_at=self.clock(),
            error=result.error,
            consecutive_unknown=consecutive,
            simulated=result.status.value if simulated else None,
        )
        self.manager.set_login_state(spec.store, state)
        asyncio.ensure_future(self._maybe_alert(spec, previous, state, simulated))

    async def _maybe_alert(self, spec: InstanceSpec, previous: LoginState, new: LoginState, simulated: bool) -> None:
        """Turn login-state transitions into alerts (real ones re-fire after the cooldown)."""
        store = spec.store
        settings = self.config.login_probe
        shop = new.shop_name or "未知店铺"
        # A simulated state alerts once, when it is entered; real ones alert on every probe
        # and rely on the alert hub cooldown to re-notify periodically.
        if simulated and previous.status is new.status and previous.simulated is not None:
            return
        if new.status is LoginStatus.EXPIRED:
            await self._fire(
                AlertKind.LOGIN_EXPIRED,
                f"店铺 {store}（{shop}）登录态已过期。请在该店铺的 Chrome 实例（CDP 端口 {spec.port}）重新登录。",
                store,
                "critical",
                simulated,
            )
        elif new.status is LoginStatus.WRONG_ACCOUNT:
            await self._fire(
                AlertKind.WRONG_ACCOUNT,
                f"店铺 {store} 当前登录的是「{new.shop_name}」，与预期「{spec.expected_shop_name}」不符（CDP 端口 {spec.port}）。",
                store,
                "critical",
                simulated,
            )
        elif new.status is LoginStatus.UNKNOWN and new.consecutive_unknown >= settings.unknown_alert_after:
            await self._fire(
                AlertKind.LOGIN_UNKNOWN,
                f"店铺 {store} 连续 {new.consecutive_unknown} 次无法识别登录态：{new.error or '未知原因'}"
                f"（可用 cdp-fleet calibrate {store} 校准店铺名选择器）。",
                store,
                "warning",
                simulated,
            )
        elif (
            new.status is LoginStatus.LOGGED_IN
            and previous.status in (LoginStatus.EXPIRED, LoginStatus.WRONG_ACCOUNT)
            and self.config.alerts.notify_recovered
        ):
            await self._fire(AlertKind.LOGIN_RECOVERED, f"店铺 {store} 登录态已恢复（{shop}）。", store, "info", False)

    # ------------------------------------------------------------------ manager events -> alerts

    async def _on_manager_event(self, event: ManagerEvent) -> None:
        logger = log.warning if event.level in ("warning", "critical") else log.info
        logger("event %s store=%s: %s", event.kind, event.store, event.message)
        mapping = EVENT_ALERTS.get(event.kind)
        if not mapping or not getattr(self.config.alerts, mapping[2]):
            return
        kind, level, _ = mapping
        prefix = f"店铺 {event.store}：" if event.store else ""
        title = EVENT_TITLES.get(event.kind, event.kind)
        await self._fire(kind, f"{prefix}{title}（{event.message}）", event.store, level, False)

    async def _fire(
        self,
        kind: AlertKind,
        text: str,
        store: Optional[str],
        level: str,
        simulated: bool,
    ) -> Optional[Alert]:
        if simulated and not text.startswith("【模拟】"):
            text = f"【模拟】{text}（模拟告警，用于验收测试）"  # stored text carries the marker too
        try:
            alert = await self.alerts.fire(kind, text, store=store, level=level, simulated=simulated)
        except Exception:  # alerting must never break the daemon
            log.exception("alert dispatch failed: %s", text)
            return None
        if alert is not None:
            log.warning("alert fired (%s) %s", alert.id, text)
        return alert
