from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

from crm.stages import (  # noqa: E402
    FLAG_EVENTS, STAGES, STATUS_STAGE, ContactFacts, flags, lifecycle_stage, stage_rank,
)

APPS = ("funnel_app", "kegeldoc_app")


def _load(app: str, module: str):
    """Load a funnel module by file path, as marketing_agent does: the apps are not packages
    on a shared path, and both define modules with the same names."""
    spec = importlib.util.spec_from_file_location(f"_crm_{app}_{module}",
                                                  REPO / app / f"{module}.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def stage(**kw) -> str:
    return lifecycle_stage(ContactFacts.of(**kw))


# ---- the ladder --------------------------------------------------------------

def test_visitor_with_nothing():
    assert stage() == "visitor"


def test_lead_when_only_email_known():
    assert stage(has_email=True, events={"lp_view", "quiz_completed"}) == "lead"


@pytest.mark.parametrize("event", ["checkout_viewed", "checkout_expired", "trial_started"])
def test_checkout_started_without_subscription_row(event):
    assert stage(has_email=True, events={event}) == "checkout_started"


@pytest.mark.parametrize("status,expected", sorted(STATUS_STAGE.items()))
def test_subscription_status_maps_one_to_one(status, expected):
    assert stage(has_email=True, subscription_status=status,
                 events={"checkout_viewed", "trial_started"}) == expected


def test_status_outranks_checkout_events():
    assert stage(subscription_status="active", events={"checkout_expired"}) == "active"


def test_status_whitespace_is_ignored():
    assert stage(subscription_status=" trialing ") == "trialing"


# ---- overrides ---------------------------------------------------------------

@pytest.mark.parametrize("status", ["", *STATUS_STAGE])
def test_dispute_overrides_everything(status):
    assert stage(subscription_status=status, events={"dispute_created", "refund_issued"}) \
        == "disputed"


@pytest.mark.parametrize("status", ["", "canceled"])
def test_refund_is_the_stage_when_nothing_bills(status):
    assert stage(subscription_status=status, events={"refund_issued"}) == "refunded"


@pytest.mark.parametrize("status", ["trialing", "active", "past_due", "paused",
                                    "cancelled_at_period_end"])
def test_refund_on_live_subscription_is_only_a_flag(status):
    facts = ContactFacts.of(subscription_status=status, events={"refund_issued"})
    assert lifecycle_stage(facts) == STATUS_STAGE[status]
    assert flags(facts) == ("refunded",)


def test_unknown_status_raises():
    with pytest.raises(ValueError, match="unknown subscription status"):
        stage(subscription_status="incomplete")


# ---- flags and ranks ----------------------------------------------------------

def test_flags_in_declared_order():
    facts = ContactFacts.of(events={"rebill_decline_terminal", "radar_early_warning",
                                    "dispute_created", "lp_view"})
    assert flags(facts) == ("disputed", "fraud_warning", "dunning_exhausted")


def test_no_flags_by_default():
    assert flags(ContactFacts()) == ()


def test_stage_rank_follows_funnel_order():
    assert stage_rank("visitor") < stage_rank("lead") < stage_rank("trialing") \
        < stage_rank("active") < stage_rank("churned")
    with pytest.raises(ValueError):
        stage_rank("customer")


def test_every_mapped_stage_is_a_known_stage():
    assert set(STATUS_STAGE.values()) | {"visitor", "lead", "checkout_started", "refunded",
                                         "disputed"} == set(STAGES)


# ---- drift guards against the funnels' own vocabularies ------------------------

@pytest.mark.parametrize("app", APPS)
def test_status_map_covers_billing_store_statuses_exactly(app):
    assert set(STATUS_STAGE) == set(_load(app, "billing_store").STATUSES)


@pytest.mark.parametrize("app", APPS)
def test_referenced_events_exist_in_telemetry(app):
    events = set(_load(app, "telemetry").EVENTS)
    referenced = set(FLAG_EVENTS) | {"checkout_viewed", "checkout_expired", "trial_started"}
    assert referenced <= events
