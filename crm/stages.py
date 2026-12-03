"""Lifecycle stage for one contact, computed from what the funnel already recorded.

Pure: no I/O, no clock. The builder (`crm/build.py`, next step) reads the funnel's SQLite files,
collapses one contact's rows into a `ContactFacts`, and calls `lifecycle_stage`. Keeping the rule
here, apart from the reads, means the stage a contact is shown in can be tested on fixtures, and
the same function serves a later Supabase reader unchanged.

Inputs, and where each comes from:

  * `has_email`            an address is known: `marketing_consent`, `funnel_subscriptions.email`,
                           or kegeldoc's `/email` step (`_email` in the stored answers).
  * `subscription_status`  `funnel_subscriptions.status`, one of `billing_store.STATUSES`, or ""
                           when the visitor never got a subscription row.
  * `events`               distinct `trial_events.event` names for the contact's visitor keys,
                           plus `funnel_responses.status` values (`checkout_viewed` is both).

Precedence, highest first, and why:

  1. `disputed`   a chargeback is an account-risk fact that outranks whatever Stripe says the
                  subscription is doing; it is the 1% ceiling numerator.
  2. `refunded`   money went back and nothing is still billing. A refund on a live subscription
                  (a goodwill partial) does not hide the subscription's stage; it is a flag.
  3. the subscription row's status, mapped one to one, because it is the webhook-maintained truth.
  4. `checkout_started`  reached the card screen (or started a trial with no row yet).
  5. `lead`       an email and nothing further.
  6. `visitor`    seen, nothing else.

An unknown subscription status raises: a new status in `billing_store.STATUSES` must be given a
stage here on purpose, not silently filed under something that happens to match.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass, field

#: Every stage, in funnel order. The order is what a "moved forward" report sorts by.
STAGES = (
    "visitor",
    "lead",
    "checkout_started",
    "trialing",
    "active",
    "past_due",
    "paused",
    "cancelling",
    "churned",
    "refunded",
    "disputed",
)

#: `funnel_subscriptions.status` -> stage. Every entry of `billing_store.STATUSES`, no more.
STATUS_STAGE = {
    "trialing": "trialing",
    "active": "active",
    "past_due": "past_due",
    "paused": "paused",
    "cancelled_at_period_end": "cancelling",
    "canceled": "churned",
}

#: Subscription statuses under which nothing will be charged again.
_ENDED = ("", "canceled")

#: Events meaning the visitor reached checkout. `trial_started` counts for the case where the
#: event landed but the subscription row did not (a rehearsal, or a webhook still in flight).
_CHECKOUT_EVENTS = frozenset({"checkout_viewed", "checkout_expired", "trial_started"})

#: Event name -> flag shown next to the stage. Flags never change the stage except as the
#: precedence above says; they exist so a refund on a live subscription is still visible.
FLAG_EVENTS = {
    "dispute_created": "disputed",
    "refund_issued": "refunded",
    "radar_early_warning": "fraud_warning",
    "rebill_decline_terminal": "dunning_exhausted",
}


@dataclass(frozen=True)
class ContactFacts:
    """One contact's facts, already collapsed across all of their visitor keys."""

    has_email: bool = False
    subscription_status: str = ""
    events: frozenset[str] = field(default_factory=frozenset)

    @classmethod
    def of(cls, *, has_email: bool = False, subscription_status: str = "",
           events: Iterable[str] = ()) -> "ContactFacts":
        return cls(has_email=has_email, subscription_status=(subscription_status or "").strip(),
                   events=frozenset(events))


def lifecycle_stage(facts: ContactFacts) -> str:
    """The one stage this contact is in now. See the module docstring for the precedence."""
    status = facts.subscription_status
    if status and status not in STATUS_STAGE:
        raise ValueError(f"unknown subscription status {status!r}: give it a stage in "
                         "crm.stages.STATUS_STAGE")
    if "dispute_created" in facts.events:
        return "disputed"
    if "refund_issued" in facts.events and status in _ENDED:
        return "refunded"
    if status:
        return STATUS_STAGE[status]
    if facts.events & _CHECKOUT_EVENTS:
        return "checkout_started"
    if facts.has_email:
        return "lead"
    return "visitor"


def flags(facts: ContactFacts) -> tuple[str, ...]:
    """Risk and money flags, in `FLAG_EVENTS` order, for display beside the stage."""
    return tuple(flag for event, flag in FLAG_EVENTS.items() if event in facts.events)


def stage_rank(stage: str) -> int:
    """Position in `STAGES`; raises on an unknown stage so a typo cannot sort as 'first'."""
    try:
        return STAGES.index(stage)
    except ValueError:
        raise ValueError(f"unknown stage {stage!r}") from None
