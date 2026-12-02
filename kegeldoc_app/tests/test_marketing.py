"""Marketing email: opt-in consent, unsubscribe, audience sync, campaign drafts.

Guards the promises the privacy page and the plan make: the box starts unticked, only a tick
records consent, an unsubscribe always wins until the person ticks again, only the address goes
to the provider, a dry run makes no HTTP call, and no marketing message ships without the
one-click unsubscribe or from the receipts address.
"""

from __future__ import annotations

import json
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


@pytest.fixture()
def mkt_client(tmp_path, monkeypatch, request):
    monkeypatch.setenv("KD_UNSUB_SECRET", SECRET)
    monkeypatch.setenv("KD_OPS_TOKEN", "ops-test-token")
    monkeypatch.setenv("KD_MARKETING_ENABLED", "false")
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


# ---- audience sync -----------------------------------------------------------------------

class FakeTransport:
    def __init__(self, fail: dict[tuple[str, str], int] | None = None):
        self.calls: list[tuple[str, str, dict | None]] = []
        self.fail = fail or {}

    def __call__(self, method, path, body):
        self.calls.append((method, path, body))
        status = self.fail.get((method, path))
        if status:
            raise self.error(status, "nope")
        return {"id": "c_1"}


def _settings(main, **overrides):
    return replace(main.settings, **overrides)


def test_dry_run_makes_no_call_and_keeps_rows_pending(mkt_client):
    main = mkt_client.main
    main.consent.record_opt_in(email="a@example.com", visitor_key="v")
    report = main.marketing.sync_audience(main.settings, main.consent)
    assert report.dry_run and "KD_MARKETING_ENABLED" in report.reason
    assert report.subscribed == ["a@example.com"]
    assert main.consent.get("a@example.com")["sync_state"] == "pending"


def test_live_sync_pushes_email_only_and_unsubscribes(mkt_client):
    main, m = mkt_client.main, mkt_client.main.marketing
    main.consent.record_opt_in(email="in@example.com", visitor_key="v1")
    main.consent.record_opt_in(email="out@example.com", visitor_key="v2")
    main.consent.unsubscribe("out@example.com", source="link")
    transport = FakeTransport()
    transport.error = m.ProviderError
    client = m.ResendAudience("key", "aud_1", transport=transport)
    live = _settings(main, marketing_enabled=True, resend_api_key="k", resend_audience_id="aud_1")
    report = m.sync_audience(live, main.consent, client)
    assert not report.dry_run and not report.errors
    assert ("POST", "/audiences/aud_1/contacts",
            {"email": "in@example.com", "unsubscribed": False}) in transport.calls
    assert ("PATCH", "/audiences/aud_1/contacts/out%40example.com",
            {"unsubscribed": True}) in transport.calls
    for _, _, body in transport.calls:
        assert set(body) <= {"email", "unsubscribed"}          # never any quiz data
    assert main.consent.counts()["pending_sync"] == 0
    # Nothing changed since, so a second run pushes nothing.
    transport.calls.clear()
    m.sync_audience(live, main.consent, client)
    assert transport.calls == []


def test_existing_contact_is_flipped_back_on(mkt_client):
    main, m = mkt_client.main, mkt_client.main.marketing
    main.consent.record_opt_in(email="again@example.com", visitor_key="v")
    transport = FakeTransport(fail={("POST", "/audiences/aud_1/contacts"): 409})
    transport.error = m.ProviderError
    live = _settings(main, marketing_enabled=True, resend_api_key="k", resend_audience_id="aud_1")
    m.sync_audience(live, main.consent, m.ResendAudience("k", "aud_1", transport=transport))
    assert transport.calls[-1] == ("PATCH", "/audiences/aud_1/contacts/again%40example.com",
                                   {"unsubscribed": False})


def test_failed_push_stays_retryable(mkt_client):
    main, m = mkt_client.main, mkt_client.main.marketing
    main.consent.record_opt_in(email="err@example.com", visitor_key="v")
    transport = FakeTransport(fail={("POST", "/audiences/aud_1/contacts"): 500})
    transport.error = m.ProviderError
    live = _settings(main, marketing_enabled=True, resend_api_key="k", resend_audience_id="aud_1")
    report = m.sync_audience(live, main.consent, m.ResendAudience("k", "aud_1", transport=transport))
    assert report.errors and main.consent.get("err@example.com")["sync_state"] == "error"
    assert [r["email"] for r in main.consent.pending_sync()] == ["err@example.com"]


def test_ops_route_needs_token(mkt_client):
    assert mkt_client.request("POST", "/ops/sync-audience").status_code == 403
    bad = mkt_client.request("POST", "/ops/sync-audience", headers={"x-ops-token": "wrong"})
    assert bad.status_code == 403
    ok = mkt_client.request("POST", "/ops/sync-audience",
                            headers={"x-ops-token": "ops-test-token"})
    assert ok.status_code == 200 and ok.json()["dry_run"] is True


def test_ops_route_refuses_without_configured_token(client):
    assert client.request("POST", "/ops/sync-audience",
                          headers={"x-ops-token": ""}).status_code == 503


# ---- campaigns -----------------------------------------------------------------------------

def _mkt_settings(main):
    return _settings(main, marketing_from="hello@news.kegeldoc.fit",
                     email_from="billing@kegeldoc.fit", unsub_secret=SECRET,
                     public_url="https://kegeldoc.fit")


def test_campaign_emails_carry_one_click_unsubscribe(mkt_client):
    main, m = mkt_client.main, mkt_client.main.marketing
    s = _mkt_settings(main)
    emails = [m.abandoned_checkout_email(s, email="x@example.com", step=step, price_line="P.")
              for step in ("1h", "24h")]
    emails += [m.winback_email(s, email="x@example.com", step=step) for step in ("14d", "30d")]
    token = m.unsubscribe_token("x@example.com", SECRET)
    for email in emails:
        assert email.headers["List-Unsubscribe"] == f"<https://kegeldoc.fit/u/{token}>"
        assert email.headers["List-Unsubscribe-Post"] == "List-Unsubscribe=One-Click"
        assert f"/u/{token}" in email.text
        assert not main.claims.violations(email.text), email.subject
    assert "hello@news.kegeldoc.fit" in m.marketing_sender(s)


def test_marketing_sender_refuses_receipts_address(mkt_client):
    main, m = mkt_client.main, mkt_client.main.marketing
    with pytest.raises(RuntimeError):
        m.marketing_sender(_settings(main, marketing_from="billing@kegeldoc.fit",
                                     email_from="billing@kegeldoc.fit"))
    with pytest.raises(RuntimeError):
        m.marketing_sender(_settings(main, marketing_from=""))


def _seed_checkout_view(db: Path, visitor: str, email: str, at: datetime) -> None:
    with sqlite3.connect(db) as conn:
        conn.execute(
            "insert into funnel_responses (visitor_key, occurred_at, status, offer_id, "
            "answers_json) values (?, ?, 'started', 'x', ?)",
            (visitor, at.isoformat(), json.dumps({"_email": [email], "goal": ["control"]})))
        conn.execute(
            "insert into funnel_responses (visitor_key, occurred_at, status, offer_id) "
            "values (?, ?, 'checkout_viewed', 'x')", (visitor, at.isoformat()))


def test_abandoned_checkout_only_to_opted_in_and_deduped(mkt_client):
    main, m = mkt_client.main, mkt_client.main.marketing
    s = _mkt_settings(main)
    now = datetime.now(timezone.utc).replace(microsecond=0)
    two_hours_ago = now - timedelta(hours=2)
    _seed_checkout_view(s.database_abspath, "va", "yes@example.com", two_hours_ago)
    _seed_checkout_view(s.database_abspath, "vb", "no@example.com", two_hours_ago)
    main.consent.record_opt_in(email="yes@example.com", visitor_key="va")
    due = m.due_campaign_emails(s, main.consent, price_line="P.", now=now)
    assert [(c, step, e.to) for c, step, e in due] == [
        ("abandoned_checkout", "1h", "yes@example.com")]
    for _, _, email in due:
        assert "control" not in email.text            # quiz answers never quoted
    assert main.consent.record_send("yes@example.com", "abandoned_checkout", "1h")
    assert m.due_campaign_emails(s, main.consent, price_line="P.", now=now) == []
    main.consent.unsubscribe("yes@example.com", source="link")
    assert m.due_campaign_emails(s, main.consent, price_line="P.",
                                 now=now + timedelta(hours=23)) == []


def test_buyers_get_no_abandoned_checkout(mkt_client):
    main, m = mkt_client.main, mkt_client.main.marketing
    s = _mkt_settings(main)
    now = datetime.now(timezone.utc)
    _seed_checkout_view(s.database_abspath, "vp", "paid@example.com", now - timedelta(hours=2))
    main.consent.record_opt_in(email="paid@example.com", visitor_key="vp")
    main.billing_store.upsert_subscription(visitor_key="vp", status="trialing",
                                           email="paid@example.com")
    assert m.due_campaign_emails(s, main.consent, price_line="P.", now=now) == []


def test_winback_after_cancellation_only(mkt_client):
    main, m = mkt_client.main, mkt_client.main.marketing
    s = _mkt_settings(main)
    now = datetime.now(timezone.utc)
    ended = (now - timedelta(days=15)).replace(microsecond=0).isoformat()
    main.billing_store.upsert_subscription(visitor_key="w1", status="canceled",
                                           email="gone@example.com", current_period_end=ended)
    main.billing_store.upsert_subscription(visitor_key="w2", status="canceled",
                                           email="stay@example.com", current_period_end=ended)
    main.billing_store.upsert_subscription(visitor_key="w3", status="active",
                                           email="stay@example.com")
    for address in ("gone@example.com", "stay@example.com"):
        main.consent.record_opt_in(email=address, visitor_key="w")
    due = m.due_campaign_emails(s, main.consent, price_line="P.", now=now)
    assert [(c, step, e.to) for c, step, e in due] == [("winback", "14d", "gone@example.com")]


def test_privacy_page_states_opt_in(mkt_client):
    page = get(mkt_client, "/policy/privacy")
    assert "Marketing email is opt-in" in page.text
