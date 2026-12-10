"""cdp_fleet.config - YAML configuration (validated with pydantic) for the fleet manager.

Resolution order of the config file: explicit path -> $CDP_FLEET_CONFIG ->
/etc/cdp-fleet-manager/config.yaml -> ./config.yaml -> built-in defaults.

Secrets (Feishu webhook, API token) can be supplied through environment
variables so they never need to live in the repo:

    CDP_FLEET_FEISHU_WEBHOOK_URL, CDP_FLEET_FEISHU_WEBHOOK_SECRET, CDP_FLEET_AUTH_TOKEN
"""
from __future__ import annotations

import os
from pathlib import Path
from typing import Any, Optional

import yaml
from pydantic import BaseModel, Field, field_validator, model_validator

from .models import InstanceMode, InstanceSpec

CONFIG_ENV = "CDP_FLEET_CONFIG"
DEFAULT_CONFIG_PATHS = ("/etc/cdp-fleet-manager/config.yaml", "config.yaml")

# Port plan agreed with the collection scripts: one debugging port per shop.
DEFAULT_PORT_PLAN = {"41": 9241, "31": 9231, "16": 9216, "05": 9205, "06": 9206, "104": 9204}

LOCK_MODES = ("honor", "flock", "pidfile")

DEFAULT_SHOP_NAME_SELECTORS = [
    "[class*='shopName']",
    "[class*='shop-name']",
    "[class*='shop_name']",
    "[class*='storeName']",
    "[class*='store-name']",
    "[class*='venderName']",
    "[class*='vender-name']",
    ".shop-name",
    ".header-shop",
]
DEFAULT_LOGIN_URL_PATTERNS = [
    "passport.jd.com",
    "login.jd.com",
    "passport.shop.jd.com",
    "/login",
    "signin",
]
DEFAULT_LOGIN_PAGE_SELECTORS = [
    "#loginname",
    "input[name='loginName']",
    ".login-box",
    "#formlogin",
    "iframe[src*='passport.jd.com']",
]


class ServerConfig(BaseModel):
    host: str = "127.0.0.1"
    port: int = Field(default=8787, ge=1, le=65535)
    # Optional. If set, /api/* requests must send "X-Api-Token: <token>" (or ?token=).
    auth_token: str = ""


class ChromeConfig(BaseModel):
    path: str = "/home/pc/tools/chrome-cft/chrome-linux64/chrome"
    # Appended to every instance (after the mandatory flags).
    extra_args: list[str] = Field(default_factory=list)
    # Extra environment variables for the Chrome processes (DISPLAY, WAYLAND_DISPLAY, ...).
    env: dict[str, str] = Field(default_factory=dict)
    # Seconds to wait for the DevTools endpoint after launching Chrome.
    start_timeout: float = 30.0
    # Seconds to wait for a graceful shutdown before escalating to SIGKILL.
    stop_timeout: float = 20.0
    # Remove stale Chrome SingletonLock/Socket/Cookie symlinks left by a killed instance.
    clean_stale_singleton: bool = True
    # Flags added on top of the mandatory ones required by the task.
    default_args: list[str] = Field(
        default_factory=lambda: [
            "--no-default-browser-check",
            "--hide-crash-restore-bubble",
            "--disable-dev-shm-usage",
        ]
    )


class PathsConfig(BaseModel):
    # Profile directory of a shop: {profile_root}/jd{store}
    profile_root: str = "/home/pc/cdp-profiles"
    # Lock file of a shop: {lock_dir}/cdp-jd{store}.lock
    lock_dir: str = "/home/pc/.openclaw/workspace/tmp"
    # Per-instance Chrome stdout/stderr: {log_dir}/jd{store}.log
    log_dir: str = "/var/log/cdp-fleet-manager"
    # Runtime state of the manager (alerts history, pid file).
    state_dir: str = "/var/lib/cdp-fleet-manager"


class InstanceConfig(BaseModel):
    # Shop number as a string; keep the quotes for shops with a leading zero ("05").
    store: str
    port: int = Field(ge=1, le=65535)
    mode: InstanceMode = InstanceMode.PERSISTENT
    label: str = ""
    # Default: True for persistent instances, False for on-demand ones.
    autostart: Optional[bool] = None
    headless: bool = False
    extra_args: list[str] = Field(default_factory=list)
    # When set, a logged-in shop name that does not contain this text is reported
    # as "wrong_account" (catches a profile that was logged in as a different shop).
    expected_shop_name: Optional[str] = None
    # On-demand only: seconds without activity before the instance is stopped.
    idle_ttl: Optional[int] = None
    chrome_path: Optional[str] = None
    # Overrides for the derived paths (rarely needed).
    profile_dir: Optional[str] = None
    lock_file: Optional[str] = None

    @field_validator("store", mode="before")
    @classmethod
    def _store_as_str(cls, value: Any) -> str:
        if isinstance(value, bool):
            raise ValueError("store must be a shop number string such as \"41\"")
        if isinstance(value, int):
            return str(value)
        return str(value).strip()


class SupervisorConfig(BaseModel):
    # Seconds between supervisor passes (crash detection, restarts, idle stops).
    tick_interval: float = 1.0
    # Delay before the n-th restart attempt after a crash/start failure (last value repeats).
    restart_backoff: list[float] = Field(default_factory=lambda: [0, 0, 5, 10, 20, 30, 60])
    # A "crash loop" is declared when this many failures happen within crash_loop_window seconds.
    crash_loop_threshold: int = 5
    crash_loop_window: int = 600
    # Stop all managed instances when the manager service itself stops.
    shutdown_stop_instances: bool = True
    # A live Chrome whose DevTools endpoint stops answering for this long is restarted.
    cdp_dead_after: int = 90


class OnDemandConfig(BaseModel):
    idle_ttl: int = 1800
    # An instance is "active" when it was touched (API call or CDP connection) within this window.
    active_window: int = 600


class MemoryGuardConfig(BaseModel):
    enabled: bool = True
    # Stop inactive instances when WSL memory usage is at or above this percentage.
    high_pct: float = 80.0
    # Restart instances that the guard stopped once usage is at or below this percentage.
    resume_pct: float = 70.0
    check_interval: float = 5.0
    # Also consider persistent instances as stop candidates (on-demand ones go first).
    include_persistent: bool = True


class MetricsConfig(BaseModel):
    # Seconds between tab-count / memory / liveness refreshes.
    interval: float = 5.0


class LockConfig(BaseModel):
    # honor   - never take the lock; only report whether another process holds it
    #           (safest with existing scripts: their locking keeps working untouched).
    # flock   - hold an exclusive flock(LOCK_EX) on the file while the instance runs.
    # pidfile - create the file exclusively on start (PID inside), remove it on stop.
    mode: str = "honor"
    # For flock/pidfile: what to do when the lock is already held by someone else.
    conflict: str = "fail"  # fail | ignore

    @model_validator(mode="after")
    def _validate_mode(self) -> "LockConfig":
        if self.mode not in LOCK_MODES:
            raise ValueError(f"lock.mode must be one of {LOCK_MODES}, got {self.mode!r}")
        if self.conflict not in ("fail", "ignore"):
            raise ValueError("lock.conflict must be 'fail' or 'ignore'")
        return self


class LoginProbeConfig(BaseModel):
    enabled: bool = True
    # Seconds between login-state inspections of each instance.
    interval: int = 300
    # Page opened (in a background tab) when the instance has no matching page open.
    url: str = "https://jdsz.jd.com/szweb/view/index/home.html"
    # Pages whose URL starts with one of these are used for the probe as-is.
    url_prefixes: list[str] = Field(default_factory=lambda: ["https://jdsz.jd.com/"])
    # First selector that yields non-empty text is taken as the shop name.
    # Tune with:  cdp-fleet calibrate <store>
    shop_name_selectors: list[str] = Field(default_factory=lambda: list(DEFAULT_SHOP_NAME_SELECTORS))
    # Optional regex applied to the header text; its first capture group is the shop name.
    shop_name_regex: str = ""
    header_selectors: list[str] = Field(default_factory=lambda: ["header", "[class*='header']", "[class*='Header']"])
    # URL substrings that mean "the session expired and we were bounced to the login page".
    login_url_patterns: list[str] = Field(default_factory=lambda: list(DEFAULT_LOGIN_URL_PATTERNS))
    # Elements whose presence means the login form is showing.
    login_page_selectors: list[str] = Field(default_factory=lambda: list(DEFAULT_LOGIN_PAGE_SELECTORS))
    open_tab_if_missing: bool = True
    close_probe_tab: bool = True
    page_load_timeout: int = 20
    # Alert when the state stays "unknown" for this many consecutive probes.
    unknown_alert_after: int = 3
    # Delay between probing consecutive instances (spreads the load).
    stagger_seconds: int = 15


class FeishuConfig(BaseModel):
    # Custom-bot webhook of the Feishu group, e.g. https://open.feishu.cn/open-apis/bot/v2/hook/xxxx
    webhook_url: str = ""
    # Optional signing secret of the custom bot.
    webhook_secret: str = ""
    timeout: float = 10.0


class AlertsConfig(BaseModel):
    # Minimum seconds between two alerts of the same kind for the same shop.
    cooldown_minutes: int = 30
    notify_recovered: bool = True
    alert_on_crash_loop: bool = True
    alert_on_start_failed: bool = True
    alert_on_guard: bool = True
    # open_ids to @ in every alert (e.g. the user's own ou_xxx).
    at_open_ids: list[str] = Field(default_factory=list)
    feishu: FeishuConfig = Field(default_factory=FeishuConfig)
    # Optional external command; the alert text is passed on stdin (escape hatch).
    command: str = ""
    # Only record alerts locally, never call the webhook/command (tests, dry runs).
    log_only: bool = False


class AppConfig(BaseModel):
    server: ServerConfig = Field(default_factory=ServerConfig)
    chrome: ChromeConfig = Field(default_factory=ChromeConfig)
    paths: PathsConfig = Field(default_factory=PathsConfig)
    instances: list[InstanceConfig] = Field(
        default_factory=lambda: [
            InstanceConfig(store=store, port=port, mode=(InstanceMode.ONDEMAND if store == "104" else InstanceMode.PERSISTENT))
            for store, port in DEFAULT_PORT_PLAN.items()
        ]
    )
    supervisor: SupervisorConfig = Field(default_factory=SupervisorConfig)
    ondemand: OnDemandConfig = Field(default_factory=OnDemandConfig)
    memory_guard: MemoryGuardConfig = Field(default_factory=MemoryGuardConfig)
    metrics: MetricsConfig = Field(default_factory=MetricsConfig)
    lock: LockConfig = Field(default_factory=LockConfig)
    login_probe: LoginProbeConfig = Field(default_factory=LoginProbeConfig)
    alerts: AlertsConfig = Field(default_factory=AlertsConfig)

    @model_validator(mode="after")
    def _validate_instances(self) -> "AppConfig":
        stores = [inst.store for inst in self.instances]
        if len(set(stores)) != len(stores):
            raise ValueError("duplicate store numbers in instances")
        if any(not store for store in stores):
            raise ValueError("instance store must not be empty")
        ports = [inst.port for inst in self.instances]
        if len(set(ports)) != len(ports):
            raise ValueError("duplicate ports in instances")
        if self.server.port in ports:
            raise ValueError(f"server.port {self.server.port} collides with an instance port")
        return self

    @property
    def source_path(self) -> Optional[str]:
        return getattr(self, "_source_path", None)

    def instance_specs(self) -> list[InstanceSpec]:
        """Build the per-shop InstanceSpec list (derives profile dir and lock file)."""
        specs: list[InstanceSpec] = []
        for inst in self.instances:
            profile_dir = Path(inst.profile_dir) if inst.profile_dir else Path(self.paths.profile_root) / f"jd{inst.store}"
            lock_file = Path(inst.lock_file) if inst.lock_file else Path(self.paths.lock_dir) / f"cdp-jd{inst.store}.lock"
            specs.append(
                InstanceSpec(
                    store=inst.store,
                    port=inst.port,
                    mode=inst.mode,
                    profile_dir=profile_dir,
                    lock_file=lock_file,
                    chrome_path=inst.chrome_path or self.chrome.path,
                    extra_args=[*self.chrome.extra_args, *inst.extra_args],
                    autostart=inst.autostart if inst.autostart is not None else inst.mode == InstanceMode.PERSISTENT,
                    headless=inst.headless,
                    expected_shop_name=inst.expected_shop_name,
                    idle_ttl=inst.idle_ttl if inst.idle_ttl is not None else self.ondemand.idle_ttl,
                    label=inst.label,
                )
            )
        return specs

    def apply_env(self, environ: Optional[dict[str, str]] = None) -> "AppConfig":
        """Override secret settings from the environment (in place)."""
        env = os.environ if environ is None else environ
        if env.get("CDP_FLEET_FEISHU_WEBHOOK_URL"):
            self.alerts.feishu.webhook_url = env["CDP_FLEET_FEISHU_WEBHOOK_URL"]
        if env.get("CDP_FLEET_FEISHU_WEBHOOK_SECRET"):
            self.alerts.feishu.webhook_secret = env["CDP_FLEET_FEISHU_WEBHOOK_SECRET"]
        if env.get("CDP_FLEET_AUTH_TOKEN"):
            self.server.auth_token = env["CDP_FLEET_AUTH_TOKEN"]
        return self

    def sanitized(self) -> dict[str, Any]:
        """Config as JSON-compatible dict with secrets masked."""
        data = self.model_dump(mode="json")
        feishu = data["alerts"]["feishu"]
        for key in ("webhook_url", "webhook_secret"):
            if feishu.get(key):
                feishu[key] = "***"
        if data["server"].get("auth_token"):
            data["server"]["auth_token"] = "***"
        return data

    def daemon_base_url(self) -> str:
        host = "127.0.0.1" if self.server.host in ("0.0.0.0", "::", "[::]") else self.server.host
        return f"http://{host}:{self.server.port}"


def resolve_config_path(path: Optional[str] = None) -> Optional[Path]:
    """Return the config file to load, or None when only defaults should be used."""
    candidates: list[str] = []
    if path:
        candidates.append(path)
    else:
        if os.environ.get(CONFIG_ENV):
            candidates.append(os.environ[CONFIG_ENV])
        candidates.extend(DEFAULT_CONFIG_PATHS)
    for candidate in candidates:
        p = Path(candidate).expanduser()
        if p.is_file():
            return p
    if path:
        raise FileNotFoundError(f"config file not found: {path}")
    return None


def load_config(path: Optional[str] = None) -> AppConfig:
    """Load, validate and environment-patch the configuration."""
    config_path = resolve_config_path(path)
    if config_path is None:
        config = AppConfig()
    else:
        with open(config_path, "r", encoding="utf-8") as fh:
            data = yaml.safe_load(fh) or {}
        if not isinstance(data, dict):
            raise ValueError(f"{config_path}: top level must be a mapping")
        config = AppConfig.model_validate(data)
        object.__setattr__(config, "_source_path", str(config_path))
    return config.apply_env()
