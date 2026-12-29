"""Tests for cdp_fleet.proc - /proc parsers and walkers against a fake proc dir.

Everything runs on any platform: the walkers get a temporary directory as
proc_root. Only the tests that need real POSIX semantics (symlinks, signals)
are skipped on Windows.
"""
from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path

from cdp_fleet import proc

POSIX = os.name == "posix"

# "pid (comm) state ppid ..." - after the last ")" the fields are
# state, ppid, pgrp, ..., starttime at offset 19.
STAT_TEXT = (
    "4242 (chrome:renderer --type=) S 1 2 3 4 5 6 7 8 9 10 11 12 13 14 15 16 17 18 777 4096 100 0\n"
)
ZOMBIE_TEXT = (
    "4243 (chrome) Z 1 2 3 4 5 6 7 8 9 10 11 12 13 14 15 16 17 18 888 4096 100 0\n"
)
ROLLUP_TEXT = """Rss:           12340 kB
Pss:            9876 kB
Shared_Clean:    2135 kB
VmRSS:          12340 kB
Swap:              12 kB
"""


def write_fake_pid(root: Path, pid: int, cmdline: list[str], *, state: str = "S", ppid: int = 1, start: int = 777) -> None:
    base = root / str(pid)
    base.mkdir(parents=True, exist_ok=True)
    fields = [state, str(ppid)] + [str(n) for n in range(2, 19)] + [str(start), "4096", "100", "0"]
    (base / "stat").write_text(f"{pid} (chrome) " + " ".join(fields) + " 0 0 0\n", encoding="utf-8")
    (base / "cmdline").write_bytes(b"\0".join(arg.encode() for arg in cmdline) + (b"\0" if cmdline else b""))
    (base / "smaps_rollup").write_text(ROLLUP_TEXT, encoding="utf-8")


class TestParseStat(unittest.TestCase):
    def test_simple(self) -> None:
        state, ppid, start = proc.parse_stat("4242 (chrome) S 1 2 3 4 5 6 7 8 9 10 11 12 13 14 15 16 17 18 777 4096 100 0\n")
        self.assertEqual((state, ppid, start), ("S", 1, 777))

    def test_comm_with_parens_and_spaces(self) -> None:
        text = "4242 (chrome (renderer) --type=gpu) R 7 2 3 4 5 6 7 8 9 10 11 12 13 14 15 16 17 18 12345 4096 100 0\n"
        state, ppid, start = proc.parse_stat(text)
        self.assertEqual((state, ppid, start), ("R", 7, 12345))

    def test_too_short_raises(self) -> None:
        with self.assertRaises(ValueError):
            proc.parse_stat("4242 (chrome) S 1 2\n")


class TestProcWalkers(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        write_fake_pid(self.root, 10, ["chrome", "--user-data-dir=/p/shop01", "--remote-debugging-port=9241"], ppid=1, start=100)
        write_fake_pid(self.root, 11, ["chrome", "--user-data-dir=/p/shop01", "--type=renderer"], ppid=10, start=101)
        write_fake_pid(self.root, 12, ["chrome", "--user-data-dir=/p/jd86"], ppid=1, start=102)
        write_fake_pid(self.root, 13, ["bash", "-l"], ppid=1, start=103, state="Z")
        (self.root / "notapid").mkdir(exist_ok=True)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_read_cmdline(self) -> None:
        self.assertEqual(
            proc.read_cmdline(10, str(self.root)),
            ["chrome", "--user-data-dir=/p/shop01", "--remote-debugging-port=9241"],
        )

    def test_read_cmdline_missing(self) -> None:
        self.assertEqual(proc.read_cmdline(9999, str(self.root)), [])

    def test_iter_proc_skips_junk_and_zombies_are_listed(self) -> None:
        entries = proc.iter_proc(str(self.root))
        self.assertEqual(sorted(e.pid for e in entries), [10, 11, 12, 13])

    def test_find_by_marker_exact(self) -> None:
        marker = "--user-data-dir=/p/shop01"
        pids = [e.pid for e in proc.find_by_marker(marker, str(self.root))]
        self.assertEqual(sorted(pids), [10, 11])
        self.assertEqual([e.pid for e in proc.find_by_marker("--user-data-dir=/p/jd999", str(self.root))], [])

    def test_pid_alive_and_zombie(self) -> None:
        self.assertTrue(proc.pid_alive(10, str(self.root)))
        self.assertFalse(proc.pid_alive(13, str(self.root)))  # zombie counts as dead
        self.assertFalse(proc.pid_alive(9999, str(self.root)))

    def test_start_time(self) -> None:
        self.assertEqual(proc.start_time(11, str(self.root)), 101)
        self.assertIsNone(proc.start_time(9999, str(self.root)))

    def test_descendants_all_levels_excluding_root(self) -> None:
        entries = proc.iter_proc(str(self.root))
        self.assertEqual(sorted(proc.descendants(10, entries)), [11])
        # pid 13 (a zombie) is still a child of 1 in the process table
        self.assertEqual(sorted(proc.descendants(1, entries)), [10, 11, 12, 13])
        self.assertEqual(proc.descendants(12, entries), [])

    def test_memory_mb_smaps_rollup(self) -> None:
        rss, pss = proc.memory_mb(10, str(self.root))
        self.assertAlmostEqual(rss, 12340 / 1024.0, places=6)
        self.assertAlmostEqual(pss, 9876 / 1024.0, places=6)

    def test_memory_mb_statm_fallback(self) -> None:
        base = self.root / "20"
        base.mkdir()
        (base / "statm").write_text("100 250 100 1 0 0 0\n", encoding="utf-8")
        rss, pss = proc.memory_mb(20, str(self.root))
        expected = 250 * proc.page_size() / 1024.0 / 1024.0
        self.assertAlmostEqual(rss, expected, places=6)
        self.assertAlmostEqual(pss, expected, places=6)

    def test_memory_mb_unreadable(self) -> None:
        self.assertEqual(proc.memory_mb(9999, str(self.root)), (0.0, 0.0))

    def test_parse_smaps_rollup_keys(self) -> None:
        data = proc.parse_smaps_rollup(ROLLUP_TEXT)
        self.assertEqual(data["VmRSS"], 12340)
        self.assertEqual(data["Pss"], 9876)
        self.assertEqual(data["Swap"], 12)

    def test_singleton_target(self) -> None:
        self.assertEqual(proc.singleton_target("myhost-12345"), ("myhost", 12345))
        self.assertEqual(proc.singleton_target("my-fancy-host-9"), ("my-fancy-host", 9))
        self.assertIsNone(proc.singleton_target("garbage"))
        self.assertIsNone(proc.singleton_target("host-notanumber"))
        self.assertIsNone(proc.singleton_target(""))
        self.assertIsNone(proc.singleton_target("-42"))


@unittest.skipUnless(POSIX, "socket:[N] symlinks and signals need a POSIX host")
class TestSocketOwnerAndSignals(unittest.TestCase):
    def test_socket_owner_pids(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            fd_dir = root / "501" / "fd"
            fd_dir.mkdir(parents=True)
            (fd_dir / "3").symlink_to("socket:[4242]")
            (fd_dir / "4").symlink_to("socket:[9999]")
            fd_dir2 = root / "502" / "fd"
            fd_dir2.mkdir(parents=True)
            (fd_dir2 / "5").symlink_to("socket:[4242]")
            owners = proc.socket_owner_pids({4242, 1111}, str(root))
            self.assertEqual(owners, {4242: 501})  # first pid wins, unknown inode ignored
            self.assertEqual(proc.socket_owner_pids(set(), str(root)), {})

    def test_signal_pids_counts(self) -> None:
        self.assertEqual(proc.signal_pids([os.getpid()], 0), 1)
        self.assertEqual(proc.signal_pids([99999999], 15), 0)  # ProcessLookupError ignored
        self.assertEqual(proc.signal_pids([], 15), 0)


if __name__ == "__main__":
    unittest.main()
