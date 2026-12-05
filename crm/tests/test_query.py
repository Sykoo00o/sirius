from __future__ import annotations

import pytest

from crm import query
from crm.build import BuildError, build
from crm.tests.test_build import T0, T1, T2, T3, Funnel

T4 = "2026-12-04T08:00:00+00:00"


@pytest.fixture
def crm(tmp_path):
    """kegeldoc: a lead who becomes a trial; routinelab: an active customer sharing the email."""
    out = tmp_path / "crm.sqlite3"
    (tmp_path / "k").mkdir()
    (tmp_path / "r").mkdir()
    k = Funnel(tmp_path / "k")
    r = Funnel(tmp_path / "r", app="funnel_app")
    k.response("v1", T0, email="ana@x.io")
    k.event("v1", T0, "lp_view", detail={"utm": {"utm_campaign": "launch"}})
    k.response("v2", T1, email="bob@x.io")
    k.event("v2", T1, "dispute_created", amount=299)
    build("kegeldoc", k.responses, k.billing, out, now=T2)
    k.subscription("v1", "trialing", email="ana@x.io")
    build("kegeldoc", k.responses, k.billing, out, now=T4)
    r.subscription("w1", "active", email="ana@x.io")
    build("routinelab", r.responses, r.billing, out, now=T3)
    return out


def test_list_all_newest_stage_change_first(crm):
    rows = query.list_contacts(crm)
    assert [(r["brand"], r["email"], r["lifecycle_stage"]) for r in rows] == [
        ("kegeldoc", "ana@x.io", "trialing"),
        ("routinelab", "ana@x.io", "active"),
        ("kegeldoc", "bob@x.io", "disputed"),
    ]
    assert rows[2]["flags"] == ["disputed"]
    assert rows[0]["utm_campaign"] == "launch"
    assert "visitor_keys_json" not in rows[0] and "last_touch_json" not in rows[0]


def test_list_filters_and_limit(crm):
    assert [r["email"] for r in query.list_contacts(crm, brand="kegeldoc", stage="disputed")] \
        == ["bob@x.io"]
    assert len(query.list_contacts(crm, limit=1)) == 1
    assert len(query.list_contacts(crm, limit=10_000)) == 3  # capped, not refused
    with pytest.raises(ValueError, match="brand must be"):
        query.list_contacts(crm, brand="acme")
    with pytest.raises(ValueError, match="stage must be"):
        query.list_contacts(crm, stage="customer")


def test_stage_summary_counts_and_moves(crm):
    data = query.stage_summary(crm)
    assert data["contacts"] == {
        "kegeldoc": {"total": 2, "by_stage": {"trialing": 1, "disputed": 1}},
        "routinelab": {"total": 1, "by_stage": {"active": 1}},
    }
    assert {(m["brand"], m["from"], m["to"], m["count"]) for m in data["moves"]} == {
        ("kegeldoc", "(new)", "lead", 1), ("kegeldoc", "(new)", "disputed", 1),
        ("kegeldoc", "lead", "trialing", 1), ("routinelab", "(new)", "active", 1)}
    recent = query.stage_summary(crm, brand="kegeldoc", since="2026-12-03")
    assert [(m["from"], m["to"]) for m in recent["moves"]] == [("lead", "trialing")]
    assert list(recent["contacts"]) == ["kegeldoc"]


def test_resolve(crm):
    with pytest.raises(query.AmbiguousContact, match="kegeldoc, routinelab"):
        query.resolve(crm, email="ana@x.io")
    brand, cid = query.resolve(crm, email="ANA@x.io", brand="routinelab")
    assert brand == "routinelab"
    assert query.resolve(crm, contact_id=cid) == ("routinelab", cid)
    assert query.resolve(crm, email="bob@x.io")[0] == "kegeldoc"
    with pytest.raises(LookupError, match="no contact"):
        query.resolve(crm, email="nobody@x.io")
    with pytest.raises(ValueError):
        query.resolve(crm)


def test_missing_crm_db(tmp_path):
    with pytest.raises(BuildError, match="run `python -m crm.build` first"):
        query.list_contacts(tmp_path / "none.sqlite3")
