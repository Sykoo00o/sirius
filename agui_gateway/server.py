"""AG-UI endpoint for this project's agents. Read-only (phase 0 views + phase 1 finance chat).

    POST /agui/{agent}     body: AG-UI RunAgentInput; response: AG-UI event stream (SSE)
    GET  /healthz          liveness only, no data
    GET  /                 the dashboard page (static; holds no data). With login configured,
                           redirects to /login until signed in
    GET  /ui/{asset}       its script and stylesheet, from a fixed list
    GET  /login, POST /login, POST /logout, GET /session
                           password login (`auth.py`): signed HttpOnly cookie, throttled
    GET  /export.csv       ?brand=&stages= : hashed customer list for ad retargeting (`crm.export`)

Every data route takes either the bearer token (AGUI_GATEWAY_TOKEN, for scripts) or a signed-in
session cookie (the dashboard, same-origin only).

Choosing a view, in order:
  1. `forwardedProps.view` (+ `forwardedProps.params`), for a dashboard button;
  2. the last user message: first word is the view, the rest `key=value` params,
     e.g. "attribution since=7daysago until=today";
  3. otherwise, if the agent has a fallback view (finance: `chat`), the whole message goes there,
     with earlier user/assistant turns of `messages` as history;
  4. otherwise the run answers with the list of views (still a successful run). `help` always does.

Every run streams the same shape:
  RUN_STARTED -> STEP_STARTED(view) -> STATE_SNAPSHOT{agent, view, read_only, data}
  -> TEXT_MESSAGE_START/CONTENT/END (one-line summary) -> STEP_FINISHED -> RUN_FINISHED
A bad parameter or an unreachable upstream ends with RUN_ERROR instead, with a message safe to show.

What phase 0 refuses, and how:
  * no bearer token configured -> 503 for every run (fail closed, never served open);
  * wrong token -> 401;
  * a run carrying `resume` (an answer to an interrupt) -> RUN_ERROR code `read_only`: there are no
    approvals here yet, so nothing may be "approved" through this door;
  * client-offered `tools` and client `state` are ignored: the browser is not an authority.
"""

from __future__ import annotations

import hmac
import html
import logging
import shlex
import urllib.parse
import uuid
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import httpx
from ag_ui.core import (
    EventType,
    RunAgentInput,
    RunErrorEvent,
    RunFinishedEvent,
    RunStartedEvent,
    StateSnapshotEvent,
    StepFinishedEvent,
    StepStartedEvent,
    TextMessageContentEvent,
    TextMessageEndEvent,
    TextMessageStartEvent,
)
from ag_ui.encoder import EventEncoder
from fastapi import FastAPI, Header, HTTPException, Request
from fastapi.responses import JSONResponse, RedirectResponse, Response, StreamingResponse

from . import views as views_mod
from . import auth
from .config import GatewaySettings, gateway_token

log = logging.getLogger("agui_gateway")

STATIC = Path(__file__).resolve().parent / "static"
#: Served name -> (file, media type). Nothing else under static/ is reachable.
ASSETS = {"app.js": ("app.js", "text/javascript; charset=utf-8"),
          "style.css": ("style.css", "text/css; charset=utf-8")}
#: Same-origin only: no inline script, no third-party code, no framing.
PAGE_HEADERS = {
    "Content-Security-Policy": ("default-src 'none'; script-src 'self'; style-src 'self'; "
                                "connect-src 'self'; img-src 'self'; base-uri 'none'; "
                                "form-action 'none'; frame-ancestors 'none'"),
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
    "X-Frame-Options": "DENY",
    "Cache-Control": "no-store",
}
#: The login page is the one place a form may post (to itself).
#: `same-origin` rather than `no-referrer` here: under `no-referrer` a browser sends the form's
#: POST with `Origin: null`, which the same-origin check would have to refuse.
LOGIN_HEADERS = {**PAGE_HEADERS,
                 "Content-Security-Policy": PAGE_HEADERS["Content-Security-Policy"].replace(
                     "form-action 'none'", "form-action 'self'"),
                 "Referrer-Policy": "same-origin"}
#: `?e=` codes on /login -> the one fixed sentence shown. Nothing from the request is echoed.
LOGIN_MESSAGES = {
    "bad": "Wrong username or password.",
    "locked": "Too many wrong attempts. Try again in 15 minutes.",
    "off": "Login is not configured on this server yet (python -m agui_gateway.set_password).",
    "out": "Signed out.",
    "expired": "Your session ended. Sign in again.",
}


def _client(request: Request) -> str:
    """Cloudflare's view of the client when it is there (the gateway listens on loopback, so the
    tunnel is the only way in), else the socket peer."""
    return (request.headers.get("cf-connecting-ip") or
            (request.client.host if request.client else "") or "unknown")


def _same_origin(request: Request) -> None:
    """Cookie-authenticated writes and runs must come from this site's own page."""
    origin = request.headers.get("origin")
    if origin == "null":
        # A privacy-mode form post. Fall back to the browser's own judgement of where the
        # request came from; a missing header (not a browser) is refused as well.
        if request.headers.get("sec-fetch-site") not in ("same-origin", "none"):
            raise HTTPException(403, "cross-origin request refused")
    elif origin and urllib.parse.urlsplit(origin).netloc != request.headers.get("host", ""):
        raise HTTPException(403, "cross-origin request refused")


def _authorise(authorization: str | None, request: Request | None = None) -> str:
    """A bearer token (scripts, tests) or a signed-in session cookie (the dashboard). Neither
    configured: 503 for everything. Returns who: "token" or the username."""
    expected = gateway_token()
    login = auth.LoginConfig.from_env()
    if not expected and not login.enabled:
        raise HTTPException(503, "AGUI_GATEWAY_TOKEN is not configured; the gateway serves nothing")
    if authorization or request is None:
        scheme, _, supplied = (authorization or "").partition(" ")
        if expected and scheme.lower() == "bearer" and hmac.compare_digest(
                supplied.strip().encode(), expected.encode()):
            return "token"
        raise HTTPException(401, "missing or wrong bearer token",
                            headers={"WWW-Authenticate": "Bearer"})
    user = auth.session_user(login, request.cookies.get(auth.COOKIE))
    if not user:
        raise HTTPException(401, "sign in first", headers={"WWW-Authenticate": "Bearer"})
    _same_origin(request)
    return user


def _last_user_text(run: RunAgentInput) -> str:
    for message in reversed(run.messages or []):
        if getattr(message, "role", "") == "user":
            content = getattr(message, "content", "")
            if isinstance(content, str):
                return content
            # Multimodal content: keep only text parts.
            return " ".join(str(getattr(p, "text", "") or "") for p in content or [])
    return ""


def chat_history(run: RunAgentInput) -> list[dict[str, str]]:
    """Earlier user/assistant text turns, oldest first, excluding the current message."""
    turns = []
    for message in run.messages or []:
        role, content = getattr(message, "role", ""), getattr(message, "content", "")
        if role in ("user", "assistant") and isinstance(content, str) and content.strip():
            turns.append({"role": role, "content": content[:1500]})
    if turns and turns[-1]["role"] == "user":
        turns.pop()
    return turns[-6:]


def choose_view(run: RunAgentInput) -> tuple[str, dict[str, str]]:
    props = run.forwarded_props if isinstance(run.forwarded_props, dict) else {}
    if props.get("view"):
        raw = props.get("params") if isinstance(props.get("params"), dict) else {}
        return str(props["view"]).strip().lower(), {str(k): str(v) for k, v in raw.items()}
    text = _last_user_text(run).strip()
    if not text:
        return "", {}
    try:
        words = shlex.split(text)
    except ValueError:
        words = text.split()
    params = dict(w.split("=", 1) for w in words[1:] if "=" in w)
    return words[0].lower().lstrip("/"), params


def create_app(settings: GatewaySettings | None = None, *,
               finance_transport: httpx.AsyncBaseTransport | None = None) -> FastAPI:
    settings = settings or GatewaySettings.from_env()
    registry = views_mod.registry(settings, finance_transport)
    app = FastAPI(title="Ghost X2 AG-UI gateway", version="0.1.0", docs_url=None,
                  redoc_url=None, openapi_url=None)

    @app.get("/healthz")
    def healthz() -> dict[str, Any]:
        return {"ok": True, "phase": 0, "read_only": True}

    throttle = auth.Throttle()

    def signed_in(request: Request) -> str:
        return auth.session_user(auth.LoginConfig.from_env(), request.cookies.get(auth.COOKIE))

    @app.get("/")
    def dashboard(request: Request) -> Response:
        login = auth.LoginConfig.from_env()
        if login.enabled and not signed_in(request):
            return RedirectResponse("/login", status_code=303)
        return Response((STATIC / "index.html").read_bytes(), media_type="text/html; charset=utf-8",
                        headers=PAGE_HEADERS)

    @app.get("/login")
    def login_page(request: Request, e: str = "") -> Response:
        login = auth.LoginConfig.from_env()
        if login.enabled and signed_in(request):
            return RedirectResponse("/", status_code=303)
        message = LOGIN_MESSAGES.get(e, "") or ("" if login.enabled else LOGIN_MESSAGES["off"])
        page = (STATIC / "login.html").read_text().replace(
            "<!--MESSAGE-->", f'<p class="login-msg" role="alert">{html.escape(message)}</p>'
            if message else "")
        return Response(page, media_type="text/html; charset=utf-8", headers=LOGIN_HEADERS)

    @app.post("/login")
    async def login_submit(request: Request) -> Response:
        _same_origin(request)
        login = auth.LoginConfig.from_env()
        if not login.enabled:
            return RedirectResponse("/login?e=off", status_code=303)
        client = _client(request)
        if throttle.locked(client):
            return RedirectResponse("/login?e=locked", status_code=303)
        form = urllib.parse.parse_qs((await request.body())[:4096].decode("utf-8", "replace"))
        user = (form.get("username") or [""])[0].strip()
        password = (form.get("password") or [""])[0]
        if not auth.check_login(login, user, password):
            throttle.fail(client)
            log.warning("dashboard login failed from %s", client)
            return RedirectResponse(
                "/login?e=" + ("locked" if throttle.locked(client) else "bad"), status_code=303)
        throttle.succeed(client)
        value, max_age = auth.make_session(login)
        response = RedirectResponse("/", status_code=303)
        response.set_cookie(auth.COOKIE, value, max_age=max_age, httponly=True,
                            secure=login.secure, samesite="strict", path="/")
        log.info("dashboard login for %s from %s", user, client)
        return response

    @app.post("/logout")
    def logout(request: Request) -> Response:
        _same_origin(request)
        response = RedirectResponse("/login?e=out", status_code=303)
        response.delete_cookie(auth.COOKIE, path="/")
        return response

    @app.get("/session")
    def session(request: Request) -> Response:
        login = auth.LoginConfig.from_env()
        return JSONResponse({"login_enabled": login.enabled, "user": signed_in(request)},
                            headers={"Cache-Control": "no-store"})

    @app.get("/export.csv")
    def export_csv(request: Request, brand: str = "", stages: str = "",
                   authorization: str | None = Header(default=None)) -> Response:
        who = _authorise(authorization, request)
        from crm.build import BuildError, crm_db_path  # noqa: PLC0415 - stdlib-only
        from crm.export import build_audience  # noqa: PLC0415
        try:
            audience = build_audience(crm_db_path(), brand, stages)
        except (BuildError, ValueError) as exc:
            return Response(str(exc)[:300], status_code=400, media_type="text/plain")
        log.info("audience export by %s: %s %s, %d rows", who, audience.brand,
                 "+".join(audience.stages), audience.rows)
        return Response(audience.csv_text, media_type="text/csv; charset=utf-8", headers={
            "Content-Disposition": f'attachment; filename="{audience.filename}"',
            "Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"})

    @app.get("/ui/{asset}")
    def ui_asset(asset: str) -> Response:
        entry = ASSETS.get(asset)
        if entry is None:
            raise HTTPException(404, "not found")
        return Response((STATIC / entry[0]).read_bytes(), media_type=entry[1], headers=PAGE_HEADERS)

    @app.post("/agui/{agent}")
    async def run_agent(agent: str, run: RunAgentInput, request: Request,
                        authorization: str | None = Header(default=None)) -> StreamingResponse:
        _authorise(authorization, request)
        if agent not in registry:
            raise HTTPException(404, f"unknown agent; available: {', '.join(sorted(registry))}")
        encoder = EventEncoder(accept=request.headers.get("accept"))
        return StreamingResponse(stream(agent, run, encoder), media_type=encoder.get_content_type())

    async def stream(agent: str, run: RunAgentInput, encoder: EventEncoder) -> AsyncIterator[str]:
        ids = {"thread_id": run.thread_id, "run_id": run.run_id}
        yield encoder.encode(RunStartedEvent(type=EventType.RUN_STARTED, **ids))
        if run.resume:
            yield encoder.encode(RunErrorEvent(
                type=EventType.RUN_ERROR, code="read_only",
                message="this gateway is read-only (phase 0): there is nothing to resume or approve"))
            return
        agent_views = registry[agent]
        name, params = choose_view(run)
        view = agent_views.get(name)
        fallback = agent_views.get(views_mod.FALLBACK.get(agent, ""))
        if view is not None and view.free_text:
            view = None  # free-text views are reached by fallback only, never by keyword
        if view is None and fallback is not None and name not in ("", "help"):
            text = _last_user_text(run).strip()
            if text:
                view, name = fallback, fallback.name
                params = {"message": text, "history": chat_history(run)}
        if view is None:
            listing = "; ".join(f"{v.name}" + (f" ({', '.join(v.params)})" if v.params else "")
                                + f": {v.description}" for v in agent_views.values())
            state = {"agent": agent, "view": "help", "read_only": True,
                     "data": {"views": [{"name": v.name, "params": list(v.params),
                                         "description": v.description}
                                        for v in agent_views.values()]}}
            async for chunk in _respond(encoder, "help", state,
                                        f"Views for {agent}: {listing}.", ids):
                yield chunk
            return
        unknown = [] if view.free_text else sorted(set(params) - set(view.params))
        if unknown:
            yield encoder.encode(RunErrorEvent(type=EventType.RUN_ERROR, code="bad_params",
                                               message=f"unknown parameter(s): {', '.join(unknown)}"))
            return
        try:
            data, summary = await view.handler(params)
        except views_mod.ViewError as exc:
            yield encoder.encode(RunErrorEvent(type=EventType.RUN_ERROR, code="view_error",
                                               message=str(exc)[:300]))
            return
        except Exception as exc:  # noqa: BLE001 - never leak internals into the stream
            log.exception("view %s/%s failed", agent, name)
            yield encoder.encode(RunErrorEvent(type=EventType.RUN_ERROR, code="internal",
                                               message=f"{agent}/{name} failed ({type(exc).__name__})"))
            return
        state = {"agent": agent, "view": name, "read_only": True, "data": views_mod.redact(data)}
        async for chunk in _respond(encoder, name, state, summary, ids):
            yield chunk

    return app


async def _respond(encoder: EventEncoder, step: str, state: dict[str, Any], summary: str,
                   ids: dict[str, str]) -> AsyncIterator[str]:
    message_id = f"msg_{uuid.uuid4().hex[:12]}"
    yield encoder.encode(StepStartedEvent(type=EventType.STEP_STARTED, step_name=step))
    yield encoder.encode(StateSnapshotEvent(type=EventType.STATE_SNAPSHOT, snapshot=state))
    yield encoder.encode(TextMessageStartEvent(type=EventType.TEXT_MESSAGE_START,
                                               message_id=message_id, role="assistant"))
    yield encoder.encode(TextMessageContentEvent(type=EventType.TEXT_MESSAGE_CONTENT,
                                                 message_id=message_id, delta=summary))
    yield encoder.encode(TextMessageEndEvent(type=EventType.TEXT_MESSAGE_END, message_id=message_id))
    yield encoder.encode(StepFinishedEvent(type=EventType.STEP_FINISHED, step_name=step))
    yield encoder.encode(RunFinishedEvent(type=EventType.RUN_FINISHED, **ids))
