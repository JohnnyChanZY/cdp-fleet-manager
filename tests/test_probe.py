"""Tests for cdp_fleet.probe: classify rules, page script generation and LoginProber flows."""
from __future__ import annotations

import unittest

from cdp_fleet.cdp import CdpError
from cdp_fleet.config import AppConfig, LoginProbeConfig
from cdp_fleet.models import InstanceSpec, LoginStatus
from cdp_fleet.probe import (
    LoginProber,
    PageGateway,
    PageInfo,
    build_page_script,
    classify,
    normalize_name,
)


def make_config(**probe_overrides) -> AppConfig:
    """AppConfig whose probe waits (almost) not at all, so tests stay quick."""
    overrides: dict = {"page_load_timeout": 0}
    overrides.update(probe_overrides)
    return AppConfig(login_probe=LoginProbeConfig(**overrides))


def make_page(**overrides) -> PageInfo:
    data = {
        "href": "https://jdsz.jd.com/main",
        "title": "商家后台",
        "ready_state": "complete",
        "shop_name": None,
        "selector": None,
        "header_text": "欢迎来到商家后台",
        "login_form_found": False,
    }
    data.update(overrides)
    return PageInfo(**data)


def full_page_result(**overrides) -> dict:
    """Canned evaluate() result shaped like the in-page script output."""
    data = {
        "href": "https://jdsz.jd.com/main",
        "title": "商家后台",
        "readyState": "complete",
        "shopName": "05旗舰店",
        "selector": ".shop-name",
        "headerText": "欢迎, 05旗舰店",
        "loginFormFound": False,
    }
    data.update(overrides)
    return data


CALIBRATE_RESULT = {
    "href": "https://jdsz.jd.com/",
    "title": "商家后台",
    "candidates": [{"tag": "span", "id": "", "cls": "shopName", "text": "05旗舰店", "x": 12, "y": 8}],
}


class FakeGateway(PageGateway):
    """In-memory PageGateway double: records calls and serves canned evaluate results.

    evaluate() routes on the expression: the calibration script contains the
    literal "candidates", the page script does not.
    """

    def __init__(self, targets=None, results=None, evaluate_error=None, close_error=None, calibrate_result=None):
        self.targets = list(targets or [])
        self.results = list(results or [])  # consumed per call; the last entry repeats
        self.evaluate_error = evaluate_error
        self.close_error = close_error
        self.calibrate_result = calibrate_result or CALIBRATE_RESULT
        self.created = []  # (port, url)
        self.closed = []  # (port, target_id)
        self.evaluations = 0
        self.aclosed = False

    async def page_targets(self, port):
        return list(self.targets)

    async def browser_ws_url(self, port):
        return f"ws://127.0.0.1:{port}/devtools/browser"

    async def create_tab(self, port, url):
        target_id = f"tab-{len(self.created) + 1}"
        self.created.append((port, url))
        return target_id

    async def close_tab(self, port, target_id):
        if self.close_error is not None:
            raise self.close_error
        self.closed.append((port, target_id))

    async def target_ws_url(self, port, target_id):
        return f"ws://127.0.0.1:{port}/devtools/page/{target_id}"

    async def evaluate(self, ws_url, expression, timeout):
        self.evaluations += 1
        if self.evaluate_error is not None:
            raise self.evaluate_error
        if "candidates" in expression:
            return dict(self.calibrate_result)
        if not self.results:
            return full_page_result(shopName=None, selector=None)
        item = self.results.pop(0)
        if isinstance(item, Exception):
            raise item
        if not self.results:  # last entry repeats forever
            self.results.append(item)
        return item

    async def aclose(self):
        self.aclosed = True


class ClassifyTests(unittest.TestCase):
    """Pure classification rules (settings only from defaults)."""

    def setUp(self):
        self.settings = make_config().login_probe

    def test_expired_when_login_form_found(self):
        result = classify(make_page(login_form_found=True), expected_shop_name=None, settings=self.settings)
        self.assertEqual(result.status, LoginStatus.EXPIRED)
        self.assertEqual(result.url, "https://jdsz.jd.com/main")

    def test_expired_when_url_is_login_page(self):
        page = make_page(href="https://passport.jd.com/new/login.aspx?ReturnUrl=%2Fjdsz")
        result = classify(page, expected_shop_name=None, settings=self.settings)
        self.assertEqual(result.status, LoginStatus.EXPIRED)

    def test_expired_checked_before_loading(self):
        page = make_page(href="https://passport.jd.com/login", ready_state="loading")
        result = classify(page, expected_shop_name=None, settings=self.settings)
        self.assertEqual(result.status, LoginStatus.EXPIRED)

    def test_loading_is_unknown(self):
        result = classify(make_page(ready_state="loading"), expected_shop_name=None, settings=self.settings)
        self.assertEqual(result.status, LoginStatus.UNKNOWN)
        self.assertEqual(result.error, "page still loading")

    def test_logged_in(self):
        page = make_page(shop_name="05旗舰店", selector=".shop-name")
        result = classify(page, expected_shop_name=None, settings=self.settings)
        self.assertEqual(result.status, LoginStatus.LOGGED_IN)
        self.assertEqual(result.shop_name, "05旗舰店")
        self.assertEqual(result.selector, ".shop-name")
        self.assertIsNone(result.error)

    def test_wrong_account_reports_shop_name(self):
        page = make_page(shop_name="01旗舰店")
        result = classify(page, expected_shop_name="05旗舰店", settings=self.settings)
        self.assertEqual(result.status, LoginStatus.WRONG_ACCOUNT)
        self.assertEqual(result.shop_name, "01旗舰店")

    def test_matching_name_with_normalization(self):
        page = make_page(shop_name="  Flagship  STORE 05 ")
        result = classify(page, expected_shop_name="flagship store 05", settings=self.settings)
        self.assertEqual(result.status, LoginStatus.LOGGED_IN)

    def test_unknown_when_no_selector_matched(self):
        page = make_page(shop_name=None, selector=None)
        result = classify(page, expected_shop_name=None, settings=self.settings)
        self.assertEqual(result.status, LoginStatus.UNKNOWN)
        self.assertIn("no shop-name selector matched", result.error)


class NormalizeNameTests(unittest.TestCase):
    def test_strips_case_and_whitespace(self):
        self.assertEqual(normalize_name("  Flagship   STORE 05 "), "flagship store 05")
        self.assertEqual(normalize_name("店铺"), "店铺")
        self.assertEqual(normalize_name(None), "")


class BuildPageScriptTests(unittest.TestCase):
    def setUp(self):
        self.settings = LoginProbeConfig(
            shop_name_selectors=["[class*='shopName']", ".shop-name"],
            header_selectors=["header", "[class*='Header']"],
            login_page_selectors=["#loginname"],
            shop_name_regex=r"店铺[:：]\s*(.+)",
        )
        self.script = build_page_script(self.settings)

    def test_is_single_expression(self):
        self.assertTrue(self.script.startswith("("))
        self.assertTrue(self.script.rstrip().endswith((")", ";")))

    def test_selectors_embedded_as_json(self):
        self.assertIn("[class*='shopName']", self.script)
        self.assertIn('"header"', self.script)  # JSON double-quoted string
        self.assertIn('"#loginname"', self.script)
        self.assertIn('"shopRegex"', self.script)

    def test_quotes_are_json_escaped(self):
        settings = LoginProbeConfig(shop_name_selectors=['div[data-x="a b"]'])
        script = build_page_script(settings)
        self.assertIn('div[data-x=\\"a b\\"]', script)

    def test_non_ascii_regex_is_ascii_escaped(self):
        self.assertNotIn("店铺", self.script)  # json.dumps escapes it, keeping the JS source safe
        self.assertIn("\\u5e97\\u94fa", self.script)


class LoginProberTests(unittest.IsolatedAsyncioTestCase):
    """probe() flows against a FakeGateway (no real Chrome involved)."""

    async def test_existing_page_is_used_without_opening_a_tab(self):
        targets = [{"id": "t1", "type": "page", "url": "https://jdsz.jd.com/order/list"}]
        gateway = FakeGateway(targets=targets, results=[full_page_result()])
        prober = LoginProber(make_config(), gateway=gateway)
        result = await prober.probe(9223)
        self.assertEqual(result.status, LoginStatus.LOGGED_IN)
        self.assertEqual(result.shop_name, "05旗舰店")
        self.assertEqual(result.url, "https://jdsz.jd.com/main")
        self.assertEqual(gateway.created, [])
        self.assertEqual(gateway.closed, [])

    async def test_missing_page_opens_and_closes_background_tab(self):
        config = make_config()
        gateway = FakeGateway(results=[full_page_result()])
        prober = LoginProber(config, gateway=gateway)
        result = await prober.probe(9223)
        self.assertEqual(result.status, LoginStatus.LOGGED_IN)
        self.assertEqual(gateway.created, [(9223, config.login_probe.url)])
        self.assertEqual(gateway.closed, [(9223, "tab-1")])

    async def test_login_redirect_is_expired(self):
        # The tab is listed under a jdsz URL but the page itself was bounced to passport.
        targets = [{"id": "t1", "type": "page", "url": "https://jdsz.jd.com/"}]
        gateway = FakeGateway(targets=targets, results=[full_page_result(href="https://passport.jd.com/new/login.aspx")])
        prober = LoginProber(make_config(), gateway=gateway)
        result = await prober.probe(9223)
        self.assertEqual(result.status, LoginStatus.EXPIRED)

    async def test_cdp_error_becomes_unknown(self):
        gateway = FakeGateway(evaluate_error=CdpError("boom"))
        prober = LoginProber(make_config(), gateway=gateway)
        result = await prober.probe(9223)
        self.assertEqual(result.status, LoginStatus.UNKNOWN)
        self.assertIn("boom", result.error)

    async def test_close_tab_failure_does_not_break_result(self):
        gateway = FakeGateway(results=[full_page_result()], close_error=RuntimeError("close failed"))
        prober = LoginProber(make_config(), gateway=gateway)
        result = await prober.probe(9223)
        self.assertEqual(result.status, LoginStatus.LOGGED_IN)

    async def test_still_loading_for_whole_timeout_is_unknown(self):
        gateway = FakeGateway(results=[full_page_result(readyState="loading")])
        prober = LoginProber(make_config(page_load_timeout=1), gateway=gateway)
        result = await prober.probe(9223)
        self.assertEqual(result.status, LoginStatus.UNKNOWN)
        self.assertEqual(result.error, "page still loading")

    async def test_missing_page_without_open_tab_permission(self):
        gateway = FakeGateway()
        prober = LoginProber(make_config(open_tab_if_missing=False), gateway=gateway)
        result = await prober.probe(9223)
        self.assertEqual(result.status, LoginStatus.UNKNOWN)
        self.assertEqual(result.error, "no jdsz page open")
        self.assertEqual(gateway.created, [])

    async def test_expected_shop_name_from_spec(self):
        targets = [{"id": "t1", "type": "page", "url": "https://jdsz.jd.com/"}]
        gateway = FakeGateway(targets=targets, results=[full_page_result(shopName="05旗舰店")])
        prober = LoginProber(make_config(), gateway=gateway)
        spec = InstanceSpec(store="05", port=9223, expected_shop_name="01旗舰店")
        result = await prober.probe(9223, spec)
        self.assertEqual(result.status, LoginStatus.WRONG_ACCOUNT)
        self.assertEqual(result.shop_name, "05旗舰店")

    async def test_aclose_closes_gateway(self):
        gateway = FakeGateway()
        prober = LoginProber(make_config(), gateway=gateway)
        await prober.aclose()
        self.assertTrue(gateway.aclosed)

    async def test_calibrate_returns_candidates_and_closes_tab(self):
        config = make_config()
        gateway = FakeGateway()
        prober = LoginProber(config, gateway=gateway)
        report = await prober.calibrate(9223)
        self.assertEqual(report["href"], "https://jdsz.jd.com/")
        self.assertEqual(report["title"], "商家后台")
        self.assertEqual(report["candidates"][0]["text"], "05旗舰店")
        self.assertEqual(gateway.created, [(9223, config.login_probe.url)])
        self.assertEqual(gateway.closed, [(9223, "tab-1")])


if __name__ == "__main__":
    unittest.main()
