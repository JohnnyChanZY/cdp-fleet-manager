"""Tests for cdp_fleet.alerter: text formatting, Feishu payload/signing, and AlertHub behaviour."""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from cdp_fleet.alerter import (
    AlertChannel,
    AlertHub,
    CommandChannel,
    FeishuWebhookChannel,
    format_alert_text,
)
from cdp_fleet.config import AlertsConfig, AppConfig, FeishuConfig, PathsConfig
from cdp_fleet.models import Alert, AlertKind


class FakeClock:
    """Deterministic clock for cooldown tests."""

    def __init__(self, start: float = 1000.0) -> None:
        self.now = start

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


class FakeChannel(AlertChannel):
    """Channel double that records sent alerts and can fail in two ways."""

    def __init__(self, name: str = "fake", result=None, error: Exception = None):
        self.name = name
        self.result = result or {"ok": True, "detail": "sent"}
        self.error = error
        self.sent: list[Alert] = []

    async def send(self, alert: Alert) -> dict:
        self.sent.append(alert)
        if self.error is not None:
            raise self.error
        return dict(self.result)


def make_alert(text: str = "session gone", simulated: bool = False) -> Alert:
    return Alert(id="a1", kind="login_expired", level="warning", text=text, simulated=simulated)


class FormatAlertTextTests(unittest.TestCase):
    def test_plain_text_unchanged(self):
        self.assertEqual(format_alert_text("session expired"), "session expired")

    def test_at_prefixes(self):
        text = format_alert_text("hi", at_open_ids=["ou_1", "ou_2"])
        self.assertEqual(text, '<at user_id="ou_1"></at> <at user_id="ou_2"></at> hi')

    def test_simulated_marker(self):
        text = format_alert_text("hi", simulated=True)
        self.assertEqual(text, "【模拟】hi（模拟告警，用于验收测试）")

    def test_at_and_simulated_combined(self):
        text = format_alert_text("hi", at_open_ids=["ou_1"], simulated=True)
        self.assertEqual(text, '<at user_id="ou_1"></at> 【模拟】hi（模拟告警，用于验收测试）')


class FeishuWebhookChannelTests(unittest.IsolatedAsyncioTestCase):
    async def test_payload_and_signature_with_injected_clock(self):
        captured = {}

        def post(url, payload, timeout):  # injected instead of the real urllib POST
            captured.update(url=url, payload=payload, timeout=timeout)
            return {"code": 0, "msg": "success"}

        channel = FeishuWebhookChannel("https://example.invalid/hook", secret="topsecret", timeout=3.5, post=post)
        with mock.patch("time.time", return_value=1700000000.0):
            result = await channel.send(make_alert("gone"))
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["detail"], "success")
        self.assertEqual(captured["url"], "https://example.invalid/hook")
        self.assertEqual(captured["timeout"], 3.5)
        payload = captured["payload"]
        self.assertEqual(payload["msg_type"], "text")
        self.assertEqual(payload["content"]["text"], "gone")
        self.assertEqual(payload["timestamp"], "1700000000")
        # Expected HMAC computed independently: key=secret, message=f"{ts}\n{secret}".
        digest = hmac.new(b"topsecret", b"1700000000\ntopsecret", hashlib.sha256).digest()
        self.assertEqual(payload["sign"], base64.b64encode(digest).decode("ascii"))

    async def test_no_secret_means_no_timestamp_or_sign(self):
        captured = {}

        def post(url, payload, timeout):
            captured["payload"] = payload
            return {"code": 0}

        channel = FeishuWebhookChannel("https://example.invalid/hook", post=post)
        await channel.send(make_alert("gone"))
        self.assertNotIn("timestamp", captured["payload"])
        self.assertNotIn("sign", captured["payload"])

    async def test_response_mapping_success(self):
        for response in ({"code": 0}, {"StatusCode": 0, "StatusMessage": "ok"}):
            channel = FeishuWebhookChannel("https://x/hook", post=lambda url, payload, timeout, r=response: r)
            result = await channel.send(make_alert())
            self.assertTrue(result["ok"], result)

    async def test_response_mapping_failure(self):
        channel = FeishuWebhookChannel(
            "https://x/hook", post=lambda url, payload, timeout: {"code": 19021, "msg": "sign match fail"}
        )
        result = await channel.send(make_alert())
        self.assertFalse(result["ok"])
        self.assertIn("19021", result["detail"])

    async def test_post_exception_reported_as_failure(self):
        def post(url, payload, timeout):
            raise RuntimeError("network down")

        channel = FeishuWebhookChannel("https://x/hook", post=post)
        result = await channel.send(make_alert())
        self.assertFalse(result["ok"])
        self.assertIn("RuntimeError", result["detail"])
        self.assertIn("network down", result["detail"])

    async def test_at_and_simulated_reach_payload_text(self):
        captured = {}

        def post(url, payload, timeout):
            captured["payload"] = payload
            return {"code": 0}

        channel = FeishuWebhookChannel("https://x/hook", at_open_ids=["ou_9"], post=post)
        await channel.send(make_alert("gone", simulated=True))
        self.assertEqual(captured["payload"]["content"]["text"], '<at user_id="ou_9"></at> 【模拟】gone（模拟告警，用于验收测试）')


class CommandChannelTests(unittest.IsolatedAsyncioTestCase):
    async def test_command_receives_text_on_stdin(self):
        command = f'"{__import__("sys").executable}" -c "import sys; sys.stdout.write(\'ack \' + sys.stdin.read())"'
        channel = CommandChannel(command=command, timeout=15.0)
        result = await channel.send(make_alert("ping"))
        self.assertTrue(result["ok"], result)
        self.assertIn("ack ping", result["detail"])

    async def test_failing_command_reports_false(self):
        channel = CommandChannel(command="definitely-not-a-real-command-xyz")
        result = await channel.send(make_alert("ping"))
        self.assertFalse(result["ok"])
        self.assertTrue(result["detail"])


class AlertHubTests(unittest.IsolatedAsyncioTestCase):
    async def test_cooldown_blocks_second_identical_alert(self):
        clock = FakeClock()
        hub = AlertHub(channels=[], cooldown_seconds=600, clock=clock)
        first = await hub.fire("login_expired", "one", store="41")
        second = await hub.fire(AlertKind.LOGIN_EXPIRED, "two", store="41")
        self.assertIsNotNone(first)
        self.assertIsNone(second)

    async def test_cooldown_is_per_store(self):
        clock = FakeClock()
        hub = AlertHub(channels=[], cooldown_seconds=600, clock=clock)
        a = await hub.fire("login_expired", "a", store="41")
        b = await hub.fire("login_expired", "b", store="16")
        self.assertIsNotNone(a)
        self.assertIsNotNone(b)

    async def test_cooldown_expires(self):
        clock = FakeClock()
        hub = AlertHub(channels=[], cooldown_seconds=600, clock=clock)
        await hub.fire("login_expired", "one", store="41")
        clock.advance(601)
        again = await hub.fire("login_expired", "two", store="41")
        self.assertIsNotNone(again)

    async def test_simulated_bypasses_cooldown(self):
        clock = FakeClock()
        hub = AlertHub(channels=[], cooldown_seconds=600, clock=clock)
        await hub.fire("login_expired", "real one", store="41")
        sim = await hub.fire("login_expired", "sim", store="41", simulated=True)
        self.assertIsNotNone(sim)
        clock.advance(1)  # a simulated fire must not refresh the cooldown either
        blocked = await hub.fire("login_expired", "real two", store="41")
        self.assertIsNone(blocked)

    async def test_deliveries_recorded_per_channel(self):
        good = FakeChannel("good", result={"ok": True, "detail": "fine"})
        bad = FakeChannel("bad", result={"ok": False, "detail": "nope"})
        hub = AlertHub(channels=[good, bad], cooldown_seconds=600)
        alert = await hub.fire("login_expired", "text", store="41")
        self.assertEqual([d["channel"] for d in alert.deliveries], ["good", "bad"])
        self.assertEqual([d["ok"] for d in alert.deliveries], [True, False])
        self.assertEqual([d["detail"] for d in alert.deliveries], ["fine", "nope"])
        self.assertEqual(len(good.sent), 1)

    async def test_channel_exception_recorded_as_failure(self):
        boom = FakeChannel("boom", error=RuntimeError("socket down"))
        hub = AlertHub(channels=[boom], cooldown_seconds=600)
        alert = await hub.fire("crash_loop", "text")
        self.assertFalse(alert.deliveries[0]["ok"])
        self.assertIn("RuntimeError", alert.deliveries[0]["detail"])
        self.assertIn("socket down", alert.deliveries[0]["detail"])

    async def test_no_channels_records_log_delivery(self):
        hub = AlertHub(channels=[], cooldown_seconds=600)
        alert = await hub.fire("login_expired", "text")
        self.assertEqual(
            alert.deliveries,
            [{"channel": "log", "ok": True, "detail": "no channel configured; recorded locally"}],
        )
        self.assertTrue(alert.delivered)

    async def test_history_file_written_line_by_line(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "state" / "alerts.jsonl"
            hub = AlertHub(channels=[], cooldown_seconds=600, history_path=path)
            await hub.fire("login_expired", "first", store="41")
            await hub.fire(AlertKind.LOGIN_EXPIRED, "second", store="16")
            lines = path.read_text(encoding="utf-8").splitlines()
            self.assertEqual(len(lines), 2)
            first = json.loads(lines[0])
            self.assertEqual(first["text"], "first")
            self.assertEqual(first["store"], "41")
            self.assertTrue(first["delivered"])

    async def test_recent_is_newest_first_with_limit(self):
        clock = FakeClock()
        hub = AlertHub(channels=[], cooldown_seconds=0, clock=clock)
        for i in range(3):
            clock.advance(1)
            await hub.fire("login_expired", f"m{i}", store="41", dedup_key=f"k{i}")
        self.assertEqual([a.text for a in hub.recent()], ["m2", "m1", "m0"])
        self.assertEqual([a.text for a in hub.recent(limit=2)], ["m2", "m1"])


class FromConfigTests(unittest.TestCase):
    def test_log_only_has_no_channels(self):
        with tempfile.TemporaryDirectory() as tmp:
            config = AppConfig(
                alerts=AlertsConfig(log_only=True, feishu=FeishuConfig(webhook_url="https://x/hook")),
                paths=PathsConfig(state_dir=tmp),
            )
            hub = AlertHub.from_config(config)
            self.assertEqual(hub.channels, [])
            self.assertEqual(hub.history_path, Path(tmp) / "alerts.jsonl")

    def test_webhook_and_command_channels(self):
        with tempfile.TemporaryDirectory() as tmp:
            config = AppConfig(
                alerts=AlertsConfig(
                    cooldown_minutes=5,
                    feishu=FeishuConfig(webhook_url="https://x/hook", webhook_secret="s"),
                    command="send-alert.sh",
                ),
                paths=PathsConfig(state_dir=tmp),
            )
            hub = AlertHub.from_config(config)
            self.assertEqual([c.name for c in hub.channels], ["feishu", "command"])
            self.assertEqual(hub.cooldown_seconds, 300)
            self.assertEqual(hub.channels[0].webhook_url, "https://x/hook")
            self.assertEqual(hub.channels[0].secret, "s")
            self.assertEqual(hub.channels[1].command, "send-alert.sh")

    def test_command_only_channel(self):
        with tempfile.TemporaryDirectory() as tmp:
            config = AppConfig(alerts=AlertsConfig(command="notify.sh"), paths=PathsConfig(state_dir=tmp))
            hub = AlertHub.from_config(config)
            self.assertEqual([c.name for c in hub.channels], ["command"])

    def test_state_dir_parent_created_best_effort(self):
        with tempfile.TemporaryDirectory() as tmp:
            state_dir = Path(tmp) / "deep" / "state"
            config = AppConfig(alerts=AlertsConfig(log_only=True), paths=PathsConfig(state_dir=str(state_dir)))
            hub = AlertHub.from_config(config)
            self.assertTrue(state_dir.is_dir())
            self.assertEqual(hub.history_path, state_dir / "alerts.jsonl")


if __name__ == "__main__":
    unittest.main()
