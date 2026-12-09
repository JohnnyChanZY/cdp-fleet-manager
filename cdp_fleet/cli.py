"""cdp_fleet.cli - command line interface: a thin client over the daemon's REST API,
plus a few standalone commands (serve, check, calibrate) that work without it.

Collection scripts should get their DevTools port from here instead of hard-coding it:

    PORT=$(cdp-fleet port 41)          # prints e.g. 9241
    BASE=$(cdp-fleet url 41)           # prints http://127.0.0.1:9241
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import socket
import sys
import time
import urllib.error
import urllib.request
from typing import Any, Callable, Optional

from . import __version__

USER_AGENT = f"cdp-fleet/{__version__}"
# The daemon lives on 127.0.0.1: never route these requests through a proxy.
OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))

STATE_ZH = {"stopped": "已停止", "starting": "启动中", "running": "运行中", "stopping": "停止中", "error": "异常"}
LOGIN_ZH = {"logged_in": "已登录", "expired": "已过期", "wrong_account": "账号不符", "unknown": "未知", "offline": "离线"}
MODE_ZH = {"persistent": "常驻", "ondemand": "按需"}
STOPPED_BY_ZH = {"user": "手动", "idle": "空闲", "guard": "内存守护", "system": "服务停止", "crash": "崩溃"}


class ApiError(Exception):
    def __init__(self, status: int, detail: str) -> None:
        super().__init__(detail if status == 0 else f"HTTP {status}: {detail}")
        self.status = status
        self.detail = detail


def request(method: str, url: str, *, token: str = "", body: Any = None, timeout: float = 90.0) -> Any:
    """JSON request to the daemon. Raises ApiError on transport/HTTP problems."""
    data = None
    headers = {"Accept": "application/json", "User-Agent": USER_AGENT}
    if body is not None:
        data = json.dumps(body).encode("utf-8")
        headers["Content-Type"] = "application/json"
    if token:
        headers["X-Api-Token"] = token
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with OPENER.open(req, timeout=timeout) as response:
            raw = response.read()
    except urllib.error.HTTPError as exc:
        text = exc.read().decode("utf-8", "replace")
        try:
            detail = json.loads(text).get("detail", text)
        except ValueError:
            detail = text
        raise ApiError(exc.code, str(detail)) from None
    except urllib.error.URLError as exc:
        raise ApiError(0, f"无法连接管理服务 {url}（{exc.reason}）；服务是否已启动？") from None
    except socket.timeout:
        raise ApiError(0, f"管理服务 {url} 响应超时") from None
    return json.loads(raw) if raw else {}


def _load_config(args: argparse.Namespace):
    from .config import load_config  # local import keeps --help instant

    return load_config(args.config)


def _client(args: argparse.Namespace) -> tuple[str, str]:
    """Return (base_url, token) for talking to the daemon."""
    config = _load_config(args)
    base = (getattr(args, "server", None) or os.environ.get("CDP_FLEET_URL") or config.daemon_base_url()).rstrip("/")
    token = getattr(args, "token", None) or os.environ.get("CDP_FLEET_TOKEN") or config.server.auth_token
    return base, token


def _call(args: argparse.Namespace, method: str, path: str, body: Any = None, timeout: float = 90.0) -> Any:
    base, token = _client(args)
    return request(method, base + path, token=token, body=body, timeout=timeout)


# ---------------------------------------------------------------- formatting helpers


def fmt_age(ts: Optional[float], now: float) -> str:
    return "–" if ts is None else f"{max(0, int(now - ts))}s前"


def fmt_clock(ts: Optional[float]) -> str:
    return "–" if ts is None else time.strftime("%H:%M:%S", time.localtime(ts))


def fmt_uptime(seconds: Optional[int]) -> str:
    if seconds is None:
        return "–"
    days, rest = divmod(int(seconds), 86400)
    hours, leftover = divmod(rest, 3600)
    return f"{days}d{hours}h" if days else f"{hours}h{leftover // 60}m"


def _pad(text: str, width: int) -> str:
    # Display width: CJK characters count as two columns.
    shown = sum(2 if ord(ch) > 0x2E7F else 1 for ch in text)
    return text + " " * max(0, width - shown)


def render_table(data: dict[str, Any]) -> str:
    now = data.get("server_time") or time.time()
    system = data.get("system") or {}
    header = (
        f"内存 {system.get('mem_used_mb', 0)} / {system.get('mem_total_mb', 0)} MB"
        f"（{system.get('mem_usage_pct', 0)}%，守护阈值 {system.get('threshold_pct', 80)}%）"
        + ("  [内存守护已介入]" if system.get("guard_active") else "")
        + ("  [模拟值]" if system.get("simulated") else "")
    )
    columns = ("店号", "模式", "状态", "端口", "PID", "登录态", "登录店铺", "页签", "内存MB", "运行时长", "最后探活", "备注")
    widths = (6, 6, 8, 6, 7, 9, 18, 5, 8, 9, 10, 0)
    lines = [header, "  ".join(_pad(name, width) for name, width in zip(columns, widths) if width)]
    for inst in data.get("instances", []):
        login = inst.get("login_state") or {}
        state = inst.get("state", "?")
        notes = []
        if state == "error" and inst.get("last_error"):
            notes.append(str(inst["last_error"])[:80])
        if inst.get("stopped_by"):
            notes.append("停止原因:" + STOPPED_BY_ZH.get(inst["stopped_by"], inst["stopped_by"]))
        if inst.get("guard_hold"):
            notes.append("内存守护暂停")
        if inst.get("adopted"):
            notes.append("接管已有进程")
        if login.get("simulated"):
            notes.append("登录态模拟中")
        row = (
            str(inst.get("store", "")),
            MODE_ZH.get(inst.get("mode", ""), inst.get("mode", "")),
            STATE_ZH.get(state, state),
            str(inst.get("port", "")),
            str(inst.get("pid") or "–"),
            LOGIN_ZH.get(login.get("status", ""), login.get("status", "")),
            str(login.get("shop_name") or "–")[:16],
            str(inst.get("tabs") if inst.get("tabs") is not None else "–"),
            f"{inst['memory_mb']:.0f}" if inst.get("memory_mb") is not None else "–",
            fmt_uptime(inst.get("uptime_s")),
            fmt_age(inst.get("last_seen_at"), now),
        )
        lines.append("  ".join(_pad(cell, width) for cell, width in zip(row, widths)).rstrip() + ("  " + "；".join(notes) if notes else ""))
    return "\n".join(lines)


# ---------------------------------------------------------------- remote commands


def cmd_list(args: argparse.Namespace) -> int:
    data = _call(args, "GET", "/api/instances")
    if args.json:
        print(json.dumps(data, ensure_ascii=False, indent=2))
        return 0
    if args.watch:
        sys.stdout.write("\x1b[2J\x1b[H" + render_table(data) + "\n")
        sys.stdout.flush()
        return 0
    print(render_table(data))
    return 0


def cmd_instance_action(args: argparse.Namespace) -> int:
    store = str(args.store)
    if args.action in ("start", "stop", "restart") and store == "all":
        if args.action == "restart":
            raise ValueError("restart all 不支持，请逐店操作")
        scope = "all" if getattr(args, "all", False) else "persistent"
        path = "/api/instances/start-all?scope=" + scope if args.action == "start" else "/api/instances/stop-all"
        data = _call(args, "POST", path, body={}, timeout=240.0)
        for inst in data["instances"]:
            print(f"店铺 {inst['store']}: {STATE_ZH.get(inst['state'], inst['state'])}" + (f"  {inst['last_error']}" if inst.get("last_error") else ""))
        return 0 if data["ok"] else 1
    query = ""
    if args.action in ("start", "stop", "restart"):
        query = f"?wait={'false' if args.no_wait else 'true'}"
    data = _call(args, "POST", f"/api/instances/{store}/{args.action}{query}", body={}, timeout=240.0)
    inst = data["instance"]
    print(f"店铺 {inst['store']}: {STATE_ZH.get(inst['state'], inst['state'])}  端口 {inst['port']}" + (f"  {inst['last_error']}" if inst.get("last_error") else ""))
    return 0 if data["ok"] else 1


def cmd_login(args: argparse.Namespace) -> int:
    data = _call(args, "GET", f"/api/instances/{args.store}/login_state")
    checked = fmt_clock(data.get("checked_at"))
    print(
        f"店铺 {args.store}: {LOGIN_ZH.get(data.get('status', ''), data.get('status'))}"
        f"  店铺名={data.get('shop_name') or '–'}  巡检时间={checked}"
        + (f"  错误={data.get('error')}" if data.get("error") else "")
    )
    return 0 if data.get("status") == "logged_in" else 1


def cmd_probe(args: argparse.Namespace) -> int:
    data = _call(args, "POST", f"/api/instances/{args.store}/probe", body={}, timeout=120.0)
    login = data["instance"]["login_state"]
    print(f"店铺 {args.store}: {LOGIN_ZH.get(login['status'], login['status'])}  店铺名={login.get('shop_name') or '–'}" + (f"  错误={login.get('error')}" if login.get("error") else ""))
    return 0 if login["status"] == "logged_in" else 1


def cmd_simulate(args: argparse.Namespace) -> int:
    if args.status in ("clear", "--clear", "none"):
        data = _call(args, "DELETE", f"/api/instances/{args.store}/login_state/simulate", timeout=120.0)
        print(f"店铺 {args.store}: 已清除模拟，当前登录态 {LOGIN_ZH.get(data.get('status', ''), data.get('status'))}")
        return 0
    data = _call(args, "POST", f"/api/instances/{args.store}/login_state/simulate", body={"status": args.status}, timeout=120.0)
    print(f"店铺 {args.store}: 已模拟登录态 {data.get('status')}（告警已走正常通道）")
    return 0


def cmd_alerts(args: argparse.Namespace) -> int:
    data = _call(args, "GET", f"/api/alerts?limit={args.limit}")
    alerts = data.get("alerts", [])
    if not alerts:
        print("暂无告警记录")
        return 0
    for alert in alerts:
        mark = "" if alert.get("delivered") else "  [未送达外部通道]"
        sim = "  [模拟]" if alert.get("simulated") else ""
        print(f"{time.strftime('%m-%d %H:%M:%S', time.localtime(alert['created_at']))}  {alert['level']:<8}  店铺 {alert.get('store') or '-':<5}  {alert['kind']:<20}  {alert['text']}{sim}{mark}")
    return 0


def cmd_endpoint(args: argparse.Namespace) -> int:
    data = _call(args, "GET", f"/api/instances/{args.store}")
    inst = data["instance"]
    if inst.get("state") != "running":
        print(f"店铺 {args.store} 当前未运行（{STATE_ZH.get(inst.get('state'), inst.get('state'))}）", file=sys.stderr)
        return 3
    print(inst["cdp_url"] if args.action == "url" else inst["port"])
    return 0


def cmd_config(args: argparse.Namespace) -> int:
    from .config import resolve_config_path

    try:
        path = resolve_config_path(args.config)
    except FileNotFoundError:
        if args.action != "path":
            raise
        path = None  # `config path` only reports; it must not fail on a missing file
    if args.action == "path":
        print(path or "(未找到配置文件，使用内置默认值)")
        return 0
    if path is None:
        print("# 来源: 内置默认值（未找到配置文件）")
        config = _load_config(args).sanitized()
    else:
        data = _call(args, "GET", "/api/config")
        print(f"# 来源: {data.get('config_path')}")
        config = data["config"]
    print(json.dumps(config, ensure_ascii=False, indent=2))
    return 0


def cmd_base_url(args: argparse.Namespace) -> int:
    base, _ = _client(args)
    print(base)
    return 0


# ---------------------------------------------------------------- standalone commands


def cmd_serve(args: argparse.Namespace) -> int:
    import uvicorn

    from .api import create_app
    from .config import load_config

    config = load_config(args.config)
    host = args.host or config.server.host
    port = args.port or config.server.port
    app = create_app(config, autostart=not args.no_autostart)
    uvicorn.run(app, host=host, port=port, log_level=args.log_level, access_log=False)
    return 0


def cmd_check(args: argparse.Namespace) -> int:
    """Preflight that does not need the daemon: binary, ports, paths, systemd, display."""
    from .config import load_config

    config = load_config(args.config)
    rows: list[tuple[str, bool, str]] = []

    def add(name: str, ok: bool, detail: str) -> None:
        rows.append((name, ok, detail))

    major, minor = sys.version_info[:2]
    add("Python", (major, minor) >= (3, 10), f"{major}.{minor}")
    on_linux = sys.platform.startswith("linux")
    add("操作系统", on_linux, sys.platform)
    pid1 = ""
    if on_linux:
        try:
            with open("/proc/1/comm", encoding="utf-8") as fh:
                pid1 = fh.read().strip()
        except OSError:
            pass
    add("systemd", pid1 == "systemd", f"PID 1 = {pid1 or '?'}")
    add("Chrome", os.access(config.chrome.path, os.X_OK), config.chrome.path)
    specs = config.instance_specs()
    ports = {spec.port for spec in specs}
    add("管理端口不冲突", config.server.port not in ports, f"server.port={config.server.port}")
    for spec in specs:
        try:
            spec.profile_dir.mkdir(parents=True, exist_ok=True)
            writable = os.access(spec.profile_dir, os.W_OK)
            add(f"店铺 {spec.store} profile", writable, str(spec.profile_dir))
            spec.lock_file.parent.mkdir(parents=True, exist_ok=True)
            add(f"店铺 {spec.store} 锁目录", os.access(spec.lock_file.parent, os.W_OK), str(spec.lock_file.parent))
        except OSError as exc:
            add(f"店铺 {spec.store} 目录", False, str(exc))
        try:
            with socket.create_connection(("127.0.0.1", spec.port), timeout=0.5):
                listening = True
        except OSError:
            listening = False
        add(f"店铺 {spec.store} 端口", not listening, f"{spec.port}" + ("（已有进程在监听，未运行时为异常）" if listening else " 空闲"))
    for label, path in (("日志目录", config.paths.log_dir), ("状态目录", config.paths.state_dir)):
        try:
            os.makedirs(path, exist_ok=True)
            add(label, os.access(path, os.W_OK), path)
        except OSError as exc:
            add(label, False, f"{path}（{exc}）")
    add("飞书 webhook", bool(config.alerts.feishu.webhook_url), "已配置" if config.alerts.feishu.webhook_url else "未配置（登录过期不会推送到飞书）")
    display = config.chrome.env.get("DISPLAY") or os.environ.get("DISPLAY")
    headful = [spec.store for spec in specs if not spec.headless]
    add("图形显示", bool(display) or not headful, f"DISPLAY={display or '?'}" + ("" if display else "（有界面实例需要 WSLg；或把实例设为 headless）"))
    for name, ok, detail in rows:
        print(f"[{'OK' if ok else '!!'}] {_pad(name, 22)} {detail}")
    failed = [name for name, ok, _ in rows if not ok]
    print(f"\n{len(rows) - len(failed)}/{len(rows)} 项通过" + (f"，未通过：{'、'.join(failed)}" if failed else ""))
    return 1 if failed else 0


def cmd_calibrate(args: argparse.Namespace) -> int:
    """Dump candidate header nodes of the merchant page so a shop-name selector can be picked."""
    from .probe import LoginProber
    from .config import load_config

    config = load_config(args.config)
    spec = next((s for s in config.instance_specs() if s.store == str(args.store)), None)
    if spec is None:
        raise ValueError(f"未知店号 {args.store}")
    port = args.port or spec.port

    async def run() -> dict[str, Any]:
        prober = LoginProber(config)
        try:
            return await prober.calibrate(port)
        finally:
            await prober.aclose()

    report = asyncio.run(run())
    print(f"页面: {report.get('href')}  标题: {report.get('title')}")
    candidates = report.get("candidates", [])
    if not candidates:
        print("没有找到候选节点：页面可能还没加载完，或登录已过期。")
    print("候选节点（按位置从上到下），挑一个稳定的 class 写进 login_probe.shop_name_selectors：")
    for cand in report.get("candidates", []):
        selector = ("#" + cand["id"]) if cand.get("id") else (cand.get("tag", "") + ("." + ".".join(cand["cls"].split()[:2]) if cand.get("cls") else ""))
        print(f"  y={cand.get('y', 0):>5}  x={cand.get('x', 0):>5}  {cand.get('tag', ''):<10} {selector:<48} {cand.get('text', '')}")
    return 0


# ---------------------------------------------------------------- parser


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="cdp-fleet", description="CDP Fleet Manager —— 一店一常驻 Chrome 实例管理")
    parser.add_argument("--version", action="version", version=f"cdp-fleet {__version__}")
    sub = parser.add_subparsers(dest="command", required=True)

    def common(p: argparse.ArgumentParser, remote: bool = True) -> None:
        p.add_argument("--config", help="配置文件路径（默认 /etc/cdp-fleet-manager/config.yaml）")
        if remote:
            p.add_argument("--server", help="管理服务地址（默认取自配置 server.host/port）")
            p.add_argument("--token", help="API 令牌（默认读环境变量 CDP_FLEET_TOKEN）")

    p = sub.add_parser("serve", help="前台运行管理服务（systemd 单元使用）")
    common(p, remote=False)
    p.add_argument("--host")
    p.add_argument("--port", type=int)
    p.add_argument("--no-autostart", action="store_true", help="启动时不自动拉起常驻实例")
    p.add_argument("--log-level", default="info")
    p.set_defaults(func=cmd_serve)

    for action in ("start", "stop", "restart"):
        p = sub.add_parser(action, help=f"{action} 一个店铺实例（start/stop 可用 all 表示常驻实例）")
        common(p)
        p.add_argument("store", help="店号，如 41（start/stop 可写 all）")
        if action != "restart":
            p.add_argument("--no-wait", action="store_true", help="不等待操作完成")
            p.add_argument("--all", action="store_true", help="配合 start all：连按需实例一起拉起")
        p.set_defaults(func=cmd_instance_action, action=action)

    for action in ("port", "url"):
        p = sub.add_parser(action, help=f"只输出店铺 {action}（给采集脚本用）")
        common(p)
        p.add_argument("store")
        p.set_defaults(func=cmd_endpoint, action=action)

    p = sub.add_parser("list", aliases=["status"], help="查看全部实例状态")
    common(p)
    p.add_argument("--watch", action="store_true", help="持续刷新")
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_list)

    p = sub.add_parser("login", help="查看某店的登录态")
    common(p)
    p.add_argument("store")
    p.set_defaults(func=cmd_login)

    p = sub.add_parser("probe", help="立即巡检某店登录态")
    common(p)
    p.add_argument("store")
    p.set_defaults(func=cmd_probe)

    p = sub.add_parser("simulate", help="模拟登录态（验收用）：simulate 41 expired / simulate 41 clear")
    common(p)
    p.add_argument("store")
    p.add_argument("status", help="expired | logged_in | wrong_account | unknown | clear")
    p.set_defaults(func=cmd_simulate)

    p = sub.add_parser("alerts", help="查看告警记录")
    common(p)
    p.add_argument("--limit", type=int, default=30)
    p.set_defaults(func=cmd_alerts)

    p = sub.add_parser("config", help="config show（脱敏）/ config path")
    common(p)
    p.add_argument("action", nargs="?", default="show", choices=["show", "path"])
    p.set_defaults(func=cmd_config)

    p = sub.add_parser("base-url", help="输出管理服务地址")
    common(p)
    p.set_defaults(func=cmd_base_url)

    p = sub.add_parser("check", help="部署前自检（不需要守护进程在运行）")
    common(p, remote=False)
    p.set_defaults(func=cmd_check)

    p = sub.add_parser("calibrate", help="打印页头候选节点，用于校准店铺名选择器")
    common(p, remote=False)
    p.add_argument("store")
    p.add_argument("--port", type=int, help="默认取该店配置的 CDP 端口")
    p.set_defaults(func=cmd_calibrate)
    return parser


def main(argv: Optional[list[str]] = None) -> int:
    args = build_parser().parse_args(argv)
    if args.command == "serve":
        import logging

        logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    try:
        if args.command == "list" and args.watch:
            return _watch(args)
        func: Callable[[argparse.Namespace], int] = args.func
        return func(args)
    except ApiError as exc:
        print(f"错误：{exc}", file=sys.stderr)
        return 2
    except (FileNotFoundError, ValueError) as exc:
        print(f"错误：{exc}", file=sys.stderr)
        return 2
    except OSError as exc:  # e.g. DevTools endpoint of the instance is not reachable
        print(f"错误：无法连接实例（{exc}）。请确认该店铺实例已启动：cdp-fleet list", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        return 130


def _watch(args: argparse.Namespace) -> int:
    """Redraw the status table every two seconds until interrupted."""
    last_error = ""
    while True:
        try:
            cmd_list(args)
            last_error = ""
        except ApiError as exc:
            if str(exc) != last_error:
                print(str(exc), end="\r", flush=True)
                last_error = str(exc)
        time.sleep(2)


if __name__ == "__main__":
    sys.exit(main())
