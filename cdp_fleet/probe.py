"""cdp_fleet.probe - login-state inspection of a running Chrome instance over CDP.

For one instance (identified by its DevTools ``port``) the prober finds a page of
the merchant site inside that browser (opens a background tab when none is open),
runs a small JavaScript probe inside the page and classifies the login state:

  * EXPIRED       - the login form is visible or the page lives on a login host
  * UNKNOWN       - page still loading, or no shop-name selector matched
  * WRONG_ACCOUNT - logged in, but as a different shop than expected
  * LOGGED_IN     - a configured shop-name selector yielded text

Pure helpers (``build_page_script``, ``classify``) never touch the network; all
real I/O lives in :class:`PageGateway` / :class:`LoginProber`, and
:meth:`LoginProber.probe` never raises - every failure becomes an UNKNOWN result.
"""
from __future__ import annotations

import asyncio
import re
import json
import time
from dataclasses import dataclass
from typing import Any, Optional

from .cdp import (
    CdpError,
    CdpHttpClient,
    close_tab as cdp_close_tab,
    create_tab as cdp_create_tab,
    evaluate as cdp_evaluate,
    page_targets as cdp_page_targets,
    pick_page_target,
)
from .config import AppConfig, LoginProbeConfig
from .models import InstanceSpec, LoginStatus, ProbeResult

__all__ = [
    "PageInfo",
    "PageGateway",
    "LoginProber",
    "build_page_script",
    "classify",
    "normalize_name",
]

_POLL_INTERVAL = 0.5  # seconds between page-load polls
_ACCOUNT_CHIP = re.compile(r"^kf\w+-q\w+$")  # pre-hydration chip: sub-account id, not a shop name
_TARGET_WS_RETRY = 5.0  # seconds to wait for a freshly created tab to show up in /json/list
_TARGET_WS_INTERVAL = 0.2  # seconds between target-websocket retries
_LOADED_STATES = ("interactive", "complete")

# In-page probe script. ``__CFG__`` is replaced (once) with a JSON payload holding
# the selector lists, so any quotes inside the selectors stay syntactically safe.
_PAGE_SCRIPT_TEMPLATE = """(function () {
  try {
    var cfg = __CFG__;
    var out = {
      href: String(location.href),
      title: document.title ? String(document.title) : "",
      readyState: String(document.readyState),
      shopName: null,
      selector: null,
      headerText: "",
      loginFormFound: false,
      error: null
    };
    var i, el, text;
    for (i = 0; i < cfg.headerSelectors.length; i++) {
      try {
        el = document.querySelector(cfg.headerSelectors[i]);
      } catch (e) { continue; }
      if (el && el.innerText && el.innerText.trim()) {
        text = el.innerText.trim();
        out.headerText = text.length > 600 ? text.slice(0, 600) : text;
        break;
      }
    }
    for (i = 0; i < cfg.shopSelectors.length; i++) {
      try {
        el = document.querySelector(cfg.shopSelectors[i]);
      } catch (e) { continue; }
      if (el && el.innerText && el.innerText.trim()) {
        text = el.innerText.trim();
        out.shopName = text.length > 100 ? text.slice(0, 100) : text;
        out.selector = cfg.shopSelectors[i];
        break;
      }
    }
    if (!out.shopName && cfg.shopRegex) {
      try {
        var match = new RegExp(cfg.shopRegex).exec(out.headerText);
        if (match) {
          text = String(match[1] !== undefined ? match[1] : match[0]).trim();
          if (text) {
            out.shopName = text.length > 100 ? text.slice(0, 100) : text;
            out.selector = "regex";
          }
        }
      } catch (e) { /* invalid regex: ignore */ }
    }
    for (i = 0; i < cfg.loginSelectors.length; i++) {
      try {
        if (document.querySelector(cfg.loginSelectors[i])) {
          out.loginFormFound = true;
          break;
        }
      } catch (e) { continue; }
    }
    return out;
  } catch (err) {
    return {
      href: null,
      title: null,
      readyState: null,
      shopName: null,
      selector: null,
      headerText: "",
      loginFormFound: false,
      error: String((err && err.message) || err)
    };
  }
})();"""

# Calibration script: dump candidate nodes that could carry the shop name so the
# operator can pick a selector for login_probe.shop_name_selectors.
_CALIBRATE_SCRIPT = """(function () {
  try {
    var limitY = (window.innerHeight || 800) * 0.4;
    var nodes = [];
    var all = document.querySelectorAll("body *");
    for (var i = 0; i < all.length; i++) {
      var el = all[i];
      var rect = el.getBoundingClientRect();
      if (!rect || rect.width <= 0 || rect.height <= 0) continue;
      if (rect.top < 0 || rect.top > limitY) continue;
      var text = (el.innerText || "").trim();
      if (text.length < 2 || text.length > 40) continue;
      var kids = el.children || [];
      var hasTextChild = false;
      for (var k = 0; k < kids.length; k++) {
        if ((kids[k].innerText || "").trim()) {
          hasTextChild = true;
          break;
        }
      }
      if (hasTextChild) continue;
      var style = window.getComputedStyle(el);
      if (style.visibility === "hidden" || style.display === "none") continue;
      nodes.push({
        tag: String(el.tagName || "").toLowerCase(),
        id: el.id || "",
        cls: String(el.getAttribute("class") || ""),
        text: text,
        x: Math.round(rect.left),
        y: Math.round(rect.top)
      });
    }
    nodes.sort(function (a, b) { return (a.y - b.y) || (a.x - b.x); });
    return { href: String(location.href), title: document.title || "", candidates: nodes.slice(0, 60) };
  } catch (err) {
    return { href: null, title: "", candidates: [], error: String((err && err.message) || err) };
  }
})();"""


@dataclass
class PageInfo:
    """What the in-page script reported; the raw material for :func:`classify`."""

    href: Optional[str]
    title: Optional[str]
    ready_state: Optional[str]
    shop_name: Optional[str]
    selector: Optional[str]  # first selector that yielded non-empty text
    header_text: Optional[str]  # innerText of the first header-ish container (trimmed, <= 600 chars)
    login_form_found: bool


def normalize_name(text: str) -> str:
    """Lower-case and collapse all whitespace runs, for tolerant shop-name comparisons."""
    return " ".join(str(text or "").split()).lower()


def build_page_script(settings: LoginProbeConfig) -> str:
    """Return the in-page probe script (a single IIFE expression) for ``settings``."""
    cfg = {
        "shopSelectors": list(settings.shop_name_selectors),
        "headerSelectors": list(settings.header_selectors),
        "loginSelectors": list(settings.login_page_selectors),
        "shopRegex": settings.shop_name_regex or "",
    }
    return _PAGE_SCRIPT_TEMPLATE.replace("__CFG__", json.dumps(cfg), 1)


def classify(page: PageInfo, *, expected_shop_name: Optional[str], settings: LoginProbeConfig) -> ProbeResult:
    """Pure classification of one probe reading; order of checks matters.

    1. login form visible or a login URL pattern in the href -> EXPIRED
    2. document not usable yet -> UNKNOWN ("page still loading")
    3. shop name found -> LOGGED_IN, or WRONG_ACCOUNT when it does not contain
       the expected shop name (compared via :func:`normalize_name`)
    4. otherwise UNKNOWN (no shop-name selector matched)
    """
    url = page.href or None
    shop = page.shop_name or None
    selector = page.selector or None
    if page.login_form_found:
        return ProbeResult(LoginStatus.EXPIRED, shop_name=shop, url=url, selector=selector)
    if url and any(pattern and pattern in url for pattern in settings.login_url_patterns):
        return ProbeResult(LoginStatus.EXPIRED, shop_name=shop, url=url, selector=selector)
    if page.ready_state not in _LOADED_STATES:
        return ProbeResult(LoginStatus.UNKNOWN, shop_name=shop, url=url, selector=selector, error="page still loading")
    if shop:
        expected = normalize_name(expected_shop_name) if expected_shop_name else ""
        if expected and expected not in normalize_name(shop):
            return ProbeResult(LoginStatus.WRONG_ACCOUNT, shop_name=shop, url=url, selector=selector)
        return ProbeResult(LoginStatus.LOGGED_IN, shop_name=shop, url=url, selector=selector)
    return ProbeResult(
        LoginStatus.UNKNOWN,
        shop_name=shop,
        url=url,
        selector=selector,
        error="no shop-name selector matched (tune login_probe.shop_name_selectors, see calibrate)",
    )


def _opt_str(value: Any) -> Optional[str]:
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def _script_error(raw: Any) -> Optional[str]:
    """The ``error`` field the in-page script sets when it could not run at all."""
    if isinstance(raw, dict):
        error = raw.get("error")
        if error:
            return str(error)
    return None


def _page_info_from(raw: Any) -> PageInfo:
    """Convert the JSON value returned by the in-page script into :class:`PageInfo`."""
    data = raw if isinstance(raw, dict) else {}
    return PageInfo(
        href=_opt_str(data.get("href")),
        title=_opt_str(data.get("title")),
        ready_state=_opt_str(data.get("readyState")),
        shop_name=_opt_str(data.get("shopName")),
        selector=_opt_str(data.get("selector")),
        header_text=_opt_str(data.get("headerText")),
        login_form_found=bool(data.get("loginFormFound")),
    )


class PageGateway:
    """Thin async wrapper over :mod:`cdp_fleet.cdp`; all real probe I/O lives here."""

    def __init__(self, http: Optional[CdpHttpClient] = None) -> None:
        self._http = http or CdpHttpClient()

    async def page_targets(self, port: int) -> list[dict]:
        """Only real pages (no iframes / workers) from /json/list."""
        return cdp_page_targets(await self._http.targets(port))

    async def browser_ws_url(self, port: int) -> str:
        return await self._http.browser_ws_url(port)

    async def create_tab(self, port: int, url: str) -> str:
        """Open a background tab; returns its target id."""
        ws_url = await self._http.browser_ws_url(port)
        return await cdp_create_tab(ws_url, url)

    async def close_tab(self, port: int, target_id: str) -> None:
        ws_url = await self._http.browser_ws_url(port)
        await cdp_close_tab(ws_url, target_id)

    async def target_ws_url(self, port: int, target_id: str) -> Optional[str]:
        """DevTools websocket URL of one target, or None when it is not listed (yet)."""
        for target in await self._http.targets(port):
            if target.get("id") == target_id and target.get("webSocketDebuggerUrl"):
                return str(target["webSocketDebuggerUrl"])
        return None

    async def evaluate(self, ws_url: str, expression: str, timeout: float) -> Any:
        return await cdp_evaluate(ws_url, expression, timeout=timeout)

    async def aclose(self) -> None:
        await self._http.aclose()


class LoginProber:
    """Finds the merchant page inside one Chrome instance and classifies the login.

    ``probe`` never raises: CDP/transport problems become UNKNOWN results. The
    page script is built once from ``config.login_probe``.
    """

    def __init__(self, config: AppConfig, gateway: Optional[PageGateway] = None) -> None:
        self._config = config
        self._settings: LoginProbeConfig = config.login_probe
        self._gateway = gateway or PageGateway()
        self._page_script = build_page_script(self._settings)

    async def probe(self, port: int, spec: Optional[InstanceSpec] = None) -> ProbeResult:
        """Classify the login state of the instance listening on ``port``. Never raises."""
        settings = self._settings
        created_tab_id: Optional[str] = None
        try:
            targets = await self._gateway.page_targets(port)
            picked = pick_page_target(targets, settings.url_prefixes)
            if picked is not None:
                target_id = str(picked.get("id") or "")
            elif settings.open_tab_if_missing:
                created_tab_id = await self._gateway.create_tab(port, settings.url)
                target_id = created_tab_id
            else:
                return ProbeResult(LoginStatus.UNKNOWN, error="no jdsz page open")
            ws_url = await self._wait_target_ws(port, target_id)
            if not ws_url:
                return ProbeResult(
                    LoginStatus.UNKNOWN, error=f"no DevTools websocket for the probe tab on port {port}"
                )
            page = await self._wait_for_page(ws_url)
            if page is None:
                # No usable reading during the wait window (or no wait at all): one last evaluate.
                raw = await self._evaluate_raw(ws_url)
                script_error = _script_error(raw)
                if script_error:
                    return ProbeResult(LoginStatus.UNKNOWN, error=f"page script failed: {script_error}")
                page = _page_info_from(raw)
            expected = spec.expected_shop_name if spec is not None else None
            return classify(page, expected_shop_name=expected, settings=settings)
        except (CdpError, OSError, asyncio.TimeoutError) as exc:
            return ProbeResult(LoginStatus.UNKNOWN, error=f"probe failed for port {port}: {exc}")
        finally:
            if created_tab_id and settings.close_probe_tab:
                try:
                    await self._gateway.close_tab(port, created_tab_id)
                except Exception:
                    pass  # cleanup must never mask the probe result

    async def calibrate(self, port: int) -> dict:
        """Open ``settings.url`` in a background tab and dump shop-name candidates.

        Returns ``{"href": ..., "title": ..., "candidates": [{tag, id, cls, text, x, y}, ...]}``.
        Unlike :meth:`probe` this is an interactive tuning helper and may raise
        :class:`CdpError` when the instance is unreachable; the tab is always closed.
        """
        target_id: Optional[str] = None
        try:
            target_id = await self._gateway.create_tab(port, self._settings.url)
            ws_url = await self._wait_target_ws(port, target_id)
            if not ws_url:
                raise CdpError(f"no DevTools websocket for the calibration tab on port {port}")
            await self._wait_for_page(ws_url)  # best effort; partial results are still useful
            timeout = max(10.0, float(self._settings.page_load_timeout))
            raw = await self._gateway.evaluate(ws_url, _CALIBRATE_SCRIPT, timeout)
            data = raw if isinstance(raw, dict) else {}
            candidates = data.get("candidates")
            return {
                "href": data.get("href"),
                "title": data.get("title"),
                "candidates": candidates if isinstance(candidates, list) else [],
            }
        finally:
            if target_id:
                try:
                    await self._gateway.close_tab(port, target_id)
                except Exception:
                    pass

    async def aclose(self) -> None:
        await self._gateway.aclose()

    # -- internals -----------------------------------------------------------

    async def _evaluate_raw(self, ws_url: str) -> Any:
        timeout = max(10.0, float(self._settings.page_load_timeout))
        return await self._gateway.evaluate(ws_url, self._page_script, timeout)

    async def _evaluate_page(self, ws_url: str) -> PageInfo:
        return _page_info_from(await self._evaluate_raw(ws_url))

    async def _wait_target_ws(self, port: int, target_id: str) -> Optional[str]:
        """DevTools websocket URL of one target; retries while a fresh tab registers."""
        deadline = time.monotonic() + _TARGET_WS_RETRY
        while True:
            try:
                ws_url = await self._gateway.target_ws_url(port, target_id)
            except (CdpError, OSError):
                ws_url = None
            if ws_url:
                return ws_url
            if time.monotonic() >= deadline:
                return None
            await asyncio.sleep(_TARGET_WS_INTERVAL)

    async def _wait_for_page(self, ws_url: str) -> Optional[PageInfo]:
        """Poll the page script until the document is usable; None when it never answered."""
        deadline = time.monotonic() + max(0.0, float(self._settings.page_load_timeout))
        page: Optional[PageInfo] = None
        while time.monotonic() < deadline:
            try:
                candidate = await self._evaluate_page(ws_url)
            except (CdpError, OSError, asyncio.TimeoutError):
                candidate = None  # transient: the target may be mid-navigation
            if candidate is not None:
                page = candidate
                # 2026-12-10 fix #1: about:blank (readyState=complete) used to pass as
                # loaded, so the probe read a blank document ("no shop-name selector
                # matched"). Treat it as "navigation not finished".
                # 2026-12-10 fix #2: a logged-in jdsz.jd.com/ root page is only a
                # redirect hop: readyState hits complete mid-redirect and the shop
                # header is not rendered yet (cold profile after instance restart is
                # slow), which produced false unknown / wrong_account(account chip).
                # So keep polling until the page actually settles -- a shop name or a
                # login form is present -- then return; deadline returns the last read.
                href = (page.href or "").strip()
                ready = (page.ready_state or "") in _LOADED_STATES and href and not href.startswith("about:")
                shop = (page.shop_name or "").strip()
                # 2026-12-10 fix #3: the szweb SPA renders a pre-hydration layer whose
                # shop-name-classed chip shows the sub-account id (kfNN-q06); only the
                # hydrated header carries the real shop name. Keep polling past the chip.
                settled = (bool(shop) and not _ACCOUNT_CHIP.match(shop)) or bool(page.login_form_found)
                if ready and settled:
                    return page
            await asyncio.sleep(_POLL_INTERVAL)
        return page
