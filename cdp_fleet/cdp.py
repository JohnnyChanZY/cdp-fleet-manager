"""cdp_fleet.cdp - minimal Chrome DevTools Protocol client (HTTP + WebSocket).

Only what the fleet manager needs:
  * the HTTP half (/json/version, /json/list) for liveness, tabs and endpoints,
  * short-lived WebSocket calls (Runtime.evaluate, Target.createTarget, ...).

All functions talk to 127.0.0.1 only and ignore proxy environment variables.
"""
from __future__ import annotations

import asyncio
import json
from typing import Any, Optional, Sequence

import httpx

try:  # websockets >= 13
    from websockets.asyncio.client import connect as _ws_connect
except ImportError:  # pragma: no cover - older websockets releases
    from websockets import connect as _ws_connect  # type: ignore

try:
    from websockets.exceptions import WebSocketException as _WsError
except Exception:  # pragma: no cover
    class _WsError(OSError):  # type: ignore
        pass

__all__ = [
    "CdpError",
    "CdpTimeout",
    "CdpHttpClient",
    "cdp_call",
    "evaluate",
    "browser_close",
    "create_tab",
    "close_tab",
    "page_targets",
    "pick_page_target",
]

DEFAULT_HOST = "127.0.0.1"
_MAX_WS_SIZE = 64 * 1024 * 1024


class CdpError(Exception):
    """Any DevTools protocol failure (transport, protocol error, bad payload)."""


class CdpTimeout(CdpError):
    """The browser did not answer in time."""


def _loads(raw: Any) -> dict[str, Any]:
    if isinstance(raw, bytes):
        raw = raw.decode("utf-8", "replace")
    try:
        msg = json.loads(raw)
    except ValueError as exc:
        raise CdpError(f"invalid JSON from DevTools websocket: {exc}") from exc
    if not isinstance(msg, dict):
        raise CdpError("unexpected non-object message from DevTools websocket")
    return msg


class CdpHttpClient:
    """HTTP half of the DevTools protocol (``/json/*`` endpoints)."""

    def __init__(self, timeout: float = 3.0, client: Optional[httpx.AsyncClient] = None) -> None:
        self._client = client or httpx.AsyncClient(timeout=timeout, trust_env=False)
        self._owns_client = client is None

    async def _get_json(self, url: str) -> Any:
        try:
            response = await self._client.get(url)
        except httpx.HTTPError as exc:
            raise CdpError(f"DevTools HTTP request failed: {exc}") from exc
        if response.status_code != 200:
            raise CdpError(f"DevTools HTTP {response.status_code}: {response.text[:200]}")
        try:
            return response.json()
        except ValueError as exc:
            raise CdpError(f"DevTools HTTP returned invalid JSON: {exc}") from exc

    async def version(self, port: int, host: str = DEFAULT_HOST) -> dict[str, Any]:
        """Browser metadata from /json/version (raises CdpError when unreachable)."""
        return await self._get_json(f"http://{host}:{port}/json/version")

    async def targets(self, port: int, host: str = DEFAULT_HOST) -> list[dict[str, Any]]:
        """All targets from /json/list."""
        data = await self._get_json(f"http://{host}:{port}/json/list")
        if not isinstance(data, list):
            raise CdpError("/json/list did not return a list")
        return [item for item in data if isinstance(item, dict)]

    async def browser_ws_url(self, port: int, host: str = DEFAULT_HOST) -> str:
        """WebSocket URL of the browser-level endpoint."""
        info = await self.version(port, host)
        ws_url = info.get("webSocketDebuggerUrl")
        if not ws_url:
            raise CdpError("/json/version has no webSocketDebuggerUrl")
        return str(ws_url)

    async def aclose(self) -> None:
        if self._owns_client:
            await self._client.aclose()


async def cdp_call(
    ws_url: str,
    method: str,
    params: Optional[dict[str, Any]] = None,
    *,
    timeout: float = 10.0,
    open_timeout: float = 5.0,
) -> dict[str, Any]:
    """Open a websocket, send one command and return its ``result`` object."""
    try:
        async with _ws_connect(
            ws_url, open_timeout=open_timeout, close_timeout=1.0, max_size=_MAX_WS_SIZE
        ) as ws:
            await ws.send(json.dumps({"id": 1, "method": method, "params": params or {}}))
            while True:
                raw = await asyncio.wait_for(ws.recv(), timeout)
                msg = _loads(raw)
                if msg.get("id") != 1:
                    continue  # event pushed before the response
                if "error" in msg:
                    error = msg["error"]
                    raise CdpError(f"CDP {method} failed: {error.get('message', error) if isinstance(error, dict) else error}")
                result = msg.get("result")
                return result if isinstance(result, dict) else {}
    except asyncio.TimeoutError as exc:
        raise CdpTimeout(f"CDP {method} timed out after {timeout}s") from exc
    except _WsError as exc:
        raise CdpError(f"CDP {method} websocket error: {exc}") from exc
    except OSError as exc:
        raise CdpError(f"CDP {method} transport error: {exc}") from exc


async def evaluate(ws_url: str, expression: str, *, timeout: float = 10.0) -> Any:
    """Runtime.evaluate with returnByValue; returns the JSON value of the expression."""
    result = await cdp_call(
        ws_url,
        "Runtime.evaluate",
        {"expression": expression, "returnByValue": True, "awaitPromise": True},
        timeout=timeout,
    )
    details = result.get("exceptionDetails")
    if details:
        raise CdpError(f"Runtime.evaluate raised: {details.get('text', 'exception')}")
    return (result.get("result") or {}).get("value")


async def browser_close(ws_url: str, *, timeout: float = 5.0) -> None:
    """Ask the browser to exit gracefully; a dropped connection counts as success."""
    try:
        async with _ws_connect(ws_url, open_timeout=3.0, close_timeout=1.0, max_size=_MAX_WS_SIZE) as ws:
            await ws.send(json.dumps({"id": 1, "method": "Browser.close", "params": {}}))
            try:
                await asyncio.wait_for(ws.recv(), timeout)
            except (asyncio.TimeoutError, _WsError):
                pass
    except (_WsError, OSError):
        pass


async def create_tab(browser_ws_url: str, url: str, *, background: bool = True) -> str:
    """Target.createTarget on the browser endpoint; returns the new target id."""
    result = await cdp_call(browser_ws_url, "Target.createTarget", {"url": url, "background": background})
    target_id = result.get("targetId")
    if not target_id:
        raise CdpError("Target.createTarget returned no targetId")
    return str(target_id)


async def close_tab(browser_ws_url: str, target_id: str) -> bool:
    """Target.closeTarget on the browser endpoint; returns whether Chrome accepted it."""
    result = await cdp_call(browser_ws_url, "Target.closeTarget", {"targetId": target_id}, timeout=5.0)
    return bool(result.get("success", True))


def page_targets(targets: Sequence[dict[str, Any]]) -> list[dict[str, Any]]:
    """Only real pages (skip iframes, workers, service workers ...)."""
    return [t for t in targets if t.get("type") == "page"]


def pick_page_target(targets: Sequence[dict[str, Any]], url_prefixes: Sequence[str]) -> Optional[dict[str, Any]]:
    """First page whose URL starts with one of the prefixes."""
    for target in page_targets(targets):
        url = str(target.get("url") or "")
        if any(url.startswith(prefix) for prefix in url_prefixes):
            return target
    return None
