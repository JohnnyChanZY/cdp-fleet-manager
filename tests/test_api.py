"""Tests for cdp_fleet.api (REST contract) with a fake manager/prober behind a real Daemon."""
from __future__ import annotations

import time
import unittest
from pathlib import Path
from typing import Any

from fastapi.testclient import TestClient

from cdp_fleet.alerter import AlertHub
from cdp_fleet.api import STATIC_DIR, create_app
from cdp_fleet.config import AppConfig
from cdp_fleet.daemon import Daemon
from cdp_fleet.models import InstanceState

from fakes import FakeManager, FakeProber


def make_config(**overrides: Any) -> AppConfig:
    data: dict[str, Any] = {"instances": [{"store": "41", "port": 9241}, {"store": "104", "port": 9204, "mode": "ondemand"}]}
    data.update(overrides)
    return AppConfig.model_validate(data)


class ApiTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self.config = make_config()
        self.manager = FakeManager(self.config.instance_specs())
        self.hub = AlertHub()
        self.prober = FakeProber()
        self.daemon = Daemon(self.config, manager=self.manager, prober=self.prober, alert_hub=self.hub)
        self.client = TestClient(create_app(self.config, daemon=self.daemon, autostart=False))
        self.client.__enter__()
        self.addCleanup(self.client.__exit__, None, None, None)

    def wait_for_alerts(self, count: int, timeout: float = 3.0) -> list[dict[str, Any]]:
        deadline = time.time() + timeout
        while True:
            alerts = self.client.get("/api/alerts").json()["alerts"]
            if len(alerts) >= count or time.time() > deadline:
                return alerts
            time.sleep(0.02)


class InstanceEndpoints(ApiTestCase):
    def test_list_instances_shape(self):
        data = self.client.get("/api/instances").json()
        self.assertIn("server_time", data)
        self.assertEqual(data["system"]["threshold_pct"], 80.0)
        stores = [inst["store"] for inst in data["instances"]]
        self.assertEqual(stores, ["41", "104"])
        first = data["instances"][0]
        for key in ("port", "cdp_url", "state", "mode", "login_state", "tabs", "memory_mb", "last_seen_at", "profile_dir", "lock_file"):
            self.assertIn(key, first)
        self.assertEqual(first["cdp_url"], "http://127.0.0.1:9241")
        self.assertIn("status", first["login_state"])

    def test_single_instance_and_unknown_store(self):
        one = self.client.get("/api/instances/05-is-not-configured/104".replace("05-is-not-configured/", "")).json()["instance"]
        self.assertEqual(one["port"], 9204)
        self.assertEqual(self.client.get("/api/instances/99").status_code, 404)
        self.assertEqual(self.client.get("/api/instances/99/login_state").status_code, 404)
        self.assertEqual(self.client.post("/api/instances/99/start").status_code, 404)

    def test_actions_pass_wait_and_timeout_to_manager(self):
        response = self.client.post("/api/instances/41/start?wait=false&timeout=3")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(("start", "41", "user", False, 3.0), self.manager.calls[-1])
        self.assertTrue(response.json()["ok"])
        self.assertEqual(response.json()["instance"]["state"], "running")

        response = self.client.post("/api/instances/41/stop")
        self.assertEqual(("stop", "41", "user", True, None), self.manager.calls[-1])
        self.assertTrue(response.json()["ok"])
        self.assertEqual(response.json()["instance"]["state"], "stopped")

        self.client.post("/api/instances/41/restart")
        self.assertEqual(self.manager.calls[-1][0], "restart")

    def test_start_all_scopes_and_stop_all(self):
        started = self.client.post("/api/instances/start-all").json()
        self.assertEqual([inst["store"] for inst in started["instances"]], ["41"])  # persistent only
        self.assertIn(("start_all", "persistent"), self.manager.calls)
        everything = self.client.post("/api/instances/start-all?scope=all").json()
        self.assertEqual([inst["store"] for inst in everything["instances"]], ["41", "104"])
        self.assertEqual(self.client.post("/api/instances/start-all?scope=bogus").status_code, 400)
        stopped = self.client.post("/api/instances/stop-all")
        self.assertIn(("stop_all", "user"), self.manager.calls)
        self.assertTrue(all(inst["state"] == "stopped" for inst in stopped.json()["instances"]))

    def test_manager_failures_map_to_503_and_500(self):
        original = self.manager.start

        async def shutting_down(*args, **kwargs):
            raise RuntimeError("manager is shutting down")

        async def broken(*args, **kwargs):
            raise ValueError("chrome exploded")

        self.manager.start = shutting_down
        response = self.client.post("/api/instances/41/start")
        self.assertEqual(response.status_code, 503)
        self.manager.start = broken
        response = self.client.post("/api/instances/41/start")
        self.assertEqual(response.status_code, 500)
        self.assertIn("chrome exploded", response.json()["detail"])
        self.manager.start = original


class LoginEndpoints(ApiTestCase):
    def test_login_state_and_on_demand_probe(self):
        self.manager.states["41"] = InstanceState.RUNNING
        state = self.client.get("/api/instances/41/login_state").json()
        self.assertEqual(state["store"], "41")
        self.assertEqual(state["status"], "unknown")
        response = self.client.post("/api/instances/41/probe")
        self.assertEqual(self.prober.calls, [9241])
        self.assertTrue(response.json()["ok"])
        self.assertEqual(response.json()["instance"]["login_state"]["status"], "logged_in")
        self.assertEqual(self.client.get("/api/instances/41/login_state").json()["shop_name"], "测试店")

    def test_simulation_roundtrip(self):
        self.manager.states["41"] = InstanceState.RUNNING
        response = self.client.post("/api/instances/41/login_state/simulate", json={"status": "expired"})
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.json()["simulated"])
        state = self.client.get("/api/instances/41/login_state").json()
        self.assertEqual(state["status"], "expired")
        self.assertEqual(state["simulated"], "expired")

        alerts = self.wait_for_alerts(1)
        self.assertEqual(alerts[0]["kind"], "login_expired")
        self.assertTrue(alerts[0]["simulated"])
        self.assertTrue(alerts[0]["delivered"])  # recorded locally when no channel is configured
        self.assertEqual(alerts[0]["deliveries"][0]["channel"], "log")

        cleared = self.client.delete("/api/instances/41/login_state/simulate").json()
        self.assertFalse(cleared["simulated"])
        self.assertEqual(cleared["status"], "logged_in")

    def test_simulation_rejects_bad_status(self):
        self.assertEqual(self.client.post("/api/instances/41/login_state/simulate", json={"status": "nope"}).status_code, 400)
        self.assertEqual(self.client.post("/api/instances/41/login_state/simulate", json={"status": "offline"}).status_code, 400)

    def test_instance_list_carries_login_state(self):
        self.manager.states["41"] = InstanceState.RUNNING
        self.client.post("/api/instances/41/probe")
        listed = {inst["store"]: inst for inst in self.client.get("/api/instances").json()["instances"]}
        self.assertEqual(listed["41"]["login_state"]["status"], "logged_in")
        self.assertEqual(listed["104"]["login_state"]["status"], "unknown")


class MiscEndpoints(ApiTestCase):
    def test_alerts_empty_and_ordered_newest_first(self):
        self.assertEqual(self.client.get("/api/alerts").json(), {"alerts": []})
        self.manager.states["41"] = InstanceState.RUNNING
        self.client.post("/api/instances/41/login_state/simulate", json={"status": "expired"})
        alerts = self.wait_for_alerts(1)
        self.assertEqual(len(alerts), 1)
        self.assertEqual(alerts[0]["store"], "41")
        self.assertEqual(self.client.get("/api/alerts?limit=0").status_code, 422)

    def test_config_is_masked(self):
        self.config.alerts.feishu.webhook_url = "https://open.feishu.cn/open-apis/bot/v2/hook/xyz"
        shown = self.client.get("/api/config").json()
        self.assertEqual(shown["config"]["alerts"]["feishu"]["webhook_url"], "***")
        self.assertNotIn("hook/xyz", str(shown))
        self.assertEqual(shown["config"]["instances"][0]["port"], 9241)

    def test_memory_simulation(self):
        response = self.client.post("/api/system/memory-simulate", json={"usage_pct": 85})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["system"]["mem_usage_pct"], 50.0)
        self.assertEqual(self.manager.memory_simulations, [85.0])
        self.client.delete("/api/system/memory-simulate")
        self.assertEqual(self.manager.memory_simulations, [85.0, None])
        self.assertEqual(self.client.post("/api/system/memory-simulate", json={"usage_pct": 150}).status_code, 422)

    def test_healthz_without_daemon_lifecycle(self):
        data = self.client.get("/healthz").json()
        self.assertTrue(data["ok"])
        self.assertIn("version", data)
        self.assertNotIn("uptime_s", data)  # daemon was injected but never started

    @unittest.skipUnless((STATIC_DIR / "index.html").is_file(), "web panel not built")
    def test_root_serves_panel(self):
        response = self.client.get("/")
        self.assertEqual(response.status_code, 200)
        self.assertIn("CDP Fleet Manager", response.text)
        self.assertNotIn("http://", response.text.split("<script")[0].split("src=")[0][:200] or "x")


class AuthTests(unittest.TestCase):
    def test_token_required_for_api_but_not_health(self):
        config = make_config(server={"auth_token": "s3cret"})
        daemon = Daemon(config, manager=FakeManager(config.instance_specs()), prober=FakeProber(), alert_hub=AlertHub())
        with TestClient(create_app(config, daemon=daemon, autostart=False)) as client:
            self.assertEqual(client.get("/healthz").status_code, 200)
            self.assertEqual(client.get("/api/instances").status_code, 401)
            self.assertEqual(client.get("/api/instances", headers={"X-Api-Token": "wrong"}).status_code, 401)
            self.assertEqual(client.get("/api/instances", headers={"X-Api-Token": "s3cret"}).status_code, 200)
            self.assertEqual(client.get("/api/instances?token=s3cret").status_code, 200)
            self.assertEqual(client.post("/api/instances/41/start").status_code, 401)

    def test_no_token_means_open(self):
        config = make_config()
        daemon = Daemon(config, manager=FakeManager(config.instance_specs()), prober=FakeProber(), alert_hub=AlertHub())
        with TestClient(create_app(config, daemon=daemon, autostart=False)) as client:
            self.assertEqual(client.get("/api/instances").status_code, 200)
            self.assertEqual(client.get("/api/does-not-exist").status_code, 404)


class HelpersTests(unittest.TestCase):
    def test_make_config_keeps_store_strings(self):
        config = make_config(instances=[{"store": "05", "port": 9205}])
        self.assertEqual(config.instances[0].store, "05")
        self.assertTrue(Path("cdp_fleet").joinpath("static").name == "static")


if __name__ == "__main__":
    unittest.main()
