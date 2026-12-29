"""Tests for cdp_fleet.supervisor.InstanceManager with a fake runner and clock.

The FakeRunner implements the ChromeRunner interface; the FakeClock makes time
advance instantly so backoff, idle stops and the crash-loop window are
deterministic. All tests run on any platform.
"""
from __future__ import annotations

import asyncio
import tempfile
import unittest
from pathlib import Path
from typing import Optional

from cdp_fleet.chrome import ProcessHandle
from cdp_fleet.config import (
    AppConfig,
    ChromeConfig,
    InstanceConfig,
    LockConfig,
    MemoryGuardConfig,
    OnDemandConfig,
    PathsConfig,
    ServerConfig,
    SupervisorConfig,
)
from cdp_fleet.models import (
    InstanceMode,
    InstanceState,
    InstanceStats,
    InstanceStatus,
    LoginState,
    LoginStatus,
    ManagerEvent,
)
from cdp_fleet.supervisor import InstanceManager


class FakeClock:
    """Controllable clock; sleep() advances time instantly."""

    def __init__(self, now: float = 1000.0) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds

    async def sleep(self, seconds: float) -> None:
        self.now += seconds


class FakeProc:
    def __init__(self, pid: int) -> None:
        self.pid = pid
        self.returncode: Optional[int] = None


class FakeRunner:
    """Implements the ChromeRunner interface over in-memory fake processes."""

    def __init__(self) -> None:
        self.procs: dict[int, FakeProc] = {}
        self._seq = 100
        self.launched: list[str] = []
        self.terminated: list[int] = []
        self.swept: list[str] = []
        self.ready_error: Optional[str] = None
        self.block_ready = False
        self.ready_gate: Optional[asyncio.Event] = None
        self.ready_entered: Optional[asyncio.Event] = None
        self.cdp_ok = True
        self.external_connections = 0
        self.existing: dict[str, tuple] = {}

    async def launch(self, spec) -> ProcessHandle:
        self._seq += 1
        proc = FakeProc(self._seq)
        self.procs[self._seq] = proc
        self.launched.append(spec.store)
        return ProcessHandle(pid=self._seq, proc=proc)

    async def ready(self, spec, handle, timeout=None):
        if self.block_ready:
            if self.ready_entered is not None:
                self.ready_entered.set()
            if self.ready_gate is not None:
                await self.ready_gate.wait()
        if self.ready_error:
            return False, self.ready_error
        return True, None

    def alive(self, handle: ProcessHandle) -> bool:
        proc = self.procs.get(handle.pid)
        return proc is not None and proc.returncode is None

    async def terminate(self, spec, handle, timeout=None) -> None:
        proc = self.procs.get(handle.pid)
        if proc is not None and proc.returncode is None:
            proc.returncode = 0
        self.terminated.append(handle.pid)

    async def find_existing(self, spec):
        return self.existing.get(spec.store, (None, None))

    async def sweep_orphans(self, spec) -> int:
        self.swept.append(spec.store)
        return 0

    async def stats(self, spec, handle=None) -> InstanceStats:
        running = handle is not None and self.alive(handle)
        cdp_ok = bool(self.cdp_ok and running)
        return InstanceStats(
            pid=handle.pid if running else None,
            pids=[handle.pid] if running else [],
            rss_mb=12.0,
            pss_mb=9.0,
            tab_count=3 if running else None,
            cdp_ok=cdp_ok,
            ws_url="ws://127.0.0.1/x" if cdp_ok else None,
            external_connections=self.external_connections if running else 0,
            checked_at=0.0,
        )

    def kill_pid(self, pid: int) -> None:
        proc = self.procs.get(pid)
        if proc is not None:
            proc.returncode = -9

    async def aclose(self) -> None:
        pass


class EventSink:
    def __init__(self) -> None:
        self.events: list[ManagerEvent] = []

    async def __call__(self, event: ManagerEvent) -> None:
        self.events.append(event)

    def kinds(self) -> list[str]:
        return [e.kind for e in self.events]


def make_config(tmp: Path, *, backoff=None, **supervisor_over) -> AppConfig:
    params = {
        "tick_interval": 1.0,
        "crash_loop_threshold": 5,
        "crash_loop_window": 600,
        "shutdown_stop_instances": True,
        "cdp_dead_after": 90,
    }
    params.update(supervisor_over)
    supervisor = SupervisorConfig(**params)
    if backoff is not None:
        supervisor.restart_backoff = list(backoff)
    return AppConfig(
        server=ServerConfig(port=8787),
        chrome=ChromeConfig(path=str(tmp / "chrome-bin"), start_timeout=2.0, stop_timeout=2.0),
        paths=PathsConfig(
            profile_root=str(tmp / "profiles"),
            lock_dir=str(tmp / "locks"),
            log_dir=str(tmp / "logs"),
            state_dir=str(tmp / "state"),
        ),
        instances=[
            InstanceConfig(store="shop01", port=9241, mode=InstanceMode.PERSISTENT),
            InstanceConfig(store="86", port=9286, mode=InstanceMode.ONDEMAND, idle_ttl=60),
        ],
        supervisor=supervisor,
        ondemand=OnDemandConfig(idle_ttl=60, active_window=100),
        memory_guard=MemoryGuardConfig(enabled=True, high_pct=80.0, resume_pct=70.0),
        lock=LockConfig(mode="honor", conflict="fail"),
    )


async def drain() -> None:
    """Let fire-and-forget event callbacks run."""
    for _ in range(5):
        await asyncio.sleep(0)


class ManagerCase(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.clock = FakeClock(1000.0)
        self.fake = FakeRunner()
        self.sink = EventSink()

    async def asyncTearDown(self) -> None:
        self._tmp.cleanup()

    def make_manager(self, *, backoff=None, **supervisor_over) -> InstanceManager:
        manager = InstanceManager(
            make_config(self.tmp, backoff=backoff, **supervisor_over),
            runner=self.fake,
            clock=self.clock,
            sleep=self.clock.sleep,
        )
        manager.on_event(self.sink)
        return manager

    # 1 -------------------------------------------------------------------
    async def test_start_running_status_and_activity(self) -> None:
        manager = self.make_manager()
        status = await manager.start("shop01")
        self.assertEqual(status.state, InstanceState.RUNNING)
        self.assertEqual(status.port, 9241)
        self.assertGreater(status.pid, 100)
        self.assertTrue(status.desired_up)
        self.assertTrue(status.active)
        self.assertIsNotNone(status.last_activity_at)
        self.assertIsNotNone(status.uptime_s)
        await drain()
        self.assertIn("start", self.sink.kinds())
        # after the active window the instance counts as inactive
        self.clock.advance(101)
        self.assertFalse(manager.status("shop01").active)

    # 2 -------------------------------------------------------------------
    async def test_crash_restarted_in_same_tick(self) -> None:
        manager = self.make_manager()
        status = await manager.start("shop01")
        old_pid = status.pid
        self.fake.kill_pid(old_pid)
        await manager.tick()
        new_status = manager.status("shop01")
        self.assertEqual(new_status.state, InstanceState.RUNNING)
        self.assertEqual(new_status.restarts, 1)
        self.assertNotEqual(new_status.pid, old_pid)
        await drain()
        self.assertIn("crash", self.sink.kinds())
        self.assertEqual(self.sink.kinds().count("crash"), 1)
        self.assertIn("start", self.sink.kinds())

    # 3 -------------------------------------------------------------------
    async def test_backoff_crash_loop_and_retry(self) -> None:
        manager = self.make_manager(backoff=[10.0, 20.0, 30.0])
        self.fake.ready_error = "DevTools never came up"
        status = await manager.start("shop01")
        self.assertEqual(status.state, InstanceState.ERROR)
        await drain()
        self.assertIn("restart_failed", self.sink.kinds())
        launches = len(self.fake.launched)

        # no retry before next_retry_at (+10s)
        self.clock.advance(5)
        await manager.tick()
        self.assertEqual(manager.status("shop01").state, InstanceState.ERROR)
        self.assertEqual(len(self.fake.launched), launches)

        # after the deadline the tick retries (n=2 -> +20s)
        self.clock.advance(6)
        await manager.tick()
        self.assertEqual(len(self.fake.launched), launches + 1)
        self.assertEqual(manager.status("shop01").state, InstanceState.ERROR)

        # n=3 -> +30s, n=4 -> +30s (last backoff value repeats)
        self.clock.advance(21)
        await manager.tick()
        self.clock.advance(31)
        await manager.tick()
        self.assertEqual(len(self.fake.launched), launches + 3)

        # n=5 -> crash_loop fired once
        self.clock.advance(31)
        await manager.tick()
        self.assertEqual(len(self.fake.launched), launches + 4)
        await drain()
        self.assertEqual(self.sink.kinds().count("crash_loop"), 1)

        # n=6 keeps the last backoff value, crash_loop is NOT repeated
        self.clock.advance(31)
        await manager.tick()
        await drain()
        self.assertEqual(self.sink.kinds().count("crash_loop"), 1)
        self.assertEqual(len(self.fake.launched), launches + 5)

        # and no retry before the new next_retry_at
        self.clock.advance(10)
        await manager.tick()
        self.assertEqual(len(self.fake.launched), launches + 5)
        self.clock.advance(25)
        await manager.tick()
        self.assertEqual(len(self.fake.launched), launches + 6)
        self.assertIn("restart_failed", self.sink.kinds())

    # 4 -------------------------------------------------------------------
    async def test_stop_restart_roundtrip(self) -> None:
        manager = self.make_manager()
        await manager.start("shop01")
        await manager.stop("41")
        status = manager.status("shop01")
        self.assertEqual(status.state, InstanceState.STOPPED)
        self.assertEqual(status.stopped_by, "user")
        self.assertFalse(status.desired_up)
        self.assertEqual(status.login_state.status, LoginStatus.OFFLINE)
        await drain()
        self.assertIn("stop", self.sink.kinds())
        restarted = await manager.restart("shop01")
        self.assertEqual(restarted.state, InstanceState.RUNNING)
        self.assertIsNone(restarted.stopped_by)
        self.assertEqual(restarted.restarts, 0)

    async def test_stop_wins_over_inflight_start(self) -> None:
        manager = self.make_manager()
        self.fake.block_ready = True
        self.fake.ready_entered = asyncio.Event()
        self.fake.ready_gate = asyncio.Event()
        events_before = len(self.sink.events)

        start_task = asyncio.ensure_future(manager.start("41", wait=False))
        await asyncio.wait_for(self.fake.ready_entered.wait(), timeout=5)
        self.assertEqual(manager.status("shop01").state, InstanceState.STARTING)

        stop_task = asyncio.ensure_future(manager.stop("41"))
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        self.assertFalse(manager.status("shop01").desired_up)  # stop sets desired_up first

        self.fake.ready_gate.set()  # let the start finish
        await asyncio.wait_for(stop_task, timeout=5)
        await start_task
        status = manager.status("shop01")
        self.assertEqual(status.state, InstanceState.STOPPED)
        self.assertEqual(status.stopped_by, "user")
        # the just-launched chrome was terminated -> no zombie
        self.assertEqual(len(self.fake.terminated), 1)
        await drain()
        kinds = self.sink.kinds()[events_before:]
        self.assertNotIn("start", kinds)
        self.assertIn("stop", kinds)

    # 5 -------------------------------------------------------------------
    async def test_ondemand_idle_stop(self) -> None:
        manager = self.make_manager()
        await manager.start("86")
        await manager.start("shop01")
        self.clock.advance(61)
        await manager.tick()
        self.assertEqual(manager.status("86").state, InstanceState.STOPPED)
        self.assertEqual(manager.status("86").stopped_by, "idle")
        self.assertFalse(manager.status("86").desired_up)
        self.assertEqual(manager.status("shop01").state, InstanceState.RUNNING)  # persistent unaffected
        await drain()
        self.assertIn("idle_stop", self.sink.kinds())

        # fresh activity keeps the instance alive past the ttl
        await manager.start("86")
        self.clock.advance(30)
        manager.mark_activity("86")
        self.clock.advance(35)
        await manager.tick()
        self.assertEqual(manager.status("86").state, InstanceState.RUNNING)
        # ... but once the activity ages past the ttl it is stopped again
        self.clock.advance(30)
        await manager.tick()
        self.assertEqual(manager.status("86").state, InstanceState.STOPPED)
        self.assertEqual(manager.status("86").stopped_by, "idle")

    # 6 -------------------------------------------------------------------
    async def test_memory_guard_stop_and_resume(self) -> None:
        manager = self.make_manager()
        await manager.start("shop01")
        await manager.start("86")
        self.clock.advance(200)  # both inactive now (active_window = 100)

        manager.set_memory_simulation(85.0)
        stats = manager.system_stats()
        self.assertTrue(stats.simulated)
        self.assertAlmostEqual(stats.mem_usage_pct, 85.0, places=1)
        await manager.memory_guard_pass()
        ondemand = manager.status("86")
        self.assertEqual(ondemand.state, InstanceState.STOPPED)
        self.assertEqual(ondemand.stopped_by, "guard")
        self.assertTrue(ondemand.guard_hold)
        self.assertFalse(ondemand.desired_up)  # on-demand stays down
        self.assertEqual(manager.status("shop01").state, InstanceState.RUNNING)
        await drain()
        self.assertIn("guard_stop", self.sink.kinds())

        # memory still high -> next pass stops the persistent instance
        await manager.memory_guard_pass()
        persistent = manager.status("shop01")
        self.assertEqual(persistent.state, InstanceState.STOPPED)
        self.assertEqual(persistent.stopped_by, "guard")
        self.assertTrue(persistent.guard_hold)
        self.assertTrue(persistent.desired_up)  # persistent comes back later

        # memory back below the resume level -> holds cleared
        manager.set_memory_simulation(65.0)
        await manager.memory_guard_pass()
        self.assertFalse(manager.status("shop01").guard_hold)
        self.assertFalse(manager.status("86").guard_hold)
        await drain()
        self.assertIn("guard_resume", self.sink.kinds())

        # tick brings the persistent instance back; on-demand stays stopped
        await manager.tick()
        self.assertEqual(manager.status("shop01").state, InstanceState.RUNNING)
        self.assertEqual(manager.status("86").state, InstanceState.STOPPED)

    # 7 -------------------------------------------------------------------
    async def test_adopt_existing(self) -> None:
        manager = self.make_manager()
        self.fake.existing["41"] = (ProcessHandle(pid=555, start_time=7, adopted=True), None)
        await manager.adopt_existing()
        status = manager.status("shop01")
        self.assertEqual(status.state, InstanceState.RUNNING)
        self.assertTrue(status.adopted)
        self.assertTrue(status.desired_up)
        self.assertEqual(status.pid, 555)
        await drain()
        start_events = [e for e in self.sink.events if e.kind == "start" and e.store == "41"]
        self.assertTrue(any("adopted" in e.message for e in start_events))

        # a busy profile without a usable DevTools port -> ERROR + port_conflict
        self.fake.existing["86"] = (None, "DevTools port 9286 is owned by pid 999, not by the process using this profile (pid 4242)")
        await manager.adopt_existing()
        err_status = manager.status("86")
        self.assertEqual(err_status.state, InstanceState.ERROR)
        self.assertIsNotNone(err_status.last_error)
        await drain()
        self.assertIn("port_conflict", self.sink.kinds())

    # 8 -------------------------------------------------------------------
    async def test_refresh_metrics_and_cdp_dead_restart(self) -> None:
        manager = self.make_manager(cdp_dead_after=5)
        await manager.start("shop01")

        # external CDP clients count as activity
        self.fake.external_connections = 2
        await manager.refresh_metrics()
        status = manager.status("shop01")
        self.assertTrue(status.active)
        self.assertEqual(status.process_count, 1)
        self.assertAlmostEqual(status.rss_mb, 12.0, places=6)
        self.assertAlmostEqual(status.pss_mb, 9.0, places=6)
        self.fake.external_connections = 0

        # DevTools dead for longer than cdp_dead_after -> "hung" + restart
        self.fake.cdp_ok = False
        await manager.refresh_metrics()
        self.clock.advance(6)
        await manager.tick()
        new_status = manager.status("shop01")
        self.assertEqual(new_status.state, InstanceState.RUNNING)
        self.assertEqual(new_status.restarts, 1)
        await drain()
        self.assertIn("hung", self.sink.kinds())

    # 9 -------------------------------------------------------------------
    async def test_unknown_store_and_login_state(self) -> None:
        manager = self.make_manager()
        with self.assertRaises(KeyError):
            manager.spec("999")
        with self.assertRaises(KeyError):
            manager.status("999")
        with self.assertRaises(KeyError):
            manager.get_login_state("999")
        self.assertFalse(manager.has("999"))
        self.assertTrue(manager.has("41"))
        manager.mark_activity("999")  # never raises
        self.assertEqual(len(manager.statuses()), 2)

        state = LoginState(status=LoginStatus.LOGGED_IN, shop_name="shop-a")
        manager.set_login_state("41", state)
        got = manager.get_login_state("41")
        self.assertEqual(got.status, LoginStatus.LOGGED_IN)
        self.assertEqual(got.shop_name, "shop-a")
        state.status = LoginStatus.EXPIRED  # mutate the original...
        self.assertEqual(manager.get_login_state("41").status, LoginStatus.LOGGED_IN)  # copy stored
        returned = manager.get_login_state("41")
        returned.status = LoginStatus.WRONG_ACCOUNT  # mutate the returned copy...
        self.assertEqual(manager.get_login_state("41").status, LoginStatus.LOGGED_IN)  # copy given

    # 10 ------------------------------------------------------------------
    async def test_shutdown_stops_instances_and_rejects_start(self) -> None:
        manager = self.make_manager()
        await manager.start("shop01")
        await manager.shutdown()
        status = manager.status("shop01")
        self.assertEqual(status.state, InstanceState.STOPPED)
        self.assertEqual(status.stopped_by, "system")
        with self.assertRaises(RuntimeError):
            await manager.start("shop01")

    # 11 ------------------------------------------------------------------
    async def test_start_all_scopes_and_status_dicts(self) -> None:
        manager = self.make_manager()
        persistent = await manager.start_all()  # default scope: autostart specs
        self.assertEqual([s.store for s in persistent], ["41"])  # ondemand has autostart=False
        everything = await manager.start_all(scope="all")
        self.assertEqual(len(everything), 2)
        # already running instances are a no-op (41 launched once, 86 once)
        again = await manager.start_all(scope="all")
        self.assertEqual(len(self.fake.launched), 2)
        self.assertEqual([s.state for s in again], [InstanceState.RUNNING, InstanceState.RUNNING])
        payload = manager.statuses()[0].to_dict()
        self.assertEqual(payload["store"], "41")
        self.assertEqual(payload["state"], "running")
        stopped = await manager.stop_all()
        self.assertEqual([s.state for s in stopped], [InstanceState.STOPPED, InstanceState.STOPPED])


if __name__ == "__main__":
    unittest.main()
