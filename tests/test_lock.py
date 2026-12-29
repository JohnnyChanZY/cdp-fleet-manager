"""Tests for cdp_fleet.lock - honor / flock / pidfile strategies.

Portable tests run everywhere: a fake proc_root makes "pid alive" work on
Windows too. flock tests need fcntl and are skipped on platforms without it.
"""
from __future__ import annotations

import importlib.util
import os
import tempfile
import unittest
from pathlib import Path

from cdp_fleet.lock import InstanceLock, LockConflict
from cdp_fleet.models import InstanceSpec

HAS_FCNTL = importlib.util.find_spec("fcntl") is not None


def make_spec(lock_file: Path) -> InstanceSpec:
    return InstanceSpec(store="shop01", port=9241, profile_dir=lock_file.parent / "profile", lock_file=lock_file)


def fake_proc_with_live_pid(tmp: Path, pid: int) -> str:
    """A fake procfs where exactly ``pid`` is alive (works on Windows too)."""
    root = tmp / "proc"
    base = root / str(pid)
    base.mkdir(parents=True, exist_ok=True)
    fields = ["S", "1"] + [str(n) for n in range(2, 19)] + ["777", "4096", "100", "0"]
    (base / "stat").write_text(f"{pid} (chrome) " + " ".join(fields) + " 0 0 0\n", encoding="utf-8")
    return str(root)


class TestHonorMode(unittest.TestCase):
    def test_observe_fresh_file_is_not_held(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            lock = InstanceLock(make_spec(Path(tmp) / "locks" / "a.lock"), "honor")
            info = lock.observe()
            self.assertFalse(info.held_by_other)
            self.assertFalse(info.held_by_us)
            self.assertIsNone(info.other_pid)
            self.assertFalse(lock.we_hold_it())

    def test_observe_reports_live_foreign_pid(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            proc_root = fake_proc_with_live_pid(Path(tmp), 4242)
            path = Path(tmp) / "locks" / "b.lock"
            path.parent.mkdir(parents=True)
            path.write_text("4242\n", encoding="utf-8")
            lock = InstanceLock(make_spec(path), "honor", proc_root=proc_root)
            info = lock.observe()
            self.assertTrue(info.held_by_other)
            self.assertEqual(info.other_pid, 4242)

    def test_observe_dead_pid_is_not_held(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            proc_root = fake_proc_with_live_pid(Path(tmp), 4242)  # 7777 is NOT alive here
            path = Path(tmp) / "locks" / "c.lock"
            path.parent.mkdir(parents=True)
            path.write_text("7777\n", encoding="utf-8")
            lock = InstanceLock(make_spec(path), "honor", proc_root=proc_root)
            info = lock.observe()
            self.assertFalse(info.held_by_other)
            self.assertIsNone(info.other_pid)

    def test_observe_own_pid_hint_is_ignored(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "locks" / "d.lock"
            path.parent.mkdir(parents=True)
            path.write_text(f"{os.getpid()}\n", encoding="utf-8")
            lock = InstanceLock(make_spec(path), "honor", proc_root=str(Path(tmp) / "empty-proc"))
            info = lock.observe()
            self.assertIsNone(info.other_pid)
            self.assertFalse(info.held_by_other)

    def test_acquire_is_noop_and_never_raises(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            lock = InstanceLock(make_spec(Path(tmp) / "locks" / "e.lock"), "honor")
            info = lock.acquire()
            self.assertFalse(lock.we_hold_it())
            self.assertFalse(info.held_by_us)
            lock.release()  # idempotent no-op
            self.assertFalse(lock.we_hold_it())

    def test_observe_garbage_content_does_not_raise(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "locks" / "f.lock"
            path.parent.mkdir(parents=True)
            path.write_text("not a pid at all !!!", encoding="utf-8")
            lock = InstanceLock(make_spec(path), "honor", proc_root=str(Path(tmp)))
            info = lock.observe()  # unparsable content -> no pid hint, no raise
            self.assertFalse(info.held_by_other)


class TestPidfileMode(unittest.TestCase):
    def test_acquire_write_release(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "locks" / "p.lock"
            lock = InstanceLock(make_spec(path), "pidfile", proc_root=str(Path(tmp)))
            info = lock.acquire()
            self.assertTrue(lock.we_hold_it())
            self.assertTrue(info.held_by_us)
            self.assertEqual(path.read_text(encoding="utf-8").strip(), str(os.getpid()))
            lock.release()
            self.assertFalse(path.exists())
            self.assertFalse(lock.we_hold_it())
            lock.release()  # idempotent

    def test_stale_file_is_replaced(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            proc_root = fake_proc_with_live_pid(Path(tmp), 4242)
            path = Path(tmp) / "locks" / "s.lock"
            path.parent.mkdir(parents=True)
            path.write_text("7777\n", encoding="utf-8")  # dead pid in this procfs
            lock = InstanceLock(make_spec(path), "pidfile", proc_root=proc_root)
            lock.acquire()
            self.assertEqual(path.read_text(encoding="utf-8").strip(), str(os.getpid()))
            lock.release()

    def test_conflict_raises_with_info(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            proc_root = fake_proc_with_live_pid(Path(tmp), 4242)
            path = Path(tmp) / "locks" / "c.lock"
            path.parent.mkdir(parents=True)
            path.write_text("4242\n", encoding="utf-8")
            lock = InstanceLock(make_spec(path), "pidfile", "fail", proc_root=proc_root)
            with self.assertRaises(LockConflict) as ctx:
                lock.acquire()
            self.assertEqual(ctx.exception.info.other_pid, 4242)
            self.assertTrue(ctx.exception.info.held_by_other)
            # the foreign file is untouched
            self.assertEqual(path.read_text(encoding="utf-8").strip(), "4242")

    def test_conflict_ignore_continues(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            proc_root = fake_proc_with_live_pid(Path(tmp), 4242)
            path = Path(tmp) / "locks" / "i.lock"
            path.parent.mkdir(parents=True)
            path.write_text("4242\n", encoding="utf-8")
            lock = InstanceLock(make_spec(path), "pidfile", "ignore", proc_root=proc_root)
            info = lock.acquire()
            self.assertFalse(lock.we_hold_it())
            self.assertTrue(info.held_by_other)
            self.assertEqual(info.other_pid, 4242)
            # our pid must NOT have been written over the foreign pid
            self.assertEqual(path.read_text(encoding="utf-8").strip(), "4242")

    def test_release_keeps_foreign_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            proc_root = fake_proc_with_live_pid(Path(tmp), 4242)
            path = Path(tmp) / "locks" / "r.lock"
            path.parent.mkdir(parents=True)
            path.write_text("4242\n", encoding="utf-8")
            lock = InstanceLock(make_spec(path), "pidfile", "ignore", proc_root=proc_root)
            lock.acquire()
            lock.release()
            self.assertTrue(path.exists())  # foreign content must survive


@unittest.skipUnless(HAS_FCNTL, "fcntl not available on this platform")
class TestFlockMode(unittest.TestCase):
    def test_acquire_observe_release(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "locks" / "f.lock"
            first = InstanceLock(make_spec(path), "flock")
            info = first.acquire()
            self.assertTrue(first.we_hold_it())
            self.assertTrue(info.held_by_us)
            self.assertEqual(path.read_text(encoding="utf-8").strip(), str(os.getpid()))
            observed = first.observe()
            self.assertTrue(observed.held_by_us)
            self.assertFalse(observed.held_by_other)
            first.release()
            self.assertFalse(first.we_hold_it())

    def test_second_lock_conflicts(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "locks" / "f2.lock"
            first = InstanceLock(make_spec(path), "flock")
            first.acquire()
            second = InstanceLock(make_spec(path), "flock", "fail")
            with self.assertRaises(LockConflict) as ctx:
                second.acquire()
            self.assertTrue(ctx.exception.info.held_by_other)
            self.assertFalse(second.we_hold_it())
            # observer (honor) sees the flock holder via the probe
            probe = InstanceLock(make_spec(path), "honor")
            self.assertTrue(probe.observe().held_by_other)
            first.release()
            # after release the file is free again
            third = InstanceLock(make_spec(path), "flock")
            third.acquire()
            self.assertTrue(third.we_hold_it())
            third.release()

    def test_conflict_ignore_keeps_going(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "locks" / "f3.lock"
            first = InstanceLock(make_spec(path), "flock")
            first.acquire()
            second = InstanceLock(make_spec(path), "flock", "ignore")
            info = second.acquire()
            self.assertTrue(info.held_by_other)
            self.assertFalse(second.we_hold_it())
            self.assertIsNone(info.other_pid)  # flock gives no pid, unlike pidfile
            first.release()


if __name__ == "__main__":
    unittest.main()
