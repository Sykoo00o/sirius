"""The gateway speaks AG-UI, reads only, and fails closed. No network: finance is a mock transport."""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

REPO = Path(__file__).resolve().parents[2]
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

from agui_gateway import views  # noqa: E402
from agui_gateway.config import GatewaySettings  # noqa: E402
from agui_gateway.server import create_app  # noqa: E402

TOKEN = "test-gateway-token"
AUTH = {"Authorization": f"Bearer {TOKEN}", "Accept": "text/event-stream"}


@pytest.fixture(autouse=True)
def env(monkeypatch, tmp_path):
    for key in list(os.environ):
        if key.startswith(("MARKETING_", "META_", "AGUI_")):
            monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("AGUI_GATEWAY_TOKEN", TOKEN)
    monkeypatch.setenv("MARKETING_DB_PATH", str(tmp_path / "marketing.sqlite3"))
    monkeypatch.setenv("FUNNEL_BILLING_DB_PATH", str(tmp_path / "absent.sqlite3"))
    monkeypatch.setenv("FUNNEL_METRICS_CSV", str(tmp_path / "operator_sheet.csv"))


class Finance:
    """A fake finance agent that records every request it sees."""

    def __init__(self, health=None, status=200, chat_status=200, reply="Two transactions are pending."):
        self.requests: list[httpx.Request] = []
        self.health = health or {"ok": True, "db": True, "dry_run": True, "issuer_configured": False,
                                 "llm": {"configured": True, "providers": ["openrouter"]}}
        self.status = status
        self.chat_status = chat_status
        self.reply = reply

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if request.url.path == "/health":
            return httpx.Response(self.status, json=self.health)
        if request.url.path == "/spend/envelope":
            return httpx.Response(200, json={"allowed": True, "reason": "", "remaining_minor": 4200,
                                             "agent_handle": request.url.params["agent_handle"]})
        if request.method == "POST" and request.url.path == "/chat/ask":
            return httpx.Response(self.chat_status,
                                  json={"ok": True, "reply": self.reply, "read_only": True})
        return httpx.Response(404, json={"detail": "nope"})


def client(finance: Finance | None = None) -> TestClient:
    transport = httpx.MockTransport(finance or Finance())
    return TestClient(create_app(GatewaySettings.from_env(), finance_transport=transport))


def run_body(text: str = "", **extra):
    body = {"threadId": "t1", "runId": "r1", "state": {}, "messages": [], "tools": [],
            "context": [], "forwardedProps": {}}
    if text:
        body["messages"] = [{"id": "m1", "role": "user", "content": text}]
    body.update(extra)
    return body


def events(response) -> list[dict]:
    assert response.status_code == 200, response.text
    assert response.headers["content-type"].startswith("text/event-stream")
    return [json.loads(line[6:]) for line in response.text.splitlines() if line.startswith("data: ")]


def types(evts):
    return [e["type"] for e in evts]


HAPPY = ["RUN_STARTED", "STEP_STARTED", "STATE_SNAPSHOT", "TEXT_MESSAGE_START",
         "TEXT_MESSAGE_CONTENT", "TEXT_MESSAGE_END", "STEP_FINISHED", "RUN_FINISHED"]


# ---- auth: fail closed ------------------------------------------------------

def test_no_token_configured_serves_nothing(monkeypatch):
    monkeypatch.delenv("AGUI_GATEWAY_TOKEN")
    r = client().post("/agui/marketing", json=run_body("status"), headers=AUTH)
    assert r.status_code == 503


@pytest.mark.parametrize("header", [None, "Bearer wrong", f"Basic {TOKEN}", TOKEN])
def test_wrong_or_missing_token_is_401(header):
    headers = {"Accept": "text/event-stream", **({"Authorization": header} if header else {})}
    assert client().post("/agui/marketing", json=run_body("status"), headers=headers).status_code == 401


def test_healthz_is_open_and_says_nothing():
    assert client().get("/healthz").json() == {"ok": True, "phase": 0, "read_only": True}


def test_unknown_agent_is_404():
    assert client().post("/agui/stripe", json=run_body("x"), headers=AUTH).status_code == 404


def test_only_these_routes_exist():
    routes = {(r.path, tuple(sorted(r.methods))) for r in create_app().routes if hasattr(r, "methods")}
    assert routes == {("/healthz", ("GET",)), ("/agui/{agent}", ("POST",)), ("/", ("GET",)),
                      ("/ui/{asset}", ("GET",)), ("/login", ("GET",)), ("/login", ("POST",)),
                      ("/logout", ("POST",)), ("/session", ("GET",)), ("/export.csv", ("GET",))}


# ---- dashboard page ---------------------------------------------------------

def test_dashboard_page_is_static_and_locked_down():
    r = client().get("/")
    assert r.status_code == 200 and r.headers["content-type"].startswith("text/html")
    csp = r.headers["content-security-policy"]
    assert "script-src 'self'" in csp and "frame-ancestors 'none'" in csp and "unsafe" not in csp
    assert r.headers["x-frame-options"] == "DENY" and r.headers["cache-control"] == "no-store"
    assert "<script src=\"/ui/app.js\"" in r.text
    assert "<script>" not in r.text and "http" not in r.text.split("<body>")[1], "no inline or remote code"


def test_dashboard_holds_no_data_or_token(monkeypatch):
    monkeypatch.setenv("META_ACCESS_TOKEN", "meta-secret-value")
    page = client().get("/").text + client().get("/ui/app.js").text
    assert TOKEN not in page and "meta-secret-value" not in page


@pytest.mark.parametrize("asset, kind", [("app.js", "text/javascript"), ("style.css", "text/css")])
def test_assets_are_served_with_types(asset, kind):
    r = client().get(f"/ui/{asset}")
    assert r.status_code == 200 and r.headers["content-type"].startswith(kind)
    assert r.headers["x-content-type-options"] == "nosniff"


@pytest.mark.parametrize("asset", ["index.html", "..%2Fserver.py", "../config.py", "app.js.map", ""])
def test_only_listed_assets_are_reachable(asset):
    assert client().get(f"/ui/{asset}").status_code == 404


def test_client_script_never_writes_html():
    js = (REPO / "agui_gateway" / "static" / "app.js").read_text()
    for sink in ("innerHTML", "outerHTML", "insertAdjacentHTML", "document.write", "eval(", "localStorage"):
        assert sink not in js, sink


# ---- AG-UI shape ------------------------------------------------------------

def test_marketing_status_streams_the_standard_run_shape():
    evts = events(client().post("/agui/marketing", json=run_body("status"), headers=AUTH))
    assert types(evts) == HAPPY
    assert evts[0]["threadId"] == "t1" and evts[0]["runId"] == "r1"
    snap = evts[2]["snapshot"]
    assert snap["agent"] == "marketing" and snap["view"] == "status" and snap["read_only"] is True
    assert snap["data"]["dry_run"] is True and snap["data"]["can_publish"] is False
    assert "nothing armed" in evts[4]["delta"]
    assert evts[3]["messageId"] == evts[4]["messageId"] == evts[5]["messageId"]


def test_forwarded_props_select_the_view_for_a_dashboard_button():
    body = run_body(forwardedProps={"view": "attribution",
                                    "params": {"since": "today", "until": "today"}})
    evts = events(client().post("/agui/marketing", json=body, headers=AUTH))
    assert types(evts) == HAPPY and evts[2]["snapshot"]["view"] == "attribution"
    assert "unavailable" in evts[4]["delta"], "no funnel DB in this test"


def test_help_lists_views_and_is_not_an_error():
    for agent, text in (("finance", "help"), ("finance", ""), ("marketing", "hello")):
        evts = events(client().post(f"/agui/{agent}", json=run_body(text), headers=AUTH))
        assert types(evts) == HAPPY and evts[2]["snapshot"]["view"] == "help", (agent, text)
    evts = events(client().post("/agui/finance", json=run_body("help"), headers=AUTH))
    assert [v["name"] for v in evts[2]["snapshot"]["data"]["views"]] == ["health", "envelope", "chat"]


def test_bad_params_end_in_run_error():
    for text in ("funnel_health day=tomorrowish", "attribution campaign=x"):
        evts = events(client().post("/agui/marketing", json=run_body(text), headers=AUTH))
        assert types(evts) == ["RUN_STARTED", "RUN_ERROR"], text


def test_funnel_health_without_data_is_unavailable_not_halt():
    evts = events(client().post("/agui/marketing", json=run_body("funnel_health day=today"),
                                headers=AUTH))
    data = evts[2]["snapshot"]["data"]
    assert data["available"] is False and data["halt_scaling"] is False
    assert not (Path(os.environ["FUNNEL_METRICS_CSV"])).exists(), "operator sheet never written"


# ---- read-only guarantees ---------------------------------------------------

def test_resume_is_refused_because_nothing_can_be_approved_here():
    body = run_body("status", resume=[{"interruptId": "i1", "status": "resolved",
                                       "payload": {"approve": True}}])
    evts = events(client().post("/agui/marketing", json=body, headers=AUTH))
    assert types(evts) == ["RUN_STARTED", "RUN_ERROR"] and evts[1]["code"] == "read_only"


def test_client_tools_and_state_are_ignored():
    body = run_body("status", tools=[{"name": "approve_spend", "description": "x",
                                      "parameters": {"type": "object"}}],
                    state={"dry_run": False, "can_publish": True})
    evts = events(client().post("/agui/marketing", json=body, headers=AUTH))
    assert "TOOL_CALL_START" not in types(evts)
    assert evts[2]["snapshot"]["data"]["dry_run"] is True, "client state is not an authority"


def test_finance_views_are_read_with_get_only():
    finance = Finance()
    c = client(finance)
    events(c.post("/agui/finance", json=run_body("health"), headers=AUTH))
    events(c.post("/agui/finance", json=run_body("envelope agent_handle=worker:funnel"),
                  headers=AUTH))
    assert [(r.method, r.url.path) for r in finance.requests] == [
        ("GET", "/health"), ("GET", "/spend/envelope")]
    assert finance.requests[1].url.params["ask_issuer"] == "false"


def test_envelope_handle_must_be_allowlisted():
    finance = Finance()
    evts = events(client(finance).post("/agui/finance", json=run_body("envelope agent_handle=root"),
                                       headers=AUTH))
    assert types(evts) == ["RUN_STARTED", "RUN_ERROR"] and finance.requests == []


def test_finance_down_is_a_run_error_with_a_safe_message():
    evts = events(client(Finance(status=500)).post("/agui/finance", json=run_body("health"),
                                                   headers=AUTH))
    assert types(evts) == ["RUN_STARTED", "RUN_ERROR"] and "HTTP 500" in evts[1]["message"]


def test_secrets_never_reach_the_stream(monkeypatch):
    monkeypatch.setenv("META_ACCESS_TOKEN", "meta-secret-value")
    finance = Finance(health={"ok": True, "dry_run": True, "api_key": "sk_live_should_vanish",
                              "llm": {"configured": True, "authorization": "Bearer x"}})
    c = client(finance)
    text = (c.post("/agui/marketing", json=run_body("status"), headers=AUTH).text
            + c.post("/agui/finance", json=run_body("health"), headers=AUTH).text)
    for secret in ("meta-secret-value", "sk_live_should_vanish", "Bearer x", TOKEN):
        assert secret not in text


def test_redact_is_recursive():
    assert views.redact({"a": 1, "Secret": 2, "x": [{"api_key": 3, "b": 4}]}) == {"a": 1, "x": [{"b": 4}]}


def test_gateway_source_has_no_write_paths():
    """Outbound calls are GET, except one POST to the read-only chat path; no approval,
    spend-gate or switch name appears at all."""
    import re
    src = "".join(p.read_text() for p in (REPO / "agui_gateway").glob("*.py"))
    calls = re.findall(r"\b(?:client|httpx)\.(post|put|patch|delete|request|stream)\(([^,)]*)", src)
    assert calls == [("post", "CHAT_PATH")], calls
    assert 'CHAT_PATH = "/chat/ask"' in src
    for needle in ("/approvals", "/spend/gate", "SUPERVISOR_ENABLED", "FUNNEL_CHARGES_ENABLED",
                   "engine.dry_run"):
        assert needle not in src, needle


# ---- finance chat (read-only, via the finance agent's POST /chat/ask) -------

CHAT_TOKEN = "test-finance-chat-token"


def conversation(*turns):
    return [{"id": f"m{i}", "role": role, "content": text} for i, (role, text) in enumerate(turns)]


def test_free_text_goes_to_finance_chat_with_history(monkeypatch):
    monkeypatch.setenv("AGUI_FINANCE_CHAT_TOKEN", CHAT_TOKEN)
    finance = Finance(reply="Two transactions are pending: Ahrefs and Upwork.")
    body = run_body(messages=conversation(("user", "what's my net?"), ("assistant", "$4,210."),
                                          ("user", "and what is waiting for me?")))
    evts = events(client(finance).post("/agui/finance", json=body, headers=AUTH))
    assert types(evts) == HAPPY
    assert evts[2]["snapshot"] == {"agent": "finance", "view": "chat", "read_only": True,
                                   "data": {"read_only": True}}
    assert evts[4]["delta"] == "Two transactions are pending: Ahrefs and Upwork."
    (request,) = finance.requests
    assert (request.method, request.url.path) == ("POST", "/chat/ask")
    assert request.headers["authorization"] == f"Bearer {CHAT_TOKEN}"
    sent = json.loads(request.content)
    assert sent["message"] == "and what is waiting for me?"
    assert sent["history"] == [{"role": "user", "content": "what's my net?"},
                               {"role": "assistant", "content": "$4,210."}]


def test_chat_is_off_without_its_token():
    finance = Finance()
    evts = events(client(finance).post("/agui/finance", json=run_body("how are the books?"),
                                       headers=AUTH))
    assert types(evts) == ["RUN_STARTED", "RUN_ERROR"] and "AGUI_FINANCE_CHAT_TOKEN" in evts[1]["message"]
    assert finance.requests == []


@pytest.mark.parametrize("status", [401, 503])
def test_chat_refused_by_finance_is_a_run_error(monkeypatch, status):
    monkeypatch.setenv("AGUI_FINANCE_CHAT_TOKEN", CHAT_TOKEN)
    evts = events(client(Finance(chat_status=status)).post(
        "/agui/finance", json=run_body("how are the books?"), headers=AUTH))
    assert types(evts) == ["RUN_STARTED", "RUN_ERROR"] and f"HTTP {status}" in evts[1]["message"]


def test_chat_cannot_be_reached_by_keyword_or_forwarded_props(monkeypatch):
    """`chat` is free text only; a crafted view name or params cannot smuggle a message shape."""
    monkeypatch.setenv("AGUI_FINANCE_CHAT_TOKEN", CHAT_TOKEN)
    finance = Finance()
    body = run_body(forwardedProps={"view": "chat", "params": {"message": "x"}})
    evts = events(client(finance).post("/agui/finance", json=body, headers=AUTH))
    assert evts[2]["snapshot"]["view"] == "help" and finance.requests == []


def test_chat_token_never_reaches_the_stream(monkeypatch):
    monkeypatch.setenv("AGUI_FINANCE_CHAT_TOKEN", CHAT_TOKEN)
    text = client().post("/agui/finance", json=run_body("hi there"), headers=AUTH).text
    assert CHAT_TOKEN not in text and TOKEN not in text


def test_marketing_has_no_chat_fallback():
    evts = events(client().post("/agui/marketing", json=run_body("tell me a secret"), headers=AUTH))
    assert evts[2]["snapshot"]["view"] == "help"


# ---- crm (read-only over crm.sqlite3 and the funnels' own files) --------------

@pytest.fixture
def crm_env(monkeypatch, tmp_path):
    """A built CRM for kegeldoc with one trialing customer, wired through CRM_* env."""
    from crm.build import build
    from crm.tests.test_build import T0, T1, T2, Funnel

    (tmp_path / "kd").mkdir()
    funnel = Funnel(tmp_path / "kd")
    funnel.response("v1", T0, email="ana@x.io")
    funnel.event("v1", T1, "checkout_viewed")
    funnel.event("v1", T2, "trial_paid", amount=299, detail={"via": "checkout"})
    funnel.subscription("v1", "trialing", email="ana@x.io")
    out = tmp_path / "crm.sqlite3"
    build("kegeldoc", funnel.responses, funnel.billing, out, now=T2)
    monkeypatch.setenv("CRM_DB_PATH", str(out))
    monkeypatch.setenv("CRM_KEGELDOC_RESPONSES_DB", str(funnel.responses))
    monkeypatch.setenv("CRM_KEGELDOC_BILLING_DB", str(funnel.billing))
    return funnel, out


def test_crm_help_lists_its_views():
    evts = events(client().post("/agui/crm", json=run_body("help"), headers=AUTH))
    assert [v["name"] for v in evts[2]["snapshot"]["data"]["views"]] == \
        ["contacts", "contact", "stages", "audience"]


def test_crm_contacts_view(crm_env):
    evts = events(client().post("/agui/crm", json=run_body("contacts brand=kegeldoc stage=trialing"),
                                headers=AUTH))
    assert types(evts) == HAPPY
    data = evts[2]["snapshot"]["data"]
    assert data["count"] == 1 and data["contacts"][0]["email"] == "ana@x.io"
    assert evts[4]["delta"] == "1 contact(s) (kegeldoc trialing), most recent stage change first."


def test_crm_contact_view_has_timeline(crm_env):
    body = run_body(forwardedProps={"view": "contact", "params": {"email": "ana@x.io"}})
    evts = events(client().post("/agui/crm", json=body, headers=AUTH))
    assert types(evts) == HAPPY
    data = evts[2]["snapshot"]["data"]
    # Same timestamp: ties sort by source, so the CRM's stage change precedes Stripe's row.
    assert [(i["source"], i["kind"]) for i in data["items"]][-2:] == \
        [("crm", "stage_changed"), ("stripe", "trial_paid")]
    assert data["contact"]["lifecycle_stage"] == "trialing"
    assert evts[4]["delta"].startswith("ana@x.io (kegeldoc): trialing since 2026-12-01")


def test_crm_stages_view(crm_env):
    evts = events(client().post("/agui/crm", json=run_body("stages since=2026-11-01"),
                                headers=AUTH))
    data = evts[2]["snapshot"]["data"]
    assert data["contacts"] == {"kegeldoc": {"total": 1, "by_stage": {"trialing": 1}}}
    assert "1 stage move(s) since 2026-11-01" in evts[4]["delta"]


@pytest.mark.parametrize("text, message", [
    ("contacts brand=acme", "brand must be one of"),
    ("contacts limit=0", "limit must be"),
    ("contact", "give email="),
    ("contact email=nobody@x.io", "no contact for nobody@x.io"),
    ("stages since=soonish", "since must be"),
])
def test_crm_bad_input_is_a_safe_run_error(crm_env, text, message):
    evts = events(client().post("/agui/crm", json=run_body(text), headers=AUTH))
    assert types(evts) == ["RUN_STARTED", "RUN_ERROR"]
    assert evts[1]["code"] == "view_error" and message in evts[1]["message"]


def test_crm_without_a_built_db_says_how_to_build(monkeypatch, tmp_path):
    monkeypatch.setenv("CRM_DB_PATH", str(tmp_path / "none.sqlite3"))
    evts = events(client().post("/agui/crm", json=run_body("contacts"), headers=AUTH))
    assert types(evts) == ["RUN_STARTED", "RUN_ERROR"]
    assert "python -m crm.build" in evts[1]["message"]
    assert not (tmp_path / "none.sqlite3").exists()


def test_crm_views_write_nothing(crm_env):
    funnel, out = crm_env
    import sqlite3
    with sqlite3.connect(out) as c:
        c.execute("pragma wal_checkpoint(truncate)")
    paths = (funnel.responses, funnel.billing, out)
    before = [p.read_bytes() for p in paths]
    c = client()
    for text in ("contacts", "contact email=ana@x.io", "stages"):
        assert types(events(c.post("/agui/crm", json=run_body(text), headers=AUTH))) == HAPPY
    assert [p.read_bytes() for p in paths] == before
