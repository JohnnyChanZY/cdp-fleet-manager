"""cdp_fleet.models - shared data types for the CDP Fleet Manager.

These dataclasses are the contract between the supervisor, the login prober,
the alert hub, the REST API and the web UI. Every type has ``to_dict()`` which
defines the JSON shape returned by the API. Timestamps are epoch seconds (float).
"""
from __future__ import annotations

import time
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from typing import Any, Optional


class InstanceMode(str, Enum):
    PERSISTENT = "persistent"  # always on: auto start at boot, auto restart on crash
    ONDEMAND = "ondemand"      # started on request, stopped after being idle


class InstanceState(str, Enum):
    STOPPED = "stopped"
    STARTING = "starting"
    RUNNING = "running"
    STOPPING = "stopping"
    ERROR = "error"


class LoginStatus(str, Enum):
    UNKNOWN = "unknown"          # not checked yet, or the page could not be interpreted
    LOGGED_IN = "logged_in"
    EXPIRED = "expired"          # redirected to login / login form visible
    WRONG_ACCOUNT = "wrong_account"  # logged in, but as a different shop than expected
    OFFLINE = "offline"          # instance is not running


class AlertKind(str, Enum):
    LOGIN_EXPIRED = "login_expired"
    LOGIN_UNKNOWN = "login_unknown"
    WRONG_ACCOUNT = "wrong_account"
    LOGIN_RECOVERED = "login_recovered"
    CRASH_LOOP = "crash_loop"
    START_FAILED = "start_failed"
    PORT_CONFLICT = "port_conflict"
    MEMORY_GUARD_STOP = "memory_guard_stop"
    MEMORY_GUARD_RESUME = "memory_guard_resume"


@dataclass
class InstanceSpec:
    """Static definition of one Chrome instance (built from the config file)."""

    store: str
    port: int
    mode: InstanceMode = InstanceMode.PERSISTENT
    profile_dir: Path = Path(".")
    lock_file: Path = Path(".")
    chrome_path: str = ""
    extra_args: list[str] = field(default_factory=list)
    autostart: bool = True
    headless: bool = False
    expected_shop_name: Optional[str] = None
    idle_ttl: int = 1800
    label: str = ""

    @property
    def profile_marker(self) -> str:
        """Command-line marker that identifies every process of this instance."""
        return f"--user-data-dir={self.profile_dir}"

    @property
    def cdp_url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    def to_dict(self) -> dict[str, Any]:
        return {
            "store": self.store,
            "port": self.port,
            "mode": self.mode.value,
            "profile_dir": str(self.profile_dir),
            "lock_file": str(self.lock_file),
            "chrome_path": self.chrome_path,
            "extra_args": list(self.extra_args),
            "autostart": self.autostart,
            "headless": self.headless,
            "expected_shop_name": self.expected_shop_name,
            "idle_ttl": self.idle_ttl,
            "label": self.label,
        }


@dataclass
class LoginState:
    """Result of the periodic login-state inspection for one instance."""

    status: LoginStatus = LoginStatus.UNKNOWN
    shop_name: Optional[str] = None
    expected_shop_name: Optional[str] = None
    url: Optional[str] = None
    selector: Optional[str] = None
    checked_at: Optional[float] = None
    error: Optional[str] = None
    consecutive_unknown: int = 0
    simulated: Optional[str] = None  # simulated status currently forced, if any

    def to_dict(self) -> dict[str, Any]:
        return {
            "status": self.status.value,
            "shop_name": self.shop_name,
            "expected_shop_name": self.expected_shop_name,
            "url": self.url,
            "selector": self.selector,
            "checked_at": self.checked_at,
            "error": self.error,
            "consecutive_unknown": self.consecutive_unknown,
            "simulated": self.simulated,
        }


@dataclass
class ProbeResult:
    """Outcome of a single login probe (produced by cdp_fleet.probe)."""

    status: LoginStatus
    shop_name: Optional[str] = None
    url: Optional[str] = None
    selector: Optional[str] = None
    error: Optional[str] = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "status": self.status.value,
            "shop_name": self.shop_name,
            "url": self.url,
            "selector": self.selector,
            "error": self.error,
        }


@dataclass
class InstanceStats:
    """Live process metrics of one instance (produced by the Chrome runner)."""

    pid: Optional[int] = None
    pids: list[int] = field(default_factory=list)
    rss_mb: float = 0.0
    pss_mb: float = 0.0
    tab_count: Optional[int] = None
    cdp_ok: bool = False
    ws_url: Optional[str] = None
    external_connections: int = 0  # established CDP connections from other processes
    error: Optional[str] = None
    checked_at: float = field(default_factory=time.time)

    def to_dict(self) -> dict[str, Any]:
        return {
            "pid": self.pid,
            "pids": list(self.pids),
            "rss_mb": round(self.rss_mb, 1),
            "pss_mb": round(self.pss_mb, 1),
            "tab_count": self.tab_count,
            "cdp_ok": self.cdp_ok,
            "ws_url": self.ws_url,
            "external_connections": self.external_connections,
            "error": self.error,
            "checked_at": self.checked_at,
        }


@dataclass
class LockInfo:
    """State of the per-instance lock file."""

    path: str = ""
    mode: str = "honor"
    held_by_us: bool = False
    held_by_other: bool = False
    other_pid: Optional[int] = None
    detail: Optional[str] = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "path": self.path,
            "mode": self.mode,
            "held_by_us": self.held_by_us,
            "held_by_other": self.held_by_other,
            "other_pid": self.other_pid,
            "detail": self.detail,
        }


@dataclass
class InstanceStatus:
    """Full status of one instance, as returned by the REST API."""

    store: str
    mode: InstanceMode
    state: InstanceState
    desired_up: bool
    port: int
    profile_dir: str
    lock_file: str
    pid: Optional[int] = None
    tabs: Optional[int] = None
    memory_mb: Optional[float] = None
    login_state: LoginState = field(default_factory=LoginState)
    last_seen_at: Optional[float] = None  # last successful CDP liveness check
    started_at: Optional[float] = None
    uptime_s: Optional[int] = None
    restarts: int = 0
    last_error: Optional[str] = None
    stopped_by: Optional[str] = None  # user | idle | guard | system | crash
    guard_hold: bool = False
    active: bool = False
    last_activity_at: Optional[float] = None
    lock: LockInfo = field(default_factory=LockInfo)
    adopted: bool = False
    headless: bool = False
    label: str = ""
    ws_url: Optional[str] = None
    rss_mb: Optional[float] = None
    pss_mb: Optional[float] = None
    process_count: int = 0

    @property
    def cdp_url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    def to_dict(self) -> dict[str, Any]:
        return {
            "store": self.store,
            "label": self.label,
            "mode": self.mode.value,
            "state": self.state.value,
            "desired_up": self.desired_up,
            "port": self.port,
            "cdp_url": self.cdp_url,
            "ws_url": self.ws_url,
            "pid": self.pid,
            "tabs": self.tabs,
            "memory_mb": round(self.memory_mb, 1) if self.memory_mb is not None else None,
            "rss_mb": round(self.rss_mb, 1) if self.rss_mb is not None else None,
            "pss_mb": round(self.pss_mb, 1) if self.pss_mb is not None else None,
            "process_count": self.process_count,
            "profile_dir": self.profile_dir,
            "lock_file": self.lock_file,
            "headless": self.headless,
            "adopted": self.adopted,
            "login_state": self.login_state.to_dict(),
            "last_seen_at": self.last_seen_at,
            "started_at": self.started_at,
            "uptime_s": self.uptime_s,
            "restarts": self.restarts,
            "last_error": self.last_error,
            "stopped_by": self.stopped_by,
            "guard_hold": self.guard_hold,
            "active": self.active,
            "last_activity_at": self.last_activity_at,
            "lock": self.lock.to_dict(),
        }


@dataclass
class SystemStats:
    """WSL memory usage and memory-guard state."""

    mem_total_mb: int = 0
    mem_available_mb: int = 0
    mem_used_mb: int = 0
    mem_usage_pct: float = 0.0
    threshold_pct: float = 80.0
    resume_pct: float = 70.0
    guard_active: bool = False  # usage is above the stop threshold right now
    simulated: bool = False
    checked_at: float = field(default_factory=time.time)

    def to_dict(self) -> dict[str, Any]:
        return {
            "mem_total_mb": self.mem_total_mb,
            "mem_available_mb": self.mem_available_mb,
            "mem_used_mb": self.mem_used_mb,
            "mem_usage_pct": round(self.mem_usage_pct, 1),
            "threshold_pct": self.threshold_pct,
            "resume_pct": self.resume_pct,
            "guard_active": self.guard_active,
            "simulated": self.simulated,
            "checked_at": self.checked_at,
        }


@dataclass
class Alert:
    """One alert that was fired (and dispatched to the configured channels)."""

    id: str
    kind: str
    level: str  # info | warning | critical
    text: str
    store: Optional[str] = None
    created_at: float = field(default_factory=time.time)
    simulated: bool = False
    deliveries: list[dict[str, Any]] = field(default_factory=list)

    @property
    def delivered(self) -> bool:
        return any(d.get("ok") for d in self.deliveries)

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "kind": self.kind,
            "level": self.level,
            "text": self.text,
            "store": self.store,
            "created_at": self.created_at,
            "simulated": self.simulated,
            "delivered": self.delivered,
            "deliveries": list(self.deliveries),
        }


@dataclass
class ManagerEvent:
    """Event emitted by the supervisor; the daemon turns these into alerts/logs."""

    kind: str  # start | stop | crash | restart_failed | crash_loop | port_conflict | guard_stop | guard_resume | idle_stop | hung
    message: str
    store: Optional[str] = None
    level: str = "info"  # info | warning | critical
    time: float = field(default_factory=time.time)

    def to_dict(self) -> dict[str, Any]:
        return {
            "kind": self.kind,
            "message": self.message,
            "store": self.store,
            "level": self.level,
            "time": self.time,
        }
