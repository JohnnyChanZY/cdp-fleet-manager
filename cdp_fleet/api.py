"""cdp_fleet.api - REST API and static web panel of the fleet manager.

Endpoints (JSON; all timestamps are epoch seconds):

    GET  /                                          web panel
    GET  /healthz                                   liveness (no auth)
    GET  /api/instances                             every instance + system stats
    GET  /api/instances/{store}                     one instance (port, cdp_url, login_state ...)
    POST /api/instances/{store}/start?wait=true     start, waits until running/failed
    POST /api/instances/{store}/stop                stop (graceful CDP Browser.close first)
    POST /api/instances/{store}/restart
    POST /api/instances/{store}/probe               run the login check right now
    GET  /api/instances/{store}/login_state
    POST /api/instances/{store}/login_state/simulate   {"status": "expired"} - test hook
    DELETE /api/instances/{store}/login_state/simulate  clear the simulated state
    POST /api/instances/start-all?scope=persistent|all
    POST /api/instances/stop-all
    GET  /api/alerts?limit=50                       alert history, newest first
    GET  /api/config                                config with secrets masked
    POST /api/system/memory-simulate  {"usage_pct": 85}   test hook for the memory guard
    DELETE /api/system/memory-simulate
"""
from __future__ import annotations

import logging
import os
import secrets
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, Awaitable, Callable, Optional

from fastapi import Depends, FastAPI, Header, HTTPException, Query, Request
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from . import __version__
from .config import AppConfig, load_config
from .daemon import Daemon
from .models import InstanceState, InstanceStatus, LoginStatus

log = logging.getLogger("cdp_fleet.api")

STATIC_DIR = Path(__file__).resolve().parent / "static"


class SimulateBody(BaseModel):
    status: str = Field(description="login status to simulate: expired | logged_in | wrong_account | unknown")


class MemoryBody(BaseModel):
    usage_pct: float = Field(ge=0, le=100)


def _require_token_maker(config: AppConfig) -> Callable[..., Awaitable[None]]:
    expected = config.server.auth_token

    async def require_token(
        x_api_token: Optional[str] = Header(default=None),
        token: Optional[str] = Query(default=None),
    ) -> None:
        if expected and not secrets.compare_digest(x_api_token or token or "", expected):
            raise HTTPException(status_code=401, detail="missing or invalid API token (X-Api-Token)")

    return require_token


def create_app(
    config: Optional[AppConfig] = None,
    *,
    daemon: Optional[Daemon] = None,
    autostart: bool = True,
) -> FastAPI:
    """Build the app. ``daemon`` is injectable for tests; ``autostart=False`` keeps the
    lifespan from starting/stopping it (also used by tests)."""
    config = config if config is not None else load_config()
    require_token = _require_token_maker(config)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        if app.state.daemon is None:
            app.state.daemon = Daemon(app.state.config)
        if app.state.autostart:
            await app.state.daemon.start()
        try:
            yield
        finally:
            if app.state.autostart:
                await app.state.daemon.shutdown()

    app = FastAPI(
        title="CDP Fleet Manager",
        version=__version__,
        lifespan=lifespan,
        docs_url="/api/docs",
        redoc_url=None,
        openapi_url="/api/openapi.json",
    )
    app.state.config = config
    app.state.daemon = daemon
    app.state.autostart = autostart

    def daemon_of(request: Request) -> Daemon:
        instance = request.app.state.daemon
        if instance is None:  # lifespan has not run yet (or autostart=False without injection)
            raise HTTPException(status_code=503, detail="daemon not running")
        return instance

    def spec_of(daemon: Daemon, store: str) -> None:
        try:
            daemon.manager.spec(store)
        except KeyError:
            raise HTTPException(status_code=404, detail=f"unknown store: {store!r}")

    async def action(
        daemon: Daemon,
        store: str,
        run: Callable[[], Awaitable[InstanceStatus]],
        *,
        want: InstanceState,
    ) -> dict[str, Any]:
        spec_of(daemon, store)
        try:
            status = await run()
        except RuntimeError as exc:  # shutting down
            raise HTTPException(status_code=503, detail=str(exc))
        except HTTPException:
            raise
        except Exception as exc:
            log.exception("action on store %s failed", store)
            raise HTTPException(status_code=500, detail=f"{type(exc).__name__}: {exc}")
        return {"ok": status.state is want, "instance": status.to_dict()}

    @app.get("/healthz")
    async def healthz(request: Request) -> dict[str, Any]:
        daemon = request.app.state.daemon
        payload: dict[str, Any] = {"ok": True, "version": __version__, "pid": os.getpid()}
        if daemon is not None and daemon.started_at is not None:
            statuses = daemon.manager.statuses()
            payload["uptime_s"] = int(daemon.clock() - daemon.started_at)
            payload["instances"] = {
                "total": len(statuses),
                "running": sum(1 for s in statuses if s.state is InstanceState.RUNNING),
            }
        return payload

    @app.get("/api/instances")
    async def list_instances(request: Request, _: None = Depends(require_token)) -> dict[str, Any]:
        daemon = daemon_of(request)
        return {
            "server_time": daemon.clock(),
            "system": daemon.system_stats().to_dict(),
            "instances": [status.to_dict() for status in daemon.manager.statuses()],
        }

    @app.post("/api/instances/start-all")
    async def start_all(request: Request, scope: str = Query(default="persistent"), _: None = Depends(require_token)) -> dict[str, Any]:
        daemon = daemon_of(request)
        if scope not in ("persistent", "all"):
            raise HTTPException(status_code=400, detail="scope must be 'persistent' or 'all'")
        statuses = await daemon.manager.start_all(scope=scope)
        return {"ok": all(s.state is InstanceState.RUNNING for s in statuses), "instances": [s.to_dict() for s in statuses]}

    @app.post("/api/instances/stop-all")
    async def stop_all(request: Request, _: None = Depends(require_token)) -> dict[str, Any]:
        daemon = daemon_of(request)
        statuses = await daemon.manager.stop_all(reason="user")
        return {"ok": all(s.state is InstanceState.STOPPED for s in statuses), "instances": [s.to_dict() for s in statuses]}

    @app.get("/api/instances/{store}")
    async def instance(request: Request, store: str, _: None = Depends(require_token)) -> dict[str, Any]:
        daemon = daemon_of(request)
        spec_of(daemon, store)
        return {"instance": daemon.manager.status(store).to_dict()}

    @app.post("/api/instances/{store}/start")
    async def start(
        request: Request,
        store: str,
        wait: bool = True,
        timeout: Optional[float] = Query(default=None, gt=0),
        _: None = Depends(require_token),
    ) -> dict[str, Any]:
        daemon = daemon_of(request)
        return await action(daemon, store, lambda: daemon.manager.start(store, reason="user", wait=wait, timeout=timeout), want=InstanceState.RUNNING)

    @app.post("/api/instances/{store}/stop")
    async def stop(
        request: Request,
        store: str,
        wait: bool = True,
        timeout: Optional[float] = Query(default=None, gt=0),
        _: None = Depends(require_token),
    ) -> dict[str, Any]:
        daemon = daemon_of(request)
        return await action(daemon, store, lambda: daemon.manager.stop(store, reason="user", wait=wait, timeout=timeout), want=InstanceState.STOPPED)

    @app.post("/api/instances/{store}/restart")
    async def restart(
        request: Request,
        store: str,
        wait: bool = True,
        timeout: Optional[float] = Query(default=None, gt=0),
        _: None = Depends(require_token),
    ) -> dict[str, Any]:
        daemon = daemon_of(request)
        return await action(daemon, store, lambda: daemon.manager.restart(store, reason="user", wait=wait, timeout=timeout), want=InstanceState.RUNNING)

    @app.get("/api/instances/{store}/login_state")
    async def login_state(request: Request, store: str, _: None = Depends(require_token)) -> dict[str, Any]:
        daemon = daemon_of(request)
        spec_of(daemon, store)
        return {"store": store, **daemon.manager.get_login_state(store).to_dict()}

    @app.post("/api/instances/{store}/probe")
    async def probe(request: Request, store: str, _: None = Depends(require_token)) -> dict[str, Any]:
        daemon = daemon_of(request)
        spec_of(daemon, store)
        try:
            result = await daemon.probe_store(daemon.manager.spec(store))
        except Exception as exc:
            log.exception("probe on store %s failed", store)
            raise HTTPException(status_code=500, detail=f"{type(exc).__name__}: {exc}")
        return {"ok": result.status is not LoginStatus.UNKNOWN, "instance": daemon.manager.status(store).to_dict()}

    @app.post("/api/instances/{store}/login_state/simulate")
    async def simulate(request: Request, store: str, body: SimulateBody, _: None = Depends(require_token)) -> dict[str, Any]:
        daemon = daemon_of(request)
        spec_of(daemon, store)
        try:
            status = LoginStatus(body.status.strip().lower())
        except ValueError:
            raise HTTPException(status_code=400, detail=f"unknown login status: {body.status!r}")
        try:
            state = await daemon.simulate_login(store, status)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        return {"ok": True, "simulated": True, "store": store, **state.to_dict()}

    @app.delete("/api/instances/{store}/login_state/simulate")
    async def clear_simulation(request: Request, store: str, _: None = Depends(require_token)) -> dict[str, Any]:
        daemon = daemon_of(request)
        spec_of(daemon, store)
        state = await daemon.simulate_login(store, None)
        return {"ok": True, "simulated": False, "store": store, **state.to_dict()}

    @app.get("/api/alerts")
    async def alerts(request: Request, limit: int = Query(default=50, ge=1, le=500), _: None = Depends(require_token)) -> dict[str, Any]:
        daemon = daemon_of(request)
        return {"alerts": [alert.to_dict() for alert in daemon.alerts.recent(limit)]}

    @app.get("/api/config")
    async def show_config(request: Request, _: None = Depends(require_token)) -> dict[str, Any]:
        daemon = daemon_of(request)
        return {"config": daemon.config.sanitized(), "config_path": daemon.config.source_path}

    @app.post("/api/system/memory-simulate")
    async def memory_simulate(request: Request, body: MemoryBody, _: None = Depends(require_token)) -> dict[str, Any]:
        daemon = daemon_of(request)
        return {"ok": True, "system": (await daemon.set_memory_simulation(body.usage_pct)).to_dict()}

    @app.delete("/api/system/memory-simulate")
    async def clear_memory_simulation(request: Request, _: None = Depends(require_token)) -> dict[str, Any]:
        daemon = daemon_of(request)
        return {"ok": True, "system": (await daemon.set_memory_simulation(None)).to_dict()}

    if STATIC_DIR.is_dir():
        app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")

        @app.get("/", include_in_schema=False)
        async def index() -> FileResponse:
            return FileResponse(STATIC_DIR / "index.html", headers={"Cache-Control": "no-cache"})

    return app
