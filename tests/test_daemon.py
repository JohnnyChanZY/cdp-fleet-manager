"""Tests for cdp_fleet.daemon: login-state transitions -> alerts, simulation, manager events, lifecycle."""
from __future__ import annotations

import asyncio
import unittest
from typing import Any

from cdp_fleet.alerter import AlertHub
from cdp_fleet.config import AppConfig
from cdp_fleet.daemon import Daemon
from cdp_fleet.models import AlertKind, InstanceState, LoginStatus, ProbeResult

from fakes import FakeManager, FakeProber

NOW = 1_700_000_000.0


def make_config(**overrides: Any) -> AppConfig:
    data: dict[str, Any] = {
        "instances": [
            {"store": "41", "port": 9241, "expected_shop_name": "星翼"},
            {"store": "05", "port": 9205},
        ],
        "alerts": {"cooldown_minutes": 30},
    }
    data.update(overrides)
    return AppConfig.model_validate(data)


def make_daemon(config: AppConfig | None = None, results: dict | None = None):
    config = config or make_config()
    manager = FakeManager(config.instance_specs())
    hub = AlertHub()
    prober = FakeProber(results)
    daemon = Daemon(config, manager=manager, prober=prober, alert_hub=hub, clock=lambda: NOW)
    return daemon, manager, prober, hub


async def settle() -> None:
    """Let fire-and-forget alert tasks finish."""
    for _ in range(10):
        await asyncio.sleep(0)


def kinds(hub: AlertHub) -> list[str]:
    """Alert kinds, oldest first (the hub itself returns newest first)."""
    return [alert.kind for alert in reversed(hub.recent())]


NO_EXPECTED_NAME = {"instances": [{"store": "41", "port": 9241}, {"store": "05", "port": 9205}]}


class ProbeTests(unittest.IsolatedAsyncioTestCase):
    async def test_probe_stores_result_and_counts_unknown_rounds(self):
        daemon, manager, prober, hub = make_daemon(results={"41": ProbeResult(LoginStatus.UNKNOWN, error="page blank")})
        manager.states["41"] = InstanceState.RUNNING
        spec = manager.spec("41")
        for expected in (1, 2, 3):
            await daemon.probe_store(spec)
            await settle()
            state = manager.get_login_state("41")
            self.assertIs(state.status, LoginStatus.UNKNOWN)
            self.assertEqual(state.consecutive_unknown, expected)
        self.assertEqual(state.checked_at, NOW)
        self.assertEqual(state.expected_shop_name, "星翼")
        self.assertEqual(state.error, "page blank")
        self.assertEqual(kinds(hub), ["login_unknown"])  # fires once the threshold is reached

        prober.results["41"] = ProbeResult(LoginStatus.LOGGED_IN, shop_name="星翼旗舰店")
        await daemon.probe_store(spec)
        state = manager.get_login_state("41")
        self.assertIs(state.status, LoginStatus.LOGGED_IN)
        self.assertEqual(state.shop_name, "星翼旗舰店")
        self.assertEqual(state.consecutive_unknown, 0)

    async def test_expired_alert_is_critical_and_recovers(self):
        daemon, manager, prober, hub = make_daemon(results={"41": ProbeResult(LoginStatus.EXPIRED, url="https://passport.jd.com/x")})
        manager.states["41"] = InstanceState.RUNNING
        spec = manager.spec("41")
        await daemon.probe_store(spec)
        await settle()
        alert = hub.recent()[0]
        self.assertEqual(alert.kind, AlertKind.LOGIN_EXPIRED.value)
        self.assertEqual(alert.level, "critical")
        self.assertEqual(alert.store, "41")
        self.assertFalse(alert.simulated)
        self.assertIn("9241", alert.text)

        await daemon.probe_store(spec)  # still expired: the cooldown keeps it quiet
        await settle()
        self.assertEqual(kinds(hub), ["login_expired"])

        prober.results["41"] = ProbeResult(LoginStatus.LOGGED_IN, shop_name="星翼")
        await daemon.probe_store(spec)
        await settle()
        self.assertEqual(kinds(hub), ["login_expired", "login_recovered"])

    async def test_wrong_account(self):
        daemon, manager, prober, hub = make_daemon(results={"41": ProbeResult(LoginStatus.LOGGED_IN, shop_name="别家店")})
        manager.states["41"] = InstanceState.RUNNING
        await daemon.probe_store(manager.spec("41"))
        await settle()
        self.assertIs(manager.get_login_state("41").status, LoginStatus.WRONG_ACCOUNT)
        self.assertEqual(kinds(hub), ["wrong_account"])

    async def test_expected_name_matches_after_normalisation(self):
        daemon, manager, prober, hub = make_daemon(results={"41": ProbeResult(LoginStatus.LOGGED_IN, shop_name=" 星翼 旗舰店 ")})
        manager.states["41"] = InstanceState.RUNNING
        await daemon.probe_store(manager.spec("41"))
        await settle()
        self.assertIs(manager.get_login_state("41").status, LoginStatus.LOGGED_IN)
        self.assertEqual(hub.recent(), [])

    async def test_stopped_instance_reports_offline_without_probing(self):
        daemon, manager, prober, hub = make_daemon()
        result = await daemon.probe_store(manager.spec("41"))
        self.assertIs(result.status, LoginStatus.OFFLINE)
        self.assertEqual(prober.calls, [])
        self.assertEqual(hub.recent(), [])

    async def test_prober_exception_becomes_unknown(self):
        daemon, manager, prober, hub = make_daemon(results={"41": RuntimeError("boom")})
        manager.states["41"] = InstanceState.RUNNING
        result = await daemon.probe_store(manager.spec("41"))
        self.assertIs(result.status, LoginStatus.UNKNOWN)
        self.assertIn("probe crashed", result.error or "")

    async def test_simulation_alerts_once_and_clears(self):
        daemon, manager, prober, hub = make_daemon(make_config(**NO_EXPECTED_NAME))
        manager.states["41"] = InstanceState.RUNNING
        state = await daemon.simulate_login("41", LoginStatus.EXPIRED)
        await settle()
        self.assertIs(state.status, LoginStatus.EXPIRED)
        self.assertEqual(state.simulated, "expired")
        alert = hub.recent()[0]
        self.assertTrue(alert.simulated)
        self.assertIn("模拟", alert.text)

        await daemon.probe_store(manager.spec("41"))  # no second alert while the simulation persists
        await settle()
        self.assertEqual(kinds(hub), ["login_expired"])

        with self.assertRaises(ValueError):
            await daemon.simulate_login("41", LoginStatus.OFFLINE)

        state = await daemon.simulate_login("41", None)  # back to the real probe
        await settle()
        self.assertIs(state.status, LoginStatus.LOGGED_IN)
        self.assertIsNone(state.simulated)
        self.assertEqual(kinds(hub), ["login_expired", "login_recovered"])
        self.assertIsNone(daemon.simulation("41"))

    async def test_sweep_probes_every_instance(self):
        daemon, manager, prober, hub = make_daemon(make_config(**NO_EXPECTED_NAME))
        manager.states["41"] = InstanceState.RUNNING
        results = await daemon.probe_sweep()
        self.assertEqual(sorted(results), ["05", "41"])
        self.assertIs(results["05"].status, LoginStatus.OFFLINE)
        self.assertIs(results["41"].status, LoginStatus.LOGGED_IN)


class EventTests(unittest.IsolatedAsyncioTestCase):
    async def test_manager_events_become_alerts(self):
        daemon, manager, prober, hub = make_daemon()
        await manager.emit(kind="crash_loop", store="41", message="反复崩溃", level="critical")
        await manager.emit(kind="start", store="41", message="已启动", level="info")
        await manager.emit(kind="guard_stop", store="05", message="内存超阈值", level="warning")
        await settle()
        self.assertEqual(kinds(hub), ["crash_loop", "memory_guard_stop"])
        self.assertTrue(hub.recent()[-1].text.startswith("店铺 41："))  # newest first => last is the oldest
        self.assertEqual(hub.recent()[-1].level, "critical")

    async def test_alert_switches_are_respected(self):
        config = make_config(alerts={"alert_on_guard": False, "alert_on_start_failed": False, "cooldown_minutes": 30})
        daemon, manager, prober, hub = make_daemon(config)
        await manager.emit(kind="guard_stop", store="05", message="x", level="warning")
        await manager.emit(kind="restart_failed", store="41", message="y", level="warning")
        await manager.emit(kind="crash_loop", store="41", message="z", level="critical")
        await settle()
        self.assertEqual(kinds(hub), ["crash_loop"])

    async def test_memory_simulation_passthrough(self):
        daemon, manager, prober, hub = make_daemon()
        system = await daemon.set_memory_simulation(85.0)
        self.assertEqual(manager.memory_simulations, [85.0])
        self.assertEqual(system.mem_usage_pct, 50.0)
        await daemon.set_memory_simulation(None)
        self.assertEqual(manager.memory_simulations, [85.0, None])


class LifecycleTests(unittest.IsolatedAsyncioTestCase):
    async def test_start_adopts_autostarts_and_shutdown_stops(self):
        config = make_config(instances=[{"store": "41", "port": 9241}, {"store": "104", "port": 9204, "mode": "ondemand"}])
        daemon, manager, prober, hub = make_daemon(config)
        await asyncio.wait_for(daemon.start(), 5)
        try:
            await asyncio.sleep(0.05)
            started = [call[1] for call in manager.calls if call[0] == "start"]
            self.assertEqual(started, ["41"])  # on-demand instances wait for a request
            self.assertIn(("adopt",), manager.calls)
            self.assertTrue(any(call[0] == "tick" for call in manager.calls))
            self.assertTrue(any(call[0] == "guard" for call in manager.calls))
            self.assertTrue(any(call[0] == "refresh_metrics" for call in manager.calls))
            self.assertIsNotNone(daemon.started_at)
        finally:
            await asyncio.wait_for(daemon.shutdown(), 5)
        self.assertEqual(manager.calls[-1], ("shutdown",))
        self.assertEqual([task.done() for task in daemon._tasks], [])  # loops cleared

    async def test_loop_survives_a_failing_pass(self):
        daemon, manager, prober, hub = make_daemon()
        boom = {"on": False}

        original_tick = manager.tick

        async def flaky_tick():
            if boom["on"]:
                raise RuntimeError("pass failed")
            await original_tick()

        manager.tick = flaky_tick
        await asyncio.wait_for(daemon.start(), 5)
        try:
            boom["on"] = True
            await asyncio.sleep(1.3)  # supervisor interval is 1 s
            boom["on"] = False
            await asyncio.sleep(1.3)
            ticks = sum(1 for call in manager.calls if call[0] == "tick")
            self.assertGreaterEqual(ticks, 1)  # the loop is still alive after the crash
        finally:
            await asyncio.wait_for(daemon.shutdown(), 5)


if __name__ == "__main__":
    unittest.main()
