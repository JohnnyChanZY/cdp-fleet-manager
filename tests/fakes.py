"""Duck-typed stand-ins for InstanceManager / LoginProber, shared by the daemon and API tests."""
from __future__ import annotations

from dataclasses import replace
from pathlib import Path
from typing import Any, Awaitable, Callable, Optional

from cdp_fleet.models import (
    InstanceSpec,
    InstanceState,
    InstanceStatus,
    LoginState,
    LoginStatus,
    ManagerEvent,
    ProbeResult,
    SystemStats,
)

# (store, port, autostart)
SPEC_TABLE = (("41", 9241, True), ("05", 9205, True), ("104", 9204, False))


def make_specs() -> list[InstanceSpec]:
    return [
        InstanceSpec(
            store=store,
            port=port,
            profile_dir=Path("/profiles") / f"jd{store}",
            lock_file=Path("/locks") / f"cdp-jd{store}.lock",
            chrome_path="/bin/chrome",
            autostart=autostart,
        )
        for store, port, autostart in SPEC_TABLE
    ]


class FakeManager:
    """Records every call and keeps just enough state for the daemon/API tests."""

    def __init__(self, specs: Optional[list[InstanceSpec]] = None) -> None:
        self.specs = specs if specs is not None else make_specs()
        self.states = {spec.store: InstanceState.STOPPED for spec in self.specs}
        self.login = {spec.store: LoginState(expected_shop_name=spec.expected_shop_name) for spec in self.specs}
        self.calls: list[tuple] = []
        self._callbacks: list[Callable[[ManagerEvent], Awaitable[None]]] = []
        self.system = SystemStats(mem_total_mb=8000, mem_available_mb=4000, mem_used_mb=4000, mem_usage_pct=50.0)
        self.memory_simulations: list[Optional[float]] = []

    def spec(self, store: str) -> InstanceSpec:
        for spec in self.specs:
            if spec.store == store:
                return spec
        raise KeyError(store)

    def has(self, store: str) -> bool:
        return any(spec.store == store for spec in self.specs)

    def get_login_state(self, store: str) -> LoginState:
        return replace(self.login[store])

    def set_login_state(self, store: str, state: LoginState) -> None:
        self.login[store] = replace(state)

    def status(self, store: str) -> InstanceStatus:
        spec = self.spec(store)
        return InstanceStatus(
            store=store,
            mode=spec.mode,
            state=self.states[store],
            desired_up=True,
            port=spec.port,
            profile_dir=str(spec.profile_dir),
            lock_file=str(spec.lock_file),
            login_state=self.get_login_state(store),
        )

    def statuses(self) -> list[InstanceStatus]:
        return [self.status(spec.store) for spec in self.specs]

    def system_stats(self) -> SystemStats:
        return self.system

    def on_event(self, callback: Callable[[ManagerEvent], Awaitable[None]]) -> None:
        self._callbacks.append(callback)

    async def emit(self, **kwargs: Any) -> None:
        event = ManagerEvent(**kwargs)
        for callback in list(self._callbacks):
            await callback(event)

    def mark_activity(self, store: str, source: str = "api") -> None:
        self.calls.append(("activity", store, source))

    async def start(self, store: str, *, reason: str = "user", wait: bool = True, timeout: Optional[float] = None) -> InstanceStatus:
        self.calls.append(("start", store, reason, wait, timeout))
        self.states[store] = InstanceState.RUNNING
        return self.status(store)

    async def stop(self, store: str, *, reason: str = "user", wait: bool = True, timeout: Optional[float] = None) -> InstanceStatus:
        self.calls.append(("stop", store, reason, wait, timeout))
        self.states[store] = InstanceState.STOPPED
        return self.status(store)

    async def restart(self, store: str, *, reason: str = "user", wait: bool = True, timeout: Optional[float] = None) -> InstanceStatus:
        self.calls.append(("restart", store, reason, wait, timeout))
        self.states[store] = InstanceState.RUNNING
        return self.status(store)

    async def start_all(self, *, scope: str = "persistent") -> list[InstanceStatus]:
        self.calls.append(("start_all", scope))
        return [await self.start(spec.store) for spec in self.specs if scope == "all" or spec.autostart]

    async def stop_all(self, *, reason: str = "user") -> list[InstanceStatus]:
        self.calls.append(("stop_all", reason))
        return [await self.stop(spec.store, reason=reason) for spec in self.specs]

    async def tick(self) -> None:
        self.calls.append(("tick",))

    async def refresh_metrics(self) -> list[InstanceStatus]:
        self.calls.append(("refresh_metrics",))
        return self.statuses()

    async def memory_guard_pass(self) -> SystemStats:
        self.calls.append(("guard",))
        return self.system

    async def adopt_existing(self) -> list[InstanceStatus]:
        self.calls.append(("adopt",))
        return []

    async def shutdown(self) -> None:
        self.calls.append(("shutdown",))

    def set_memory_simulation(self, usage_pct: Optional[float]) -> None:
        self.memory_simulations.append(usage_pct)


class FakeProber:
    """Returns scripted ProbeResults (a value, a callable, or an exception to raise)."""

    def __init__(self, results: Optional[dict[Any, Any]] = None) -> None:
        self.results = results or {}
        self.calls: list[int] = []

    async def probe(self, port: int, spec: Optional[InstanceSpec] = None) -> ProbeResult:
        self.calls.append(port)
        key = spec.store if spec is not None else port
        scripted = self.results.get(key, ProbeResult(LoginStatus.LOGGED_IN, shop_name="测试店"))
        if callable(scripted):
            scripted = scripted()
        if isinstance(scripted, BaseException):
            raise scripted
        return scripted

    async def aclose(self) -> None:
        return None
