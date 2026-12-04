from __future__ import annotations

import json
import sqlite3

import pytest

from crm import timeline as tl
from crm.build import BuildError
from crm.tests.test_build import T0, T1, T2, T3, Funnel

T4 = "2026-12-03T08:00:00+00:00"


@pytest.fixture
def funnel(tmp_path):
    return Funnel(tmp_path)


@pytest.fixture
def out(tmp_path):
    return tmp_path / "crm.sqlite3"


def run(funnel, out, **kw):
    return tl.timeline(out, "kegeldoc", funnel.responses, funnel.billing, **kw)


def sql(path, query, params=()):
    with sqlite3.connect(path) as c:
        c.execute(query, params)


@pytest.fixture
def customer(funnel, out):
    """A kegeldoc customer across two devices, with mail, consent and a save offer."""
    funnel.event("phone", T0, "lp_view", detail={"utm": {"utm_content": "ad7"}})
    for step in (1, 2, 3):
        funnel.response("phone", T0, status="started", email="ana@x.io" if step == 3 else "")
    funnel.response("laptop", T1, status="checkout_viewed")
    funnel.event("laptop", T1, "checkout_viewed")
    funnel.event("laptop", T2, "trial_started", detail={"live": True, "ip": "1.2.3.4"})
    funnel.event("laptop", T2, "trial_paid", amount=299, funding="credit",
                 detail={"via": "checkout"})
    funnel.subscription("laptop", "trialing", email="ana@x.io")
    sql(funnel.responses, "insert into marketing_consent_events (email, event, occurred_at, "
        "source, ip, user_agent) values ('ana@x.io', 'opt_in', ?, 'email_step', '9.9.9.9', 'UA')",
        (T0,))
    sql(funnel.responses, "insert into marketing_sends (email, campaign, step, sent_at) "
        "values ('ana@x.io', 'abandoned_checkout', '30m', ?)", (T1,))
    sql(funnel.billing, "insert into funnel_notifications (visitor_key, kind, sent_at, detail) "
        "values ('laptop', 'receipt', ?, 'smtp ok')", (T2,))
    sql(funnel.billing, "insert into funnel_save_offer_events (visitor_key, event, occurred_at, "
        "detail_json) values ('laptop', 'offer_shown', ?, '{\"offer\": \"pause\"}')", (T3,))
    funnel.build(out, now=T4)
    return out


def test_full_timeline_in_order_with_sources(funnel, customer):
    result = run(funnel, customer, email=" ANA@x.io ")
    got = [(i.occurred_at, i.source, i.kind) for i in result.items]
    assert got == [
        (T0, "funnel", "lp_view"),
        (T0, "funnel", "quiz_started"),
        (T0, "loops", "consent_opt_in"),
        (T1, "funnel", "checkout_viewed"),
        (T1, "funnel", "quiz_checkout_viewed"),
        (T1, "loops", "campaign_sent"),
        (T2, "funnel", "trial_started"),
        (T2, "resend", "email_receipt"),
        (T2, "stripe", "trial_paid"),
        (T3, "funnel", "save_offer_offer_shown"),
        (T4, "crm", "stage_changed"),
    ]
    assert result.truncated is False
    assert result.contact["lifecycle_stage"] == "trialing"
    assert result.contact["visitor_keys"] == ["laptop", "phone"]


def test_quiz_run_is_collapsed(funnel, customer):
    quiz = next(i for i in run(funnel, customer, email="ana@x.io").items
                if i.kind == "quiz_started")
    assert quiz.detail == {"visitor_key": "phone", "step": 0, "count": 3, "last_at": T0}


def test_details_carry_money_and_drop_private_fields(funnel, customer):
    items = {i.kind: i for i in run(funnel, customer, email="ana@x.io").items}
    assert items["trial_paid"].detail == {"via": "checkout", "amount_minor": 299,
                                          "currency": "usd", "card_funding": "credit",
                                          "visitor_key": "laptop"}
    assert items["trial_started"].detail == {"live": True, "visitor_key": "laptop"}
    assert items["consent_opt_in"].detail == {"via": "email_step"}
    assert items["lp_view"].detail["utm"] == {"utm_content": "ad7"}
    assert items["stage_changed"].detail == {"stage": "trialing", "from": ""}
    dumped = json.dumps(run(funnel, customer, email="ana@x.io").as_dict())
    assert "9.9.9.9" not in dumped and "1.2.3.4" not in dumped and "answers" not in dumped


def test_lookup_by_contact_id(funnel, customer):
    cid = run(funnel, customer, email="ana@x.io").contact["contact_id"]
    assert run(funnel, customer, contact_id=cid).contact["email"] == "ana@x.io"


def test_limit_keeps_the_newest(funnel, customer):
    result = run(funnel, customer, email="ana@x.io", limit=2)
    assert result.truncated is True
    assert [i.kind for i in result.items] == ["save_offer_offer_shown", "stage_changed"]


def test_other_contacts_do_not_leak_in(funnel, customer):
    funnel.event("stranger", T1, "trial_paid", amount=999)
    sql(funnel.responses, "insert into marketing_sends (email, campaign, step, sent_at) "
        "values ('bob@x.io', 'winback', '14d', ?)", (T1,))
    kinds = [(i.kind, i.detail.get("amount_minor")) for i in
             run(funnel, customer, email="ana@x.io").items]
    assert ("trial_paid", 999) not in kinds
    assert sum(1 for k, _ in kinds if k == "campaign_sent") == 1


def test_unknown_contact_and_missing_crm(funnel, customer, tmp_path):
    with pytest.raises(tl.ContactNotFound):
        run(funnel, customer, email="nobody@x.io")
    with pytest.raises(BuildError, match="run `python -m crm.build` first"):
        tl.timeline(tmp_path / "none.sqlite3", "kegeldoc", funnel.responses, funnel.billing,
                    email="ana@x.io")
    with pytest.raises(ValueError):
        run(funnel, customer)


def test_sources_and_crm_are_not_modified(funnel, customer):
    before = [p.read_bytes() for p in (funnel.responses, funnel.billing)]
    with sqlite3.connect(customer) as c:
        c.execute("pragma wal_checkpoint(truncate)")
    crm_before = customer.read_bytes()
    run(funnel, customer, email="ana@x.io")
    assert [p.read_bytes() for p in (funnel.responses, funnel.billing)] == before
    assert customer.read_bytes() == crm_before


def test_cli(funnel, customer, capsys):
    code = tl.main(["--brand", "kegeldoc", "--email", "ana@x.io", "--crm", str(customer),
                    "--responses", str(funnel.responses), "--billing", str(funnel.billing)])
    assert code == 0
    assert json.loads(capsys.readouterr().out)["contact"]["email"] == "ana@x.io"
    code = tl.main(["--brand", "kegeldoc", "--email", "x@x.io", "--crm", str(customer),
                    "--responses", str(funnel.responses), "--billing", str(funnel.billing)])
    assert code == 1
    assert "no kegeldoc contact" in capsys.readouterr().err
