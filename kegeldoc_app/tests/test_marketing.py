"""Marketing email on Loops: opt-in consent, unsubscribe, contact sync, webhooks, campaign events.

Guards the promises the privacy page and the plan make: the box starts unticked, only a tick
records consent, an unsubscribe always wins until the person ticks again, only the address goes
to the provider, a dry run makes no HTTP call, and no marketing message ships without the
one-click unsubscribe or from the receipts address.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import time
import re
import sqlite3
import sys
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

FUNNEL_ROOT = Path(__file__).resolve().parents[1]
if str(FUNNEL_ROOT) not in sys.path:
    sys.path.insert(0, str(FUNNEL_ROOT))

from conftest import ANSWERS, get, post                          # noqa: E402

SECRET = "unsub-test-secret"
WEBHOOK_SECRET = "whsec_" + base64.b64encode(b"loops-webhook-key").decode()


@pytest.fixture()
def mkt_client(tmp_path, monkeypatch, request):
    monkeypatch.setenv("KD_UNSUB_SECRET", SECRET)
    monkeypatch.setenv("KD_OPS_TOKEN", "ops-test-token")
    monkeypatch.setenv("KD_MARKETING_ENABLED", "false")
    monkeypatch.setenv("KD_LOOPS_WEBHOOK_SECRET", WEBHOOK_SECRET)
    return request.getfixturevalue("client")


def _to_email_step(client):
    client.get("/")
    for index, pairs in enumerate(ANSWERS):
        post(client, f"/onboarding/{index}", pairs)


# ---- consent capture -------------------------------------------------------------------

def test_checkbox_renders_unticked(mkt_client):
    _to_email_step(mkt_client)
    page = get(mkt_client, "/email")
    assert page.status_code == 200
    box = re.search(r'<input type="checkbox" id="marketing_opt_in"[^>]*>', page.text)
    assert box and "checked" not in box.group(0)
    assert mkt_client.main.marketing.CONSENT_TEXT in page.text


def test_unticked_submit_records_nothing(mkt_client):
    _to_email_step(mkt_client)
    response = post(mkt_client, "/email", [("email", "quiet@example.com")])
    assert response.status_code == 303
    assert mkt_client.main.consent.get("quiet@example.com") is None


def test_ticked_submit_records_timestamped_consent(mkt_client):
    _to_email_step(mkt_client)
    response = mkt_client.request(
        "POST", "/email", data={"email": "Keen@Example.com", "marketing_opt_in": "yes"},
        headers={"cf-connecting-ip": "203.0.113.9"}, follow_redirects=False)
    assert response.status_code == 303
    store = mkt_client.main.consent
    row = store.get("keen@example.com")
    assert row["opted_in"] == 1 and row["consent_at"] and not row["unsubscribed_at"]
    assert row["consent_text"] == mkt_client.main.marketing.CONSENT_TEXT
    assert row["source"] == "email_step" and row["ip"] == "203.0.113.9"
    assert [event["event"] for event in store.events("keen@example.com")] == ["opt_in"]


def test_invalid_email_keeps_tick_and_records_nothing(mkt_client):
    _to_email_step(mkt_client)
    response = post(mkt_client, "/email", [("email", "nope"), ("marketing_opt_in", "yes")])
    assert response.status_code == 422
    assert re.search(r'id="marketing_opt_in"[^>]*checked', response.text)
    assert mkt_client.main.consent.counts()["subscribed"] == 0


def test_transactional_mail_ignores_consent(mkt_client):
    """The mailer module must not know marketing exists."""
    source = (FUNNEL_ROOT / "mailer.py").read_text() + (FUNNEL_ROOT / "billing.py").read_text()
    assert "marketing" not in source and "consent" not in source.lower().replace(
        "disclosure", "")


# ---- notice vs box, by country ------------------------------------------------------------

def _submit(client, email, country=None, tick=False):
    data = {"email": email}
    if tick:
        data["marketing_opt_in"] = "yes"
    headers = {"cf-ipcountry": country} if country else {}
    return client.request("POST", "/email", data=data, headers=headers, follow_redirects=False)


@pytest.mark.parametrize("country,box", [("US", False), ("NG", False), ("AU", False),
                                         ("DE", True), ("GB", True), ("CA", True),
                                         ("CH", True), ("NO", True), ("", True),
                                         ("XX", True), ("T1", True), ("us", False)])
def test_needs_checkbox(mkt_client, country, box):
    assert mkt_client.main.marketing.needs_checkbox(country) is box


@pytest.mark.parametrize("country", ["US", "NG"])
def test_notice_countries_see_notice_and_submitting_consents(mkt_client, country):
    _to_email_step(mkt_client)
    m = mkt_client.main.marketing
    page = mkt_client.request("GET", "/email", headers={"cf-ipcountry": country})
    assert m.NOTICE_TEXT in page.text and 'id="marketing_opt_in"' not in page.text
    assert _submit(mkt_client, "notice@example.com", country).status_code == 303
    row = mkt_client.main.consent.get("notice@example.com")
    assert row["opted_in"] == 1 and row["basis"] == "notice" and row["country"] == country
    assert row["consent_text"] == m.NOTICE_TEXT
    event = mkt_client.main.consent.events("notice@example.com")[-1]
    assert (event["basis"], event["country"]) == ("notice", country)


@pytest.mark.parametrize("country", ["DE", "GB", "CA", ""])
def test_box_countries_see_box_and_unticked_records_nothing(mkt_client, country):
    _to_email_step(mkt_client)
    m = mkt_client.main.marketing
    headers = {"cf-ipcountry": country} if country else {}
    page = mkt_client.request("GET", "/email", headers=headers)
    assert 'id="marketing_opt_in"' in page.text and m.NOTICE_TEXT not in page.text
    _submit(mkt_client, "boxed@example.com", country)
    assert mkt_client.main.consent.get("boxed@example.com") is None
    _submit(mkt_client, "boxed@example.com", country, tick=True)
    row = mkt_client.main.consent.get("boxed@example.com")
    assert row["basis"] == "checkbox" and row["consent_text"] == m.CONSENT_TEXT


def test_notice_never_undoes_an_unsubscribe(mkt_client):
    _to_email_step(mkt_client)
    store = mkt_client.main.consent
    store.unsubscribe("left@example.com", source="link")
    _submit(mkt_client, "left@example.com", "US")
    assert not store.is_subscribed("left@example.com")
    assert [e["event"] for e in store.events("left@example.com")] == ["unsubscribe"]


def test_notice_does_not_overwrite_a_ticked_record(mkt_client):
    _to_email_step(mkt_client)
    store = mkt_client.main.consent
    _submit(mkt_client, "both@example.com", "DE", tick=True)
    _submit(mkt_client, "both@example.com", "US")
    assert store.get("both@example.com")["basis"] == "checkbox"


def test_old_table_gains_new_columns(tmp_path, mkt_client):
    db = tmp_path / "old.sqlite3"
    with sqlite3.connect(db) as conn:
        conn.execute("create table marketing_consent (email text primary key, "
                     "visitor_key text not null default '', opted_in integer not null default 0, "
                     "consent_text text not null default '', consent_at text not null default '', "
                     "source text not null default '', ip text not null default '', "
                     "user_agent text not null default '', unsubscribed_at text not null default '', "
                     "unsub_source text not null default '', updated_at text not null, "
                     "synced_at text not null default '', sync_state text not null default 'pending', "
                     "sync_detail text not null default '')")
        conn.execute("insert into marketing_consent (email, opted_in, updated_at) "
                     "values ('old@example.com', 1, '2026-12-02T00:00:00+00:00')")
    store = mkt_client.main.marketing.ConsentStore(db)
    assert store.get("old@example.com")["basis"] == ""
    store.record_opt_in(email="new@example.com", visitor_key="v", basis="notice", country="US")
    assert store.get("new@example.com")["country"] == "US"


# ---- unsubscribe ---------------------------------------------------------------------------

def test_token_round_trip_and_tamper(mkt_client):
    m = mkt_client.main.marketing
    token = m.unsubscribe_token("A@Example.com", SECRET)
    assert m.email_from_token(token, SECRET) == "a@example.com"
    assert m.email_from_token(token, "other-secret") is None
    head, _, tail = token.partition(".")
    forged = m._b64(b"b@example.com") + "." + tail
    assert m.email_from_token(forged, SECRET) is None
    assert m.email_from_token("garbage", SECRET) is None
    with pytest.raises(RuntimeError):
        m.unsubscribe_token("a@example.com", "")


def test_get_does_not_unsubscribe_post_does(mkt_client):
    main = mkt_client.main
    main.consent.record_opt_in(email="u@example.com", visitor_key="v1")
    token = main.marketing.unsubscribe_token("u@example.com", SECRET)
    page = get(mkt_client, f"/u/{token}")
    assert page.status_code == 200 and "u@example.com" in page.text
    assert main.consent.is_subscribed("u@example.com")
    done = mkt_client.request("POST", f"/u/{token}", follow_redirects=False)
    assert done.status_code == 200 and "unsubscribed" in done.text
    assert not main.consent.is_subscribed("u@example.com")
    assert main.consent.get("u@example.com")["unsub_source"] == "link"


def test_one_click_post(mkt_client):
    main = mkt_client.main
    main.consent.record_opt_in(email="o@example.com", visitor_key="v1")
    token = main.marketing.unsubscribe_token("o@example.com", SECRET)
    response = post(mkt_client, f"/u/{token}", [("List-Unsubscribe", "One-Click")])
    assert response.status_code == 200
    row = main.consent.get("o@example.com")
    assert row["unsubscribed_at"] and row["unsub_source"] == "one_click"


def test_bad_token_is_404(mkt_client):
    assert get(mkt_client, "/u/not.valid").status_code == 404
    assert mkt_client.request("POST", "/u/not.valid").status_code == 404


def test_unsubscribe_wins_until_ticked_again(mkt_client):
    _to_email_step(mkt_client)
    store = mkt_client.main.consent
    store.unsubscribe("back@example.com", source="link")
    post(mkt_client, "/email", [("email", "back@example.com")])          # unticked
    assert not store.is_subscribed("back@example.com")
    post(mkt_client, "/email", [("email", "back@example.com"), ("marketing_opt_in", "yes")])
    assert store.is_subscribed("back@example.com")
    assert [e["event"] for e in store.events("back@example.com")] == ["unsubscribe", "opt_in"]


# ---- Loops contact sync ------------------------------------------------------------------

class FakeTransport:
    def __init__(self, fail: dict[tuple[str, str], int] | None = None, error=None):
        self.calls: list[tuple[str, str, dict | None, dict]] = []
        self.fail = fail or {}
        self.error = error

    def __call__(self, method, path, body, headers):
        self.calls.append((method, path, body, headers))
        status = self.fail.get((method, path))
        if status:
            raise self.error(status, "nope")
        return {"success": True}


def _live(main, **overrides):
    return replace(main.settings, marketing_enabled=True, loops_api_key="k", **overrides)


def _loops(m, **kwargs):
    transport = FakeTransport(error=m.ProviderError, **kwargs)
    return m.LoopsClient("k", list_id="list_1", transport=transport), transport


def test_dry_run_makes_no_call_and_keeps_rows_pending(mkt_client):
    main = mkt_client.main
    main.consent.record_opt_in(email="a@example.com", visitor_key="v")
    report = main.marketing.sync_contacts(main.settings, main.consent)
    assert report.dry_run and "KD_MARKETING_ENABLED" in report.reason
    assert report.subscribed == ["a@example.com"]
    assert main.consent.get("a@example.com")["sync_state"] == "pending"


def test_live_sync_pushes_email_only_and_unsubscribes(mkt_client):
    main, m = mkt_client.main, mkt_client.main.marketing
    main.consent.record_opt_in(email="in@example.com", visitor_key="v1")
    main.consent.record_opt_in(email="out@example.com", visitor_key="v2")
    main.consent.unsubscribe("out@example.com", source="link")
    client, transport = _loops(m)
    report = m.sync_contacts(_live(main), main.consent, client)
    assert not report.dry_run and not report.errors
    assert ("PUT", "/v1/contacts/update",
            {"email": "in@example.com", "subscribed": True, "source": "kegeldoc_email_step",
             "mailingLists": {"list_1": True}}, {}) in transport.calls
    assert ("PUT", "/v1/contacts/update",
            {"email": "out@example.com", "subscribed": False}, {}) in transport.calls
    for _, _, body, _ in transport.calls:
        assert set(body) <= {"email", "subscribed", "source", "mailingLists"}
    assert main.consent.counts()["pending_sync"] == 0
    transport.calls.clear()
    m.sync_contacts(_live(main), main.consent, client)
    assert transport.calls == []


def test_failed_push_stays_retryable(mkt_client):
    main, m = mkt_client.main, mkt_client.main.marketing
    main.consent.record_opt_in(email="err@example.com", visitor_key="v")
    client, _ = _loops(m, fail={("PUT", "/v1/contacts/update"): 500})
    report = m.sync_contacts(_live(main), main.consent, client)
    assert report.errors and main.consent.get("err@example.com")["sync_state"] == "error"
    assert [r["email"] for r in main.consent.pending_sync()] == ["err@example.com"]


def test_ops_routes_need_token(mkt_client):
    for path in ("/ops/sync-contacts", "/ops/fire-campaigns"):
        assert mkt_client.request("POST", path).status_code == 403
        assert mkt_client.request("POST", path,
                                  headers={"x-ops-token": "wrong"}).status_code == 403
        ok = mkt_client.request("POST", path, headers={"x-ops-token": "ops-test-token"})
        assert ok.status_code == 200 and ok.json()["dry_run"] is True, path


def test_ops_route_refuses_without_configured_token(client):
    assert client.request("POST", "/ops/sync-contacts",
                          headers={"x-ops-token": ""}).status_code == 503


# ---- Loops webhooks ----------------------------------------------------------------------

def _signed(payload: dict, *, webhook_id="msg_1", secret=WEBHOOK_SECRET, stamp=None):
    body = json.dumps(payload).encode()
    stamp = str(int(time.time()) if stamp is None else stamp)
    key = base64.b64decode(secret[len("whsec_"):])
    sig = base64.b64encode(hmac.new(key, f"{webhook_id}.{stamp}.".encode() + body,
                                    hashlib.sha256).digest()).decode()
    return body, {"webhook-id": webhook_id, "webhook-timestamp": stamp,
                  "webhook-signature": f"v1,old v1,{sig}", "content-type": "application/json"}


def _post_webhook(client, body, headers):
    return client.request("POST", "/webhooks/loops", content=body, headers=headers)


def test_webhook_unsubscribe_is_recorded_and_not_pushed_back(mkt_client):
    main = mkt_client.main
    main.consent.record_opt_in(email="w@example.com", visitor_key="v")
    body, headers = _signed({"eventName": "email.unsubscribed",
                             "contactIdentity": {"email": "W@example.com", "id": "c1"}})
    response = _post_webhook(mkt_client, body, headers)
    assert response.status_code == 200 and response.json()["result"].startswith("unsubscribed")
    row = main.consent.get("w@example.com")
    assert row["unsubscribed_at"] and row["unsub_source"] == "loops:email.unsubscribed"
    assert row["sync_state"] == "synced"          # Loops already knows
    again = _post_webhook(mkt_client, body, headers)
    assert again.json()["result"] == "duplicate"


@pytest.mark.parametrize("event", ["email.hardBounced", "email.spamReported",
                                   "contact.unsubscribed"])
def test_bounce_and_complaint_unsubscribe(mkt_client, event):
    main = mkt_client.main
    main.consent.record_opt_in(email="b@example.com", visitor_key="v")
    body, headers = _signed({"eventName": event, "contactIdentity": {"email": "b@example.com"}},
                            webhook_id=f"msg_{event}")
    assert _post_webhook(mkt_client, body, headers).status_code == 200
    assert not main.consent.is_subscribed("b@example.com")


def test_webhook_resubscribe(mkt_client):
    main = mkt_client.main
    main.consent.unsubscribe("r@example.com", source="link")
    body, headers = _signed({"eventName": "email.resubscribed",
                             "contactIdentity": {"email": "r@example.com"}})
    assert _post_webhook(mkt_client, body, headers).status_code == 200
    assert main.consent.is_synced_subscriber("r@example.com")


def test_webhook_rejects_bad_signature_and_stale_timestamp(mkt_client):
    payload = {"eventName": "email.unsubscribed", "contactIdentity": {"email": "x@example.com"}}
    body, headers = _signed(payload, secret="whsec_" + base64.b64encode(b"other").decode())
    assert _post_webhook(mkt_client, body, headers).status_code == 401
    body, headers = _signed(payload, stamp=int(time.time()) - 3600)
    assert _post_webhook(mkt_client, body, headers).status_code == 401
    body, headers = _signed(payload)
    headers.pop("webhook-id")
    assert _post_webhook(mkt_client, body, headers).status_code == 401
    assert mkt_client.main.consent.get("x@example.com") is None


def test_webhook_without_secret_refuses(client):
    body, headers = _signed({"eventName": "email.unsubscribed"})
    assert _post_webhook(client, body, headers).status_code == 503


# ---- campaign events -------------------------------------------------------------------------

def _seed_checkout_view(db: Path, visitor: str, email: str, at: datetime) -> None:
    with sqlite3.connect(db) as conn:
        conn.execute(
            "insert into funnel_responses (visitor_key, occurred_at, status, offer_id, "
            "answers_json) values (?, ?, 'started', 'x', ?)",
            (visitor, at.isoformat(), json.dumps({"_email": [email], "goal": ["control"]})))
        conn.execute(
            "insert into funnel_responses (visitor_key, occurred_at, status, offer_id) "
            "values (?, ?, 'checkout_viewed', 'x')", (visitor, at.isoformat()))


def _subscribe_synced(main, email, visitor="v"):
    main.consent.record_opt_in(email=email, visitor_key=visitor)
    row = main.consent.get(email)
    main.consent.mark_synced(email, ok=True, detail="", seen_updated_at=row["updated_at"])


def test_first_abandoned_email_is_due_after_30_minutes(mkt_client):
    main, m = mkt_client.main, mkt_client.main.marketing
    s = main.settings
    now = datetime.now(timezone.utc).replace(microsecond=0)
    _seed_checkout_view(s.database_abspath, "va", "soon@example.com", now - timedelta(minutes=20))
    _seed_checkout_view(s.database_abspath, "vb", "due@example.com", now - timedelta(minutes=31))
    _subscribe_synced(main, "soon@example.com", "va")
    _subscribe_synced(main, "due@example.com", "vb")
    due = m.due_campaign_events(s, main.consent, price_line="$1 today", now=now)
    assert [(e.name, e.email) for e in due] == [("kd_abandoned_checkout_1h", "due@example.com")]


def test_abandoned_checkout_only_to_synced_subscribers(mkt_client):
    main, m = mkt_client.main, mkt_client.main.marketing
    s = main.settings
    now = datetime.now(timezone.utc).replace(microsecond=0)
    for visitor, address in (("va", "yes@example.com"), ("vb", "no@example.com"),
                             ("vc", "unsynced@example.com")):
        _seed_checkout_view(s.database_abspath, visitor, address, now - timedelta(hours=2))
    _subscribe_synced(main, "yes@example.com", "va")
    main.consent.record_opt_in(email="unsynced@example.com", visitor_key="vc")
    due = m.due_campaign_events(s, main.consent, price_line="$1 today", now=now)
    assert [(e.name, e.email) for e in due] == [("kd_abandoned_checkout_1h", "yes@example.com")]
    assert due[0].properties == {"resumeUrl": f"{s.public_url}/preview",
                                 "priceLine": "$1 today."}
    assert "control" not in json.dumps(due[0].properties)    # quiz answers never leave


def test_fire_dry_run_then_live_claims_and_dedupes(mkt_client):
    main, m = mkt_client.main, mkt_client.main.marketing
    now = datetime.now(timezone.utc)
    _seed_checkout_view(main.settings.database_abspath, "va", "yes@example.com",
                        now - timedelta(hours=2))
    _subscribe_synced(main, "yes@example.com", "va")
    dry = m.fire_campaign_events(_live(main), main.consent, price_line="P", now=now)
    assert dry.dry_run and "KD_CAMPAIGNS_ENABLED" in dry.reason and len(dry.fired) == 1
    client, transport = _loops(m)
    live = _live(main, campaigns_enabled=True)
    report = m.fire_campaign_events(live, main.consent, price_line="P", now=now, client=client)
    assert report.fired == ["kd_abandoned_checkout_1h -> yes@example.com"]
    method, path, body, headers = transport.calls[0]
    assert (method, path, body["eventName"]) == ("POST", "/v1/events/send",
                                                 "kd_abandoned_checkout_1h")
    assert headers["Idempotency-Key"] == "kd_abandoned_checkout_1h:yes@example.com"
    transport.calls.clear()
    m.fire_campaign_events(live, main.consent, price_line="P", now=now, client=client)
    assert transport.calls == []


def test_failed_event_is_released_for_retry(mkt_client):
    main, m = mkt_client.main, mkt_client.main.marketing
    now = datetime.now(timezone.utc)
    _seed_checkout_view(main.settings.database_abspath, "va", "yes@example.com",
                        now - timedelta(hours=2))
    _subscribe_synced(main, "yes@example.com", "va")
    client, _ = _loops(m, fail={("POST", "/v1/events/send"): 500})
    live = _live(main, campaigns_enabled=True)
    report = m.fire_campaign_events(live, main.consent, price_line="P", now=now, client=client)
    assert report.errors and not report.fired
    assert not main.consent.already_sent("yes@example.com", "abandoned_checkout", "1h")


def test_buyers_get_no_abandoned_checkout(mkt_client):
    main, m = mkt_client.main, mkt_client.main.marketing
    now = datetime.now(timezone.utc)
    _seed_checkout_view(main.settings.database_abspath, "vp", "paid@example.com",
                        now - timedelta(hours=2))
    _subscribe_synced(main, "paid@example.com", "vp")
    main.billing_store.upsert_subscription(visitor_key="vp", status="trialing",
                                           email="paid@example.com")
    assert m.due_campaign_events(main.settings, main.consent, price_line="P", now=now) == []


def test_winback_after_cancellation_only(mkt_client):
    main, m = mkt_client.main, mkt_client.main.marketing
    now = datetime.now(timezone.utc)
    ended = (now - timedelta(days=15)).replace(microsecond=0).isoformat()
    main.billing_store.upsert_subscription(visitor_key="w1", status="canceled",
                                           email="gone@example.com", current_period_end=ended)
    main.billing_store.upsert_subscription(visitor_key="w2", status="canceled",
                                           email="stay@example.com", current_period_end=ended)
    main.billing_store.upsert_subscription(visitor_key="w3", status="active",
                                           email="stay@example.com")
    for address in ("gone@example.com", "stay@example.com"):
        _subscribe_synced(main, address)
    due = m.due_campaign_events(main.settings, main.consent, price_line="P", now=now)
    assert [(e.name, e.email) for e in due] == [("kd_winback_14d", "gone@example.com")]


def test_campaign_drafts_pass_claims_guardrail(mkt_client):
    drafts = (FUNNEL_ROOT / "docs" / "EMAIL_CAMPAIGN_DRAFTS.md").read_text()
    bodies = "\n".join(re.findall(r"```\n(.*?)```", drafts, flags=re.DOTALL))
    assert bodies.count("Hi there") == 4
    assert not mkt_client.main.claims.violations(bodies)


def test_privacy_page_states_opt_in(mkt_client):
    page = get(mkt_client, "/policy/privacy")
    assert "only if you tick the box" in page.text and "Switzerland and Canada" in page.text
