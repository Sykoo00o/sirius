"""The pinned Stripe API version, and invoice events in the shape that version sends."""

from __future__ import annotations

import re
import sys
from pathlib import Path

FUNNEL_ROOT = Path(__file__).resolve().parents[1]
if str(FUNNEL_ROOT) not in sys.path:
    sys.path.insert(0, str(FUNNEL_ROOT))

from stripe_billing import API_VERSION, event_from_webhook          # noqa: E402


def test_the_pinned_version_is_one_stripe_accepts():
    # "2025-11-17.basil" was the old default and does not exist: Stripe answered 400 to every
    # call. Basil ran 2025-03-31 to 2025-08-27; clover started 2025-09-30.
    assert API_VERSION == "2025-08-27.basil"
    assert re.fullmatch(r"\d{4}-\d{2}-\d{2}\.[a-z]+", API_VERSION)


def test_a_basil_invoice_is_matched_through_its_parent():
    event = {
        "id": "evt_1", "type": "invoice.paid",
        "data": {"object": {
            "id": "in_1", "customer": "cus_1", "total": 2499, "metadata": {},
            "parent": {"type": "subscription_details", "subscription_details": {
                "subscription": "sub_123", "metadata": {"visitor_key": "v-abc"}}},
        }},
    }
    summary = event_from_webhook(event)
    assert summary["subscription_id"] == "sub_123"
    assert summary["visitor_key"] == "v-abc"


def test_an_old_style_invoice_still_reads_its_top_level_subscription():
    event = {"id": "evt_2", "type": "invoice.payment_failed",
             "data": {"object": {"id": "in_2", "subscription": "sub_old", "metadata": {}}}}
    assert event_from_webhook(event)["subscription_id"] == "sub_old"


def test_a_charge_event_ignores_invoice_parents():
    event = {"id": "evt_3", "type": "charge.refunded",
             "data": {"object": {"id": "ch_1", "amount": 299, "metadata": {"visitor_key": "v-x"},
                                 "parent": {"subscription_details": {"subscription": "sub_no"}}}}}
    summary = event_from_webhook(event)
    assert summary["subscription_id"] == "" and summary["visitor_key"] == "v-x"


def test_a_subscription_session_never_asks_for_invoice_creation(monkeypatch):
    # Stripe rejects `invoice_creation` outside `payment` mode with a 400, which is what kept
    # every live checkout from opening.
    import time

    from stripe_billing import FunnelKeys, StripeClient

    client = StripeClient(FunnelKeys(secret="sk_test_x", publishable="pk_test_x", webhook_secret=""))
    sent = {}
    monkeypatch.setattr(client, "post", lambda path, body, **kw: sent.update(path=path, body=body) or {})
    client.create_checkout_session(
        success_url="https://x/ok", cancel_url="https://x/no", customer_email="a@b.co",
        client_reference_id="v", trial_amount_minor=299, trial_days=7,
        rebill_amount_minor=2499, currency="usd", trial_end_epoch=int(time.time()) + 86400)
    assert sent["path"] == "/checkout/sessions"
    assert sent["body"]["mode"] == "subscription"
    assert "invoice_creation" not in sent["body"]


def test_checkout_is_armed_right_after_start_without_visiting_health(tmp_path):
    # Regression: the client used to be set only by /health, the webhook and the notice job,
    # so the first checkout after every restart failed with "not taking cards right now".
    from conftest import make_client

    client = make_client({
        "FUNNEL_DB_PATH": str(tmp_path / "funnel.sqlite3"),
        "FUNNEL_BILLING_DB_PATH": str(tmp_path / "billing.sqlite3"),
        "FUNNEL_EMAIL_OUTBOX": str(tmp_path / "outbox"),
        "FUNNEL_METRICS_CSV": str(tmp_path / "m.csv"),
        "FUNNEL_SESSION_SECRET": "test-secret-value", "FUNNEL_PREVIEW_MODE": "local",
        "FUNNEL_CHARGES_ENABLED": "true", "STRIPE_SECRET_KEY_FUNNEL": "sk_test_x",
        "STRIPE_PUBLISHABLE_KEY_FUNNEL": "pk_test_x", "FUNNEL_STRIPE_MODE": "test"})
    from conftest import APP_MODULE_KEY
    assert getattr(client.app, APP_MODULE_KEY).billing.client is not None
