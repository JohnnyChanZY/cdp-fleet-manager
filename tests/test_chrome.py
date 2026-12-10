"""Tests for cdp_fleet.chrome - command line, dirs, singleton cleanup, port
checks, launch/ready/alive/find_existing against a fake procfs.

Everything is Windows-safe: Chrome is never really started (launch failure is
tested on purpose), DevTools answers come from a tiny asyncio HTTP server or
a fake client, and /proc data comes from a temporary fake procfs.
"""
from __future__ import annotations

import asyncio
import json
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from cdp_fleet import cdp
from cdp_fleet.chrome import ChromeRunner, ProcessHandle, RunnerError
from cdp_fleet.config import AppConfig, ChromeConfig, InstanceConfig, PathsConfig, ServerConfig
from cdp_fleet.models import InstanceSpec, InstanceStats

POSIX = os.name == "posix"


def make_config(tmp: Path, port: int = 9241, **chrome_over) -> AppConfig:
    return AppConfig(
        server=ServerConfig(port=8787),
        chrome=ChromeConfig(
            path=str(tmp / "chrome-bin"),
            start_timeout=2.0,
            stop_timeout=2.0,
            clean_stale_singleton=True,
            **chrome_over,
        ),
        paths=PathsConfig(
            profile_root=str(tmp / "profiles"),
            lock_dir=str(tmp / "locks"),
            log_dir=str(tmp / "logs"),
            state_dir=str(tmp / "state"),
        ),
        instances=[InstanceConfig(store="41", port=port, extra_args=["--kiosk"])],
    )


def fake_stat(pid: int, state: str = "S", start: int = 777) -> str:
    fields = [state, "1"] + [str(n) for n in range(2, 19)] + [str(start), "4096", "100", "0"]
    return f"{pid} (chrome) " + " ".join(fields) + " 0 0 0\n"


def write_fake_pid(root: Path, pid: int, cmdline: list[str], *, start: int = 777) -> None:
    base = root / str(pid)
    base.mkdir(parents=True, exist_ok=True)
    (base / "stat").write_text(fake_stat(pid, start=start), encoding="utf-8")
    (base / "cmdline").write_bytes(b"\0".join(a.encode() for a in cmdline) + b"\0")


def write_fake_tcp(root: Path, port: int, inode: int) -> None:
    """Fake /proc/net/tcp with one LISTEN row for the port."""
    net = root / "net"
    net.mkdir(parents=True, exist_ok=True)
    row = (
        f"   0: 00000000:{port:04X} 00000000:0000 0A 00000000:00000000 "
        f"00:00000000 00000000  1000        0 {inode} 1 ffff 100 0 0 10 0\n"
    )
    (net / "tcp").write_text("  sl local_address rem_address st tx_queue:rx_queue tr:tm->when retrnsmt uid timeout inode\n" + row, encoding="utf-8")


class FakeHttp:
    """Duck-typed CdpHttpClient."""

    def __init__(self, version_result=None, error: Exception | None = None):
        self.version_result = version_result if version_result is not None else {"Browser": "Chrome/test", "webSocketDebuggerUrl": "ws://127.0.0.1/x"}
        self.error = error
        self.closed = False

    async def version(self, port, host="127.0.0.1"):
        if self.error is not None:
            raise self.error
        return self.version_result

    async def targets(self, port, host="127.0.0.1"):
        return [{"type": "page", "url": "https://x/"}, {"type": "iframe", "url": "y"}]

    async def browser_ws_url(self, port, host="127.0.0.1"):
        if self.error is not None:
            raise self.error
        return "ws://127.0.0.1/x"

    async def aclose(self):
        self.closed = True


class TestBuildCommand(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.config = make_config(self.tmp)
        self.spec = self.config.instance_specs()[0]

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_exact_command(self) -> None:
        runner = ChromeRunner(self.config)
        cmd = runner.build_command(self.spec)
        self.assertEqual(
            cmd,
            [
                str(self.tmp / "chrome-bin"),
                "--remote-debugging-port=9241",
                f"--user-data-dir={self.spec.profile_dir}",
                "--no-first-run",
                "--no-proxy-server",
                "--disable-gpu",
                "--no-default-browser-check",
                "--hide-crash-restore-bubble",
                "--disable-dev-shm-usage",
                "--kiosk",
                self.config.login_probe.url,
            ],
        )

    def test_mandatory_flags_once_each(self) -> None:
        runner = ChromeRunner(self.config)
        cmd = runner.build_command(self.spec)
        for flag in ("--remote-debugging-port", "--user-data-dir", "--no-first-run", "--no-proxy-server", "--disable-gpu"):
            self.assertEqual(sum(1 for a in cmd if a == flag or a.startswith(flag + "=")), 1, flag)
        self.assertEqual(len(ChromeRunner.MANDATORY_FLAGS), 5)

    def test_headless_flag_position(self) -> None:
        spec = InstanceSpec(
            store="41",
            port=9241,
            profile_dir=self.spec.profile_dir,
            lock_file=self.spec.lock_file,
            chrome_path=self.spec.chrome_path,
            headless=True,
            extra_args=["--x=1"],
        )
        cmd = ChromeRunner(self.config).build_command(spec)
        self.assertEqual(cmd[-3:], ["--x=1", "--headless=new", self.config.login_probe.url])

    def test_log_path(self) -> None:
        runner = ChromeRunner(self.config)
        self.assertEqual(runner.log_path(self.spec), Path(self.tmp) / "logs" / "jd41.log")

    def test_ensure_dirs_and_log_dir_failure_is_tolerated(self) -> None:
        # log_dir is occupied by a FILE: mkdir fails, ensure_dirs must not raise
        blocker = self.tmp / "blocked-logs"
        blocker.write_text("not a dir", encoding="utf-8")
        config = make_config(self.tmp)
        config.paths.log_dir = str(blocker)
        runner = ChromeRunner(config)
        spec = config.instance_specs()[0]
        runner.ensure_dirs(spec)  # must not raise
        self.assertTrue(spec.profile_dir.is_dir())

    def test_clean_stale_singleton_plain_files(self) -> None:
        runner = ChromeRunner(self.config)
        runner.ensure_dirs(self.spec)
        for name in ("SingletonLock", "SingletonSocket", "SingletonCookie"):
            (self.spec.profile_dir / name).write_text("junk", encoding="utf-8")
        removed = runner.clean_stale_singleton(self.spec)
        self.assertEqual(sorted(removed), ["SingletonCookie", "SingletonLock", "SingletonSocket"])
        self.assertEqual(runner.clean_stale_singleton(self.spec), [])

    @unittest.skipUnless(POSIX or os.symlink is not None, "symlink support needed")
    def test_clean_stale_singleton_symlink_dead_pid(self) -> None:
        runner = ChromeRunner(self.config, proc_root=str(self.tmp / "empty-proc"))
        runner.ensure_dirs(self.spec)
        link = self.spec.profile_dir / "SingletonLock"
        try:
            link.symlink_to("somehost-999999")  # pid dead in the empty procfs
        except OSError:
            self.skipTest("cannot create symlinks on this host")
        removed = runner.clean_stale_singleton(self.spec)
        self.assertEqual(removed, ["SingletonLock"])


class TestPortAndLaunch(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.config = make_config(self.tmp)
        self.spec = self.config.instance_specs()[0]

    def tearDown(self) -> None:
        self._tmp.cleanup()

    async def test_check_port_free_without_tables(self) -> None:
        runner = ChromeRunner(self.config, proc_root=str(self.tmp))  # no net/tcp here
        self.assertIsNone(await runner.check_port_free(self.spec))

    async def test_check_port_free_unknown_listener(self) -> None:
        proc_root = self.tmp / "proc"
        write_fake_tcp(proc_root, 9241, 555)
        runner = ChromeRunner(self.config, proc_root=str(proc_root))
        problem = await runner.check_port_free(self.spec)
        self.assertIsNotNone(problem)
        self.assertIn("9241", problem)

    async def test_launch_missing_binary_raises_runner_error(self) -> None:
        runner = ChromeRunner(self.config, proc_root=str(self.tmp))
        with self.assertRaises(RunnerError) as ctx:
            await runner.launch(self.spec)
        self.assertIn(str(self.tmp / "chrome-bin"), str(ctx.exception))

    async def test_aclose_owned_client(self) -> None:
        runner = ChromeRunner(self.config, http=FakeHttp())
        await runner.aclose()  # injected client: not owned, must stay open
        runner2 = ChromeRunner(self.config)
        await runner2.aclose()


class TestReadyAndAlive(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.config = make_config(self.tmp)
        self.spec = self.config.instance_specs()[0]

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _proc_root_with(self, pid: int) -> str:
        root = self.tmp / "proc"
        write_fake_pid(root, pid, ["chrome", "--user-data-dir=x"])
        return str(root)

    async def test_ready_success_with_fake_http(self) -> None:
        pid = 4242
        proc_root = self._proc_root_with(pid)
        runner = ChromeRunner(self.config, http=FakeHttp(), proc_root=proc_root)
        handle = ProcessHandle(pid=pid, start_time=777)
        ok, err = await runner.ready(self.spec, handle, timeout=1.0)
        self.assertTrue(ok)
        self.assertIsNone(err)

    async def test_ready_timeout_message(self) -> None:
        pid = 4242
        proc_root = self._proc_root_with(pid)
        runner = ChromeRunner(self.config, http=FakeHttp(error=cdp.CdpError("boom")), proc_root=proc_root)
        handle = ProcessHandle(pid=pid, start_time=777)
        ok, err = await runner.ready(self.spec, handle, timeout=0.3)
        self.assertFalse(ok)
        self.assertIn("did not answer", err)
        self.assertIn("0.3", err)

    async def test_ready_process_exited_early(self) -> None:
        runner = ChromeRunner(self.config, http=FakeHttp(), proc_root=str(self.tmp))
        handle = ProcessHandle(pid=4242)
        handle.proc = SimpleNamespace(returncode=-9)
        ok, err = await runner.ready(self.spec, handle, timeout=1.0)
        self.assertFalse(ok)
        self.assertEqual(err, "process exited early (code -9)")

    async def test_ready_dead_adopted_process(self) -> None:
        runner = ChromeRunner(self.config, http=FakeHttp(), proc_root=str(self.tmp / "empty"))
        handle = ProcessHandle(pid=4242, start_time=777, adopted=True)
        ok, err = await runner.ready(self.spec, handle, timeout=1.0)
        self.assertFalse(ok)
        self.assertIn("exited early", err)

    def test_alive_start_time_mismatch(self) -> None:
        proc_root = self._proc_root_with(4242)  # start time 777 in fake procfs
        runner = ChromeRunner(self.config, proc_root=proc_root)
        self.assertTrue(runner.alive(ProcessHandle(pid=4242, start_time=777)))
        self.assertFalse(runner.alive(ProcessHandle(pid=4242, start_time=999)))  # pid reuse
        self.assertFalse(runner.alive(ProcessHandle(pid=5150)))

    def test_alive_spawned_returncode(self) -> None:
        runner = ChromeRunner(self.config, proc_root=str(self.tmp))
        handle = ProcessHandle(pid=4242)
        handle.proc = SimpleNamespace(returncode=0)
        self.assertFalse(runner.alive(handle))


class _Handler:
    """Minimal HTTP endpoint answering /json/version with a JSON body."""

    def __init__(self) -> None:
        self.body = json.dumps({"Browser": "Chrome/test", "webSocketDebuggerUrl": "ws://127.0.0.1:9241/devtools/browser/x"}).encode()

    async def __call__(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            await reader.read(4096)
            head = (
                "HTTP/1.1 200 OK\r\nContent-Type: application/json\r\n"
                f"Content-Length: {len(self.body)}\r\nConnection: close\r\n\r\n"
            ).encode()
            writer.write(head + self.body)
            await writer.drain()
        except Exception:
            pass
        finally:
            try:
                writer.close()
            except Exception:
                pass


class TestFindExisting(unittest.IsolatedAsyncioTestCase):
    PORT = 39241  # unlikely to collide

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.config = make_config(self.tmp, port=self.PORT)
        self.spec = self.config.instance_specs()[0]

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _proc_root_with_marker(self) -> str:
        root = self.tmp / "proc"
        profile = self.spec.profile_dir
        write_fake_pid(
            root,
            4242,
            ["chrome", f"--user-data-dir={profile}", f"--remote-debugging-port={self.PORT}"],
            start=777,
        )
        write_fake_pid(root, 4243, ["chrome", f"--user-data-dir={profile}", "--type=renderer"], start=778)
        write_fake_pid(root, 4244, ["other-browser", "--user-data-dir=/elsewhere"], start=779)
        return str(root)

    async def test_no_marker_processes(self) -> None:
        runner = ChromeRunner(self.config, proc_root=str(self.tmp / "empty"))
        handle, problem = await runner.find_existing(self.spec)
        self.assertIsNone(handle)
        self.assertIsNone(problem)

    async def test_adopt_when_endpoint_answers(self) -> None:
        handler = _Handler()
        server = await asyncio.start_server(handler, "127.0.0.1", self.PORT)
        try:
            runner = ChromeRunner(self.config, proc_root=self._proc_root_with_marker())
            handle, problem = await runner.find_existing(self.spec)
            self.assertIsNone(problem)
            self.assertIsNotNone(handle)
            assert handle is not None
            self.assertEqual(handle.pid, 4242)
            self.assertEqual(handle.start_time, 777)
            self.assertTrue(handle.adopted)
        finally:
            server.close()
            await server.wait_closed()

    async def test_problem_when_port_not_answering(self) -> None:
        runner = ChromeRunner(self.config, proc_root=self._proc_root_with_marker())
        handle, problem = await runner.find_existing(self.spec)
        self.assertIsNone(handle)
        self.assertIsNotNone(problem)
        self.assertIn("4242", problem)
        self.assertIn(str(self.spec.profile_dir), problem)

    async def test_lowest_pid_fallback_when_no_port_flag(self) -> None:
        # No process carries a --remote-debugging-port flag: the lowest pid is
        # used as the main process, and adoption succeeds when the endpoint
        # answers and the port owner lookup is inconclusive.
        root = self.tmp / "proc"
        write_fake_pid(root, 4242, ["chrome", f"--user-data-dir={self.spec.profile_dir}"])
        write_fake_pid(root, 4243, ["chrome", f"--user-data-dir={self.spec.profile_dir}", "--type=renderer"])
        runner = ChromeRunner(self.config, http=FakeHttp(), proc_root=str(root))
        handle, problem = await runner.find_existing(self.spec)
        self.assertIsNone(problem)
        self.assertIsNotNone(handle)
        assert handle is not None
        self.assertEqual(handle.pid, 4242)  # lowest pid wins
        self.assertTrue(handle.adopted)


class TestTerminateAndStats(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.config = make_config(self.tmp)
        self.spec = self.config.instance_specs()[0]

    def tearDown(self) -> None:
        self._tmp.cleanup()

    async def test_terminate_dead_handle_is_quiet(self) -> None:
        runner = ChromeRunner(self.config, http=FakeHttp(error=cdp.CdpError("nope")), proc_root=str(self.tmp / "empty"))
        handle = ProcessHandle(pid=3999990, start_time=1, adopted=True)
        await runner.terminate(self.spec, handle, timeout=0.5)  # must not raise

    async def test_terminate_stale_marker_leftovers(self) -> None:
        # The "leftover" pid is dead in the fake procfs: terminate must succeed.
        proc_root = self.tmp / "proc"
        write_fake_pid(proc_root, 3999991, ["chrome", f"--user-data-dir={self.spec.profile_dir}"], start=5)
        runner = ChromeRunner(self.config, http=FakeHttp(error=cdp.CdpError("nope")), proc_root=str(proc_root))
        # kill the fake pid so terminate sees nothing alive
        (proc_root / "3999991" / "stat").unlink()
        await runner.terminate(self.spec, ProcessHandle(pid=3999991, start_time=5), timeout=0.5)

    async def test_sweep_orphans_counts_marker_processes(self) -> None:
        proc_root = self.tmp / "proc"
        write_fake_pid(proc_root, 4242, ["chrome", f"--user-data-dir={self.spec.profile_dir}"])
        write_fake_pid(proc_root, 5000, ["chrome", "--user-data-dir=/other"])
        runner = ChromeRunner(self.config, http=FakeHttp(), proc_root=str(proc_root))
        # make both fake pids dead so sweeping terminates nothing and waits little
        for pid in ("4242", "5000"):
            (proc_root / pid / "stat").unlink()
        self.assertEqual(await runner.sweep_orphans(self.spec), 0)

    async def test_stats_reports_process_tree_and_error(self) -> None:
        proc_root = self.tmp / "proc"
        profile = self.spec.profile_dir
        write_fake_pid(proc_root, 4242, ["chrome", f"--user-data-dir={profile}", f"--remote-debugging-port=9241"], start=700)
        write_fake_pid(proc_root, 4243, ["chrome", f"--user-data-dir={profile}", "--type=renderer"], start=701)
        # renderer is a child of the main process
        stat = proc_root / "4243" / "stat"
        text = stat.read_text(encoding="utf-8")
        stat.write_text(text.replace("(chrome) S 1 ", "(chrome) S 4242 ", 1), encoding="utf-8")
        (proc_root / "4243" / "statm").write_text("100 250 100 1 0 0 0\n", encoding="utf-8")
        (proc_root / "4242" / "statm").write_text("100 500 100 1 0 0 0\n", encoding="utf-8")
        runner = ChromeRunner(self.config, http=FakeHttp(error=cdp.CdpError("down")), proc_root=str(proc_root))
        stats = await runner.stats(self.spec, ProcessHandle(pid=4242, start_time=700))
        self.assertIsInstance(stats, InstanceStats)
        self.assertEqual(stats.pid, 4242)
        self.assertEqual(sorted(stats.pids), [4242, 4243])
        self.assertFalse(stats.cdp_ok)
        self.assertIsNotNone(stats.error)
        self.assertGreater(stats.rss_mb, 0.0)
        self.assertIsNone(stats.tab_count)

    async def test_stats_when_handle_dead(self) -> None:
        runner = ChromeRunner(self.config, http=FakeHttp(), proc_root=str(self.tmp / "empty"))
        stats = await runner.stats(self.spec, ProcessHandle(pid=3999992))
        self.assertIsNone(stats.pid)
        self.assertEqual(stats.pids, [])


if __name__ == "__main__":
    unittest.main()
