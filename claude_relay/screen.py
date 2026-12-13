"""The receiver's approval screen — 127.0.0.1 only, one page (static/index.html).

Reads go through view.py, actions through ReceiverStore (the same functions the CLI uses).
A page from another site must not be able to approve anything:
  - Host must be 127.0.0.1:<port> or localhost:<port> (DNS rebinding)
  - state-changing calls need Origin = this screen, the per-process token printed into the page, and JSON bodies
  - no CORS headers; the page refuses to be framed
"""
from __future__ import annotations

import asyncio
import contextlib
import logging
import secrets
import tomllib
from pathlib import Path
from typing import Callable, Optional

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse
from pydantic import BaseModel, Field

from . import daemon as D
from . import policy
from .view import contract_detail, overview

log = logging.getLogger("claude_relay.screen")
STATIC = Path(__file__).resolve().parent / "static"
DEFAULT_PORT = 8781


class Approve(BaseModel):
    budget_usd: Optional[float] = Field(None, gt=0, le=policy.MAX_BUDGET_USD)
    days: Optional[float] = Field(None, gt=0, le=policy.MAX_DAYS)


class Note(BaseModel):
    note: str = Field("", max_length=300)


def create_app(store: D.ReceiverStore, config_path: Path, *, port: int = DEFAULT_PORT, me: str = "",
               token: Optional[str] = None, clock: Optional[Callable[[], float]] = None) -> FastAPI:
    token = token or secrets.token_urlsafe(24)
    hosts = {f"127.0.0.1:{port}", f"localhost:{port}"}
    origins = {f"http://{h}" for h in hosts}
    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)

    def cfg() -> dict:
        """While the daemon runs, the config it loaded (what requests actually run under); else the file (next start)."""
        try:
            text = config_path.read_text()
        except FileNotFoundError:
            text = None
        running = store.running_config() if store.daemon_state()["state"] != "off" else None
        src = running if running is not None else text
        if src is None:
            return {}
        try:
            c = tomllib.loads(src)
        except tomllib.TOMLDecodeError as e:     # show it on the screen; approvals still work
            return {"_error": f"설정 파일을 읽지 못함: {e}"}
        if running is not None and text is not None and text != running:
            c["_changed"] = True
        return c

    @app.middleware("http")
    async def guard(request: Request, call_next):
        if request.headers.get("host", "") not in hosts:
            return JSONResponse({"error": "이 화면은 127.0.0.1에서만 열린다"}, status_code=421)
        if request.method not in ("GET", "HEAD"):
            if int(request.headers.get("content-length") or 0) > 16384:
                return JSONResponse({"error": "너무 큼"}, status_code=413)
            body = b""                 # read it first so a refusal is a clean response, not a reset connection —
            async for chunk in request.stream():   # counting as it comes: a body without content-length is capped too
                body += chunk
                if len(body) > 16384:
                    return JSONResponse({"error": "너무 큼"}, status_code=413)
            request._body = body       # the endpoint reads the same bytes
            if request.headers.get("origin") not in origins:
                return JSONResponse({"error": "다른 곳에서 온 요청"}, status_code=403)
            if not secrets.compare_digest(request.headers.get("x-relay-token", ""), token):
                return JSONResponse({"error": "화면 토큰이 맞지 않음 — 새로고침"}, status_code=403)
            if not request.headers.get("content-type", "").startswith("application/json"):
                return JSONResponse({"error": "JSON만 받음"}, status_code=415)
        resp = await call_next(request)
        resp.headers["X-Frame-Options"] = "DENY"
        resp.headers["Content-Security-Policy"] = "frame-ancestors 'none'"
        resp.headers["Referrer-Policy"] = "no-referrer"
        resp.headers["Cache-Control"] = "no-store"
        return resp

    @app.get("/", response_class=HTMLResponse)
    def index():
        return (STATIC / "index.html").read_text().replace("__RELAY_TOKEN__", token)

    @app.get("/fonts/{name}")
    def font(name: str):
        f = STATIC / "fonts" / name
        if "/" in name or not f.is_file():
            raise HTTPException(404)
        return FileResponse(f)

    def sorted_skills(c: dict) -> tuple[dict, dict]:
        """While the daemon runs, the skills it decided to offer at start (a key or folder set up since does not
        open a skill until serve restarts); else checked now."""
        if store.daemon_state()["state"] != "off":
            o = store.running_offer()
            if o is not None:
                return o
        return D.sort_skills(me, c)

    @app.get("/api/overview")
    def get_overview():
        c = cfg()
        offered, problems = sorted_skills(c)
        # bad [limits] values (serve refuses to start on them) are listed in problems; the meters use the defaults
        limits = c.get("limits") if not policy.check_limits(c.get("limits", {})) else {}
        o = overview(store, {**c, "skills": offered, "limits": limits}, clock() if clock else None)
        o.update(me=me, daemon=store.daemon_state(), configured=bool(c.get("skills")), config_path=str(config_path),
                 config_error=c.get("_error"), config_changed=bool(c.get("_changed")), problems=problems,
                 limits={"max_budget_usd": policy.MAX_BUDGET_USD, "max_days": policy.MAX_DAYS,
                         "default_days": D.DEFAULT_SESSION_DAYS})
        return o

    @app.get("/api/contracts/{cid}")
    def get_contract(cid: str):
        c = cfg()
        d = contract_detail(store, {**c, "skills": sorted_skills(c)[0]}, cid)
        if not d:
            raise HTTPException(404, "그런 권한 없음")
        return d

    def act(fn):
        try:
            return fn()
        except ValueError as e:     # not pending any more (decided elsewhere, e.g. the CLI or another tab)
            raise HTTPException(409, str(e))

    @app.post("/api/contracts/{cid}/approve")
    def approve(cid: str, body: Approve):
        return act(lambda: store.approve(cid, budget_usd=body.budget_usd, days=body.days))

    @app.post("/api/contracts/{cid}/adjust")
    def adjust(cid: str, body: Approve):
        if body.budget_usd is None and body.days is None:
            raise HTTPException(422, "바꿀 값이 없음")
        return act(lambda: store.adjust(cid, budget_usd=body.budget_usd, days=body.days))

    @app.post("/api/contracts/{cid}/reject")
    def reject(cid: str, body: Note):
        return act(lambda: store.reject(cid, body.note.strip()))

    @app.post("/api/contracts/{cid}/close")
    def close(cid: str, body: Note):
        if not store.contract(cid):
            raise HTTPException(404, "그런 권한 없음")
        return act(lambda: store.close(cid, body.note.strip()))

    return app


def port_problem(port: int) -> str:
    """Checked before the address is announced: a taken port must not be shown as the screen."""
    import os
    import socket
    if not 1 <= port <= 65535:
        return f"화면 포트 {port}는 쓸 수 없음 — 1~65535"
    with socket.socket() as so:
        if os.name != "nt":   # as uvicorn binds: a port just freed by a restart is free (on Windows this flag would share a taken port)
            so.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            so.bind(("127.0.0.1", port))
        except OSError:
            return f"화면 포트 127.0.0.1:{port}를 이미 다른 프로그램이 씀 — --screen-port(serve)·--port(screen)로 다른 포트"
    return ""


async def run(store: D.ReceiverStore, me: str, port: int = DEFAULT_PORT, announce: bool = True) -> str:
    """Serve the screen until cancelled (used by `serve` and `screen`). Returns why it could not start, if it could not."""
    import uvicorn
    why = port_problem(port)
    if why:
        log.warning(why)
        return why
    app = create_app(store, D.config_path(me), port=port, me=me)
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning", access_log=False))
    server.capture_signals = contextlib.nullcontext      # Ctrl-C stops the whole process as before
    if announce:
        print(f'{{"screen": "http://127.0.0.1:{port}/"}}', flush=True)
    try:
        await server.serve()
    except (OSError, SystemExit) as e:          # taken between the check and the bind: the daemon keeps running without it
        log.warning("화면을 못 띄움 (127.0.0.1:%s): %r", port, e)
        return f"화면을 못 띄움 (127.0.0.1:{port})"
    except asyncio.CancelledError:
        server.should_exit = True
        raise
