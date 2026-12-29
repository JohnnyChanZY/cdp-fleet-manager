"""Tests for cdp_fleet.cli: argument parsing, table rendering, the request helper and exit codes."""
from __future__ import annotations

import contextlib
import io
import json
import os
import tempfile
import threading
import unittest
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from unittest import mock

from cdp_fleet import cli

BASE = "http://127.0.0.1:8787"


def run(*argv: str) -> tuple[int, str, str]:
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        code = cli.main(list(argv))
    return code, out.getvalue(), err.getvalue()


def instance(**overrides: Any) -> dict[str, Any]:
    data: dict[str, Any] = {
        "store": "41",
        "label": "",
        "mode": "persistent",
        "state": "running",
        "port": 9241,
        "cdp_url": "http://127.0.0.1:9241",
        "pid": 4242,
        "tabs": 3,
        "memory_mb": 245.6,
        "uptime_s": 3730,
        "last_seen_at": 1_700_000_000.0,
        "last_error": None,
        "stopped_by": None,
        "guard_hold": False,
        "adopted": False,
        "login_state": {"status": "logged_in", "shop_name": "星翼", "checked_at": 1_700_000_000.0, "error": None, "simulated": None},
    }
    data.update(overrides)
    return data


class FakeApi:
    """Stands in for cdp_fleet.cli.request: records calls and answers from a route table."""

    def __init__(self, routes: dict[tuple[str, str], Any]) -> None:
        self.routes = routes
        self.calls: list[tuple[str, str, str, Any]] = []

    def __call__(self, method: str, url: str, *, token: str = "", body: Any = None, timeout: float = 90.0) -> Any:
        self.calls.append((method, url, token, body))
        route = (method, url.replace(BASE, "", 1))
        if route not in self.routes:
            raise cli.ApiError(404, f"no route for {route}")
        answer = self.routes[route]
        if isinstance(answer, Exception):
            raise answer
        return json.loads(json.dumps(answer))


class CliTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.config = Path(self.tmp.name) / "fleet-test.yaml"  # not "config.yaml": that name is auto-discovered
        self.config.write_text('server:\n  port: 8787\ninstances:\n  - store: "shop01"\n    port: 9241\n', encoding="utf-8")
        env = {k: v for k, v in os.environ.items() if k not in ("CDP_FLEET_URL", "CDP_FLEET_TOKEN", "CDP_FLEET_CONFIG")}
        patcher = mock.patch.dict(os.environ, env, clear=True)
        patcher.start()
        self.addCleanup(patcher.stop)

    def run_with(self, routes: dict[tuple[str, str], Any], *argv: str) -> tuple[int, str, str, FakeApi]:
        api = FakeApi(routes)
        with mock.patch.object(cli, "request", api):
            code, out, err = run(*argv, "--config", str(self.config))
        return code, out, err, api


class RemoteCommands(CliTestCase):
    def test_base_url_comes_from_config_without_calling_the_api(self):
        api = FakeApi({})
        with mock.patch.object(cli, "request", api):
            code, out, err = run("base-url", "--config", str(self.config))
        self.assertEqual((code, out), (0, BASE + "\n"))
        self.assertEqual(api.calls, [])

    def test_list_renders_a_table(self):
        payload = {
            "server_time": 1_700_000_010.0,
            "system": {"mem_used_mb": 1561, "mem_total_mb": 7803, "mem_usage_pct": 20.0, "threshold_pct": 80.0, "guard_active": False, "simulated": False},
            "instances": [instance(), instance(store="05", port=9205, state="stopped", pid=None, tabs=None, memory_mb=None, last_seen_at=None, stopped_by="idle", login_state={"status": "offline"})],
        }
        code, out, err, _ = self.run_with({("GET", "/api/instances"): payload}, "list")
        self.assertEqual(code, 0, err)
        for expected in ("内存 1561 / 7803 MB", "运行中", "已停止", "9241", "星翼", "已登录", "离线", "停止原因:空闲", "1h2m"):
            self.assertIn(expected, out)
        self.assertNotIn("None", out)
        self.assertNotIn("nan", out.lower())

    def test_list_json_mode(self):
        payload = {"server_time": 1.0, "system": {}, "instances": [instance()]}
        code, out, err, _ = self.run_with({("GET", "/api/instances"): payload}, "list", "--json")
        self.assertEqual(code, 0, err)
        self.assertEqual(json.loads(out)["instances"][0]["store"], "41")

    def test_connection_problem_is_a_clean_error(self):
        code, out, err, _ = self.run_with({("GET", "/api/instances"): cli.ApiError(0, "无法连接管理服务")}, "list")
        self.assertEqual(code, 2)
        self.assertIn("错误", err)

    def test_port_and_url_exit_codes(self):
        running = {("GET", "/api/instances/41"): {"instance": instance()}}
        stopped = {("GET", "/api/instances/41"): {"instance": instance(state="stopped", pid=None)}}
        code, out, _, _ = self.run_with(running, "port", "41")
        self.assertEqual((code, out), (0, "9241\n"))
        code, out, _, _ = self.run_with(running, "url", "41")
        self.assertEqual((code, out), (0, "http://127.0.0.1:9241\n"))
        code, out, err, _ = self.run_with(stopped, "port", "41")
        self.assertEqual(code, 3)
        self.assertEqual(out, "")
        self.assertIn("未运行", err)

    def test_actions_hit_the_expected_paths(self):
        routes = {
            ("POST", "/api/instances/41/start?wait=true"): {"ok": True, "instance": instance()},
            ("POST", "/api/instances/41/start?wait=false"): {"ok": False, "instance": instance(state="error", last_error="port busy")},
            ("POST", "/api/instances/41/stop?wait=true"): {"ok": True, "instance": instance(state="stopped")},
            ("POST", "/api/instances/41/restart?wait=true"): {"ok": True, "instance": instance()},
            ("POST", "/api/instances/stop-all"): {"ok": True, "instances": [instance(state="stopped")]},
            ("POST", "/api/instances/start-all?scope=all"): {"ok": True, "instances": [instance()]},
        }
        code, out, err, api = self.run_with(routes, "start", "41")
        self.assertEqual(code, 0, err)
        self.assertEqual(api.calls[-1], ("POST", BASE + "/api/instances/41/start?wait=true", "", {}))
        code, out, _, _ = self.run_with(routes, "start", "41", "--no-wait")
        self.assertEqual(code, 1)
        self.assertIn("port busy", out)
        code, out, _, _ = self.run_with(routes, "stop", "41")
        self.assertEqual((code, out.splitlines()[0]), (0, "店铺 41: 已停止  端口 9241"))
        code, _, _, api = self.run_with(routes, "start", "all", "--all")
        self.assertEqual(code, 0)
        self.assertEqual(api.calls[-1][:2], ("POST", BASE + "/api/instances/start-all?scope=all"))
        code, _, _, api = self.run_with(routes, "stop", "all")
        self.assertEqual(api.calls[-1][1], BASE + "/api/instances/stop-all")
        code, _, err, _ = self.run_with(routes, "restart", "all")
        self.assertEqual(code, 2)

    def test_login_probe_simulate_alerts(self):
        expired = instance(login_state={"status": "expired", "shop_name": None, "checked_at": 1.0, "error": None, "simulated": "expired"})
        routes = {
            ("GET", "/api/instances/41/login_state"): {"store": "41", "status": "logged_in", "shop_name": "星翼", "checked_at": 1.0},
            ("POST", "/api/instances/41/probe"): {"ok": True, "instance": instance()},
            ("POST", "/api/instances/41/login_state/simulate"): {"ok": True, "simulated": True, "status": "expired"},
            ("DELETE", "/api/instances/41/login_state/simulate"): {"ok": True, "simulated": False, "status": "logged_in"},
            ("GET", "/api/alerts?limit=30"): {"alerts": []},
        }
        code, out, _, _ = self.run_with(routes, "login", "41")
        self.assertEqual(code, 0)
        self.assertIn("已登录", out)
        code, _, _, api = self.run_with(routes, "probe", "41")
        self.assertEqual((code, api.calls[-1][0:2]), (0, ("POST", BASE + "/api/instances/41/probe")))
        code, out, _, api = self.run_with(routes, "simulate", "41", "expired")
        self.assertEqual(api.calls[-1][3], {"status": "expired"})
        self.assertIn("expired", out)
        code, _, _, api = self.run_with(routes, "simulate", "41", "clear")
        self.assertEqual(api.calls[-1][0], "DELETE")
        code, out, _, _ = self.run_with(routes, "alerts")
        self.assertEqual((code, out), (0, "暂无告警记录\n"))

    def test_config_show_goes_through_the_api_when_a_config_file_exists(self):
        shown = {"config": {"instances": [{"store": "41", "port": 9241}], "alerts": {"feishu": {"webhook_url": "***"}}}, "config_path": "x"}
        code, out, err, _ = self.run_with({("GET", "/api/config"): shown}, "config", "show")
        self.assertEqual(code, 0, err)
        self.assertEqual(json.loads(out.split("\n", 1)[1])["instances"][0]["port"], 9241)

    def test_login_non_healthy_state_exits_non_zero(self):
        routes = {("GET", "/api/instances/41/login_state"): {"store": "41", "status": "expired", "shop_name": None}}
        code, out, _, _ = self.run_with(routes, "login", "41")
        self.assertEqual(code, 1)
        self.assertIn("已过期", out)

    def test_token_is_sent_when_configured(self):
        self.config.write_text('server:\n  port: 8787\n  auth_token: "s3cret"\ninstances:\n  - store: "shop01"\n    port: 9241\n', encoding="utf-8")
        _, _, _, api = self.run_with({("GET", "/api/instances"): {"server_time": 1.0, "system": {}, "instances": []}}, "list")
        self.assertEqual(api.calls[-1][2], "s3cret")


class StandaloneCommands(CliTestCase):
    def test_config_path_and_show_without_file(self):
        missing = str(Path(self.tmp.name) / "nope.yaml")
        code, out, err = run("config", "path", "--config", missing)
        self.assertEqual((code, out), (0, "(未找到配置文件，使用内置默认值)\n"))
        with contextlib.chdir(self.tmp.name):  # no ./config.yaml around either
            code, out, err = run("config", "show")
        self.assertEqual(code, 0, err)
        self.assertTrue(out.startswith("# 来源"), out)  # on a machine with /etc config it comes from the API instead
        self.assertEqual(json.loads(out.split("\n", 1)[1])["instances"][0]["store"], "41")

    def test_calibrate_unknown_store(self):
        code, _, err = run("calibrate", "99", "--config", str(self.config))
        self.assertEqual(code, 2)
        self.assertIn("未知店号", err)

    def test_formatting_helpers(self):
        self.assertEqual(cli._pad("店号", 6), "店号  ")
        self.assertEqual(cli._pad("abc", 5), "abc  ")
        self.assertEqual(cli.fmt_uptime(3730), "1h2m")
        self.assertEqual(cli.fmt_uptime(90061), "1d1h")
        self.assertEqual(cli.fmt_uptime(None), "–")
        self.assertEqual(cli.fmt_age(None, 1.0), "–")
        self.assertEqual(cli.fmt_age(970.0, 1000.0), "30s前")


class RequestHelperTests(unittest.TestCase):
    """The real urllib helper against a throwaway local HTTP server."""

    @classmethod
    def setUpClass(cls) -> None:
        class Handler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:  # noqa: N802 - http.server API
                if self.path == "/missing":
                    self.send_response(404)
                    payload = json.dumps({"detail": "unknown store: '99'"}).encode()
                elif self.path == "/ok":
                    self.send_response(200)
                    payload = json.dumps({"ok": True}).encode()
                else:
                    self.send_response(500)
                    payload = b"boom"
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

            def log_message(self, *args: Any) -> None:
                return

        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()
        cls.base = f"http://127.0.0.1:{cls.server.server_address[1]}"

    @classmethod
    def tearDownClass(cls) -> None:
        cls.server.shutdown()
        cls.server.server_close()

    def test_success_and_http_error_mapping(self):
        self.assertEqual(cli.request("GET", self.base + "/ok"), {"ok": True})
        with self.assertRaises(cli.ApiError) as ctx:
            cli.request("GET", self.base + "/missing")
        self.assertEqual((ctx.exception.status, ctx.exception.detail), (404, "unknown store: '99'"))
        with self.assertRaises(cli.ApiError) as ctx:
            cli.request("GET", self.base + "/err")
        self.assertEqual(ctx.exception.status, 500)

    def test_post_body_and_token_header(self):
        seen: dict[str, Any] = {}

        def handler(request: urllib.request.Request) -> None:
            seen["token"] = request.get_header("X-api-token")
            seen["body"] = json.loads(request.data.decode())

        opener = mock.Mock()
        opener.open.side_effect = lambda req, timeout: handler(req) or io.BytesIO(b"{}")
        with mock.patch.object(cli, "OPENER", opener):
            cli.request("POST", self.base + "/x", token="tok", body={"status": "expired"})
        self.assertEqual(seen, {"token": "tok", "body": {"status": "expired"}})

    def test_unreachable_server(self):
        with self.assertRaises(cli.ApiError) as ctx:
            cli.request("GET", "http://127.0.0.1:9/x", timeout=2)
        self.assertEqual(ctx.exception.status, 0)
        self.assertIn("无法连接", ctx.exception.detail)


if __name__ == "__main__":
    unittest.main()
