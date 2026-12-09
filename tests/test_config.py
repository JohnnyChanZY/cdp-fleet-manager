"""Tests for cdp_fleet.config: port plan, derived paths, YAML loading, env overrides, validation."""
from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path

from cdp_fleet.config import DEFAULT_PORT_PLAN, AppConfig, load_config, resolve_config_path
from cdp_fleet.models import InstanceMode


class DefaultsTests(unittest.TestCase):
    def test_port_plan_and_modes(self):
        config = AppConfig()
        ports = {inst.store: inst.port for inst in config.instances}
        self.assertEqual(ports, DEFAULT_PORT_PLAN)
        self.assertEqual(ports["05"], 9205)  # leading zero kept, port from the plan
        modes = {inst.store: inst.mode for inst in config.instances}
        self.assertEqual(modes["41"], InstanceMode.PERSISTENT)
        self.assertEqual(modes["104"], InstanceMode.ONDEMAND)

    def test_instance_specs_derive_paths_from_plan(self):
        specs = {spec.store: spec for spec in AppConfig().instance_specs()}
        self.assertEqual(specs["41"].profile_dir, Path("/home/pc/cdp-profiles/jd41"))
        self.assertEqual(specs["41"].lock_file, Path("/home/pc/.openclaw/workspace/tmp/cdp-jd41.lock"))
        self.assertEqual(specs["05"].profile_dir.name, "jd05")
        self.assertEqual(specs["05"].lock_file.name, "cdp-jd05.lock")
        self.assertTrue(specs["41"].autostart)          # persistent => started at boot
        self.assertFalse(specs["104"].autostart)        # on-demand => only on request
        self.assertEqual(specs["104"].mode, InstanceMode.ONDEMAND)
        self.assertTrue(all(spec.chrome_path.endswith("chrome-linux64/chrome") for spec in specs.values()))
        # the marker must be exactly the argv token used on the command line
        self.assertEqual(specs["41"].profile_marker, "--user-data-dir=" + str(specs["41"].profile_dir))
        self.assertEqual(specs["41"].cdp_url, "http://127.0.0.1:9241")

    def test_instance_overrides(self):
        config = AppConfig.model_validate(
            {
                "instances": [
                    {"store": "41", "port": 9241, "profile_dir": "/data/p1", "lock_file": "/tmp/l1.lock", "chrome_path": "/opt/chrome", "extra_args": ["--window-size=1200,800"]},
                ],
                "chrome": {"path": "/default/chrome", "extra_args": ["--foo"]},
            }
        )
        spec = config.instance_specs()[0]
        self.assertEqual(spec.profile_dir, Path("/data/p1"))
        self.assertEqual(spec.lock_file, Path("/tmp/l1.lock"))
        self.assertEqual(spec.chrome_path, "/opt/chrome")
        self.assertEqual(spec.extra_args, ["--foo", "--window-size=1200,800"])

    def test_integer_store_becomes_string(self):
        config = AppConfig.model_validate({"instances": [{"store": 41, "port": 9241}]})
        self.assertEqual(config.instances[0].store, "41")


class ValidationTests(unittest.TestCase):
    def _assert_invalid(self, instances, **extra):
        with self.assertRaises(ValueError):
            AppConfig.model_validate({"instances": instances, **extra})

    def test_duplicate_store(self):
        self._assert_invalid([{"store": "41", "port": 9241}, {"store": "41", "port": 9242}])

    def test_duplicate_port(self):
        self._assert_invalid([{"store": "41", "port": 9241}, {"store": "31", "port": 9241}])

    def test_server_port_collision(self):
        self._assert_invalid([{"store": "41", "port": 8787}], server={"port": 8787})

    def test_bad_lock_mode(self):
        with self.assertRaises(ValueError):
            AppConfig.model_validate({"lock": {"mode": "whatever"}})

    def test_empty_store(self):
        self._assert_invalid([{"store": "  ", "port": 9241}])


class LoadingTests(unittest.TestCase):
    def test_yaml_roundtrip_and_source_path(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "config.yaml"
            path.write_text(
                'server:\n  port: 9000\ninstances:\n  - store: "05"\n    port: 9205\n    expected_shop_name: 五号店\n',
                encoding="utf-8",
            )
            config = load_config(str(path))
            self.assertEqual(config.server.port, 9000)
            self.assertEqual([spec.store for spec in config.instance_specs()], ["05"])
            self.assertEqual(config.instance_specs()[0].expected_shop_name, "五号店")
            self.assertEqual(config.source_path, str(path))
            self.assertEqual(config.daemon_base_url(), "http://127.0.0.1:9000")

    def test_explicit_missing_path_raises(self):
        with self.assertRaises(FileNotFoundError):
            load_config("/nonexistent/config.yaml")

    def test_env_overrides_secrets_and_sanitized_masks_them(self):
        env = {
            "CDP_FLEET_FEISHU_WEBHOOK_URL": "https://open.feishu.cn/open-apis/bot/v2/hook/abc",
            "CDP_FLEET_FEISHU_WEBHOOK_SECRET": "s3cret",
            "CDP_FLEET_AUTH_TOKEN": "tok",
        }
        config = AppConfig().apply_env(env)
        self.assertEqual(config.alerts.feishu.webhook_url, env["CDP_FLEET_FEISHU_WEBHOOK_URL"])
        masked = config.sanitized()
        json.dumps(masked)  # must stay JSON-serializable
        self.assertEqual(masked["alerts"]["feishu"]["webhook_url"], "***")
        self.assertEqual(masked["alerts"]["feishu"]["webhook_secret"], "***")
        self.assertEqual(masked["server"]["auth_token"], "***")
        self.assertNotIn("s3cret", json.dumps(masked))

    def test_unrelated_env_is_ignored(self):
        config = AppConfig().apply_env({"SOMETHING_ELSE": "x"})
        self.assertEqual(config.alerts.feishu.webhook_url, "")

    def test_resolve_config_path_prefers_environment(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "c.yaml"
            path.write_text("server:\n  port: 9100\n", encoding="utf-8")
            old = os.environ.get("CDP_FLEET_CONFIG")
            os.environ["CDP_FLEET_CONFIG"] = str(path)
            try:
                self.assertEqual(resolve_config_path(), path)
                self.assertEqual(load_config().server.port, 9100)
            finally:
                if old is None:
                    os.environ.pop("CDP_FLEET_CONFIG", None)
                else:
                    os.environ["CDP_FLEET_CONFIG"] = old


if __name__ == "__main__":
    unittest.main()
