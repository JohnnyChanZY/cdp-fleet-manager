"""cdp_fleet.alerter - alert dispatch for the CDP Fleet Manager.

Alerts go to a Feishu group through a custom-bot webhook (optionally signed), to
an external command (alert text on stdin), or nowhere (log-only mode). One
:class:`AlertHub` fans an alert out to every configured channel concurrently,
applies a per-(kind, store, dedup_key) cooldown and keeps an in-memory plus an
on-disk (JSON lines) history. Channels must never raise; every failure degrades
to a ``{"ok": False, "detail": ...}`` delivery record.
"""
from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import json
import secrets
import time
import urllib.request
from collections import deque
from pathlib import Path
from typing import Any, Callable, Optional, Sequence

from .config import AppConfig
from .models import Alert, AlertKind

__all__ = [
    "AlertChannel",
    "FeishuWebhookChannel",
    "CommandChannel",
    "AlertHub",
    "format_alert_text",
    "feishu_sign",
]


def format_alert_text(alert_text: str, *, at_open_ids: Sequence[str] = (), simulated: bool = False) -> str:
    """Build the final message: optional @-mentions in front, simulation markers around the text.

    The marker is idempotent: a text that already carries it is left alone, so the daemon can
    store the marked text and the channel will not stamp it a second time.
    """
    mentions = " ".join(f'<at user_id="{open_id}"></at>' for open_id in at_open_ids if open_id)
    text = str(alert_text)
    if simulated and not text.startswith("【模拟】"):
        text = f"【模拟】{text}（模拟告警，用于验收测试）"
    if mentions:
        return f"{mentions} {text}"
    return text


def feishu_sign(secret: str, timestamp: int) -> str:
    """Feishu custom-bot signature: base64(HMAC-SHA256(key=secret, msg=f"{ts}\\n{secret}"))."""
    string_to_sign = f"{timestamp}\n{secret}"
    digest = hmac.new(secret.encode("utf-8"), string_to_sign.encode("utf-8"), hashlib.sha256).digest()
    return base64.b64encode(digest).decode("ascii")


def _interpret_feishu_response(response: Any) -> dict[str, Any]:
    """Map a Feishu webhook response to a delivery record; success iff code/StatusCode == 0."""
    if isinstance(response, dict):
        code = response.get("code", response.get("StatusCode"))
        if code == 0:
            detail = response.get("msg") or response.get("StatusMessage") or "accepted"
            return {"ok": True, "detail": str(detail)}
        return {"ok": False, "detail": json.dumps(response, ensure_ascii=False)[:500]}
    return {"ok": False, "detail": str(response)[:500]}


def _delivery(channel_name: str, result: Any) -> dict[str, Any]:
    """Normalize one channel outcome (or exception) into a delivery record."""
    if isinstance(result, BaseException):
        return {"channel": channel_name, "ok": False, "detail": f"{type(result).__name__}: {result}"}
    if not isinstance(result, dict):
        return {"channel": channel_name, "ok": False, "detail": str(result)[:500]}
    return {"channel": channel_name, "ok": bool(result.get("ok")), "detail": str(result.get("detail", ""))}


class AlertChannel:
    """Interface for one alert sink. Implementations must never raise from send()."""

    name: str = "channel"

    async def send(self, alert: Alert) -> dict[str, Any]:
        """Deliver ``alert``; returns ``{"ok": bool, "detail": str}``."""
        raise NotImplementedError


class FeishuWebhookChannel(AlertChannel):
    """Posts text messages to a Feishu custom-bot webhook (optionally signed)."""

    name = "feishu"

    def __init__(
        self,
        webhook_url: str,
        secret: str = "",
        at_open_ids: Sequence[str] = (),
        timeout: float = 10.0,
        post: Optional[Callable[[str, dict, float], dict]] = None,
    ) -> None:
        self.webhook_url = webhook_url
        self.secret = secret or ""
        self.at_open_ids = [str(open_id) for open_id in at_open_ids if open_id]
        self.timeout = float(timeout)
        self._post = post or self._post_urllib

    def build_payload(self, text: str, timestamp: Optional[int] = None) -> dict[str, Any]:
        """Webhook body: ``{"msg_type": "text", ...}`` plus timestamp/sign when a secret is set."""
        payload: dict[str, Any] = {"msg_type": "text", "content": {"text": text}}
        if self.secret:
            ts = int(time.time() if timestamp is None else timestamp)
            payload["timestamp"] = str(ts)
            payload["sign"] = feishu_sign(self.secret, ts)
        return payload

    async def send(self, alert: Alert) -> dict[str, Any]:
        text = format_alert_text(alert.text, at_open_ids=self.at_open_ids, simulated=alert.simulated)
        payload = self.build_payload(text)
        try:
            response = await asyncio.to_thread(self._post, self.webhook_url, payload, self.timeout)
        except Exception as exc:
            return {"ok": False, "detail": f"{type(exc).__name__}: {exc}"}
        return _interpret_feishu_response(response)

    @staticmethod
    def _post_urllib(url: str, payload: dict, timeout: float) -> dict:
        """Blocking POST used in production; runs inside ``asyncio.to_thread``.

        Uses an opener with an empty ProxyHandler so environment proxies are
        ignored - Feishu is reached directly.
        """
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        request = urllib.request.Request(url, data=body, headers={"Content-Type": "application/json"}, method="POST")
        with opener.open(request, timeout=timeout) as response:
            raw = response.read().decode("utf-8", "replace")
        try:
            parsed = json.loads(raw)
        except ValueError as exc:
            raise ValueError(f"non-JSON Feishu response: {raw[:200]!r}") from exc
        if not isinstance(parsed, dict):
            raise ValueError(f"unexpected Feishu response type: {type(parsed).__name__}")
        return parsed


class CommandChannel(AlertChannel):
    """Runs an external command and feeds it the alert text on stdin (escape hatch)."""

    name = "command"

    def __init__(self, command: str, timeout: float = 15.0) -> None:
        self.command = command
        self.timeout = float(timeout)

    async def send(self, alert: Alert) -> dict[str, Any]:
        try:
            proc = await asyncio.create_subprocess_shell(
                self.command,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
        except Exception as exc:
            return {"ok": False, "detail": f"{type(exc).__name__}: {exc}"}
        try:
            stdout, stderr = await asyncio.wait_for(proc.communicate(alert.text.encode("utf-8")), self.timeout)
        except asyncio.TimeoutError:
            proc.kill()
            try:
                await proc.wait()
            except Exception:
                pass
            return {"ok": False, "detail": f"command timed out after {self.timeout}s"}
        except Exception as exc:
            proc.kill()
            return {"ok": False, "detail": f"{type(exc).__name__}: {exc}"}
        if proc.returncode == 0:
            detail = stdout.decode("utf-8", "replace").strip()[:500] or "command ok"
            return {"ok": True, "detail": detail}
        detail = (stderr or stdout).decode("utf-8", "replace").strip()[:500]
        return {"ok": False, "detail": f"exit {proc.returncode}: {detail}"}


class AlertHub:
    """Cooldown-aware, multi-channel alert dispatcher with local history.

    ``fire`` never raises for channel problems; it only returns ``None`` when a
    duplicate alert hits the cooldown window. Simulated alerts bypass the
    cooldown (and do not refresh it) so acceptance tests stay repeatable.
    """

    def __init__(
        self,
        channels: Sequence[AlertChannel] = (),
        cooldown_seconds: int = 1800,
        max_history: int = 200,
        history_path: Optional[Path] = None,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.channels: list[AlertChannel] = list(channels)
        self.cooldown_seconds = int(cooldown_seconds)
        self.history_path = Path(history_path) if history_path is not None else None
        self._max_history = max_history
        self._clock = clock
        self._history: deque[Alert] = deque(maxlen=max_history)
        self._last_fired: dict[tuple[str, str, str], float] = {}

    @classmethod
    def from_config(cls, config: AppConfig) -> "AlertHub":
        """Build the hub from ``config.alerts``; history lives in ``config.paths.state_dir``."""
        alerts = config.alerts
        channels: list[AlertChannel] = []
        if not alerts.log_only:
            if alerts.feishu.webhook_url:
                channels.append(
                    FeishuWebhookChannel(
                        alerts.feishu.webhook_url,
                        secret=alerts.feishu.webhook_secret,
                        at_open_ids=alerts.at_open_ids,
                        timeout=alerts.feishu.timeout,
                    )
                )
            if alerts.command:
                channels.append(CommandChannel(alerts.command))
        history_path = Path(config.paths.state_dir) / "alerts.jsonl"
        try:
            history_path.parent.mkdir(parents=True, exist_ok=True)
        except OSError:
            pass  # state dir creation is best effort; history writes degrade the same way
        return cls(
            channels=channels,
            cooldown_seconds=alerts.cooldown_minutes * 60,
            history_path=history_path,
        )

    async def fire(
        self,
        kind: AlertKind | str,
        text: str,
        *,
        store: Optional[str] = None,
        level: str = "warning",
        simulated: bool = False,
        dedup_key: Optional[str] = None,
    ) -> Optional[Alert]:
        """Dispatch one alert to all channels; None when blocked by the cooldown."""
        kind_value = kind.value if isinstance(kind, AlertKind) else str(kind)
        now = float(self._clock())
        key = (kind_value, store or "", dedup_key or "")
        if not simulated:
            last = self._last_fired.get(key)
            if last is not None and (now - last) < self.cooldown_seconds:
                return None  # duplicate within the cooldown window
            self._last_fired[key] = now
        alert = Alert(
            id=f"{kind_value}-{int(now * 1000)}-{secrets.token_hex(2)}",
            kind=kind_value,
            level=level,
            text=text,
            store=store,
            created_at=now,
            simulated=simulated,
        )
        if self.channels:
            results = await asyncio.gather(*(channel.send(alert) for channel in self.channels), return_exceptions=True)
            for channel, result in zip(self.channels, results):
                alert.deliveries.append(_delivery(channel.name, result))
        else:
            alert.deliveries.append({"channel": "log", "ok": True, "detail": "no channel configured; recorded locally"})
        self._history.append(alert)
        self._write_history(alert)
        return alert

    def recent(self, limit: int = 50) -> list[Alert]:
        """The newest ``limit`` alerts, newest first."""
        items = list(self._history)
        items.reverse()
        return items[:limit]

    def _write_history(self, alert: Alert) -> None:
        if self.history_path is None:
            return
        try:
            self.history_path.parent.mkdir(parents=True, exist_ok=True)
            with open(self.history_path, "a", encoding="utf-8") as handle:
                handle.write(json.dumps(alert.to_dict(), ensure_ascii=False) + "\n")
        except OSError:
            pass  # history is best effort; alerting must not break the daemon
