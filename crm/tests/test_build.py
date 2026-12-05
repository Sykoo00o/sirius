"""Builder tests on temp SQLite files created with the funnel apps' own schemas."""

from __future__ import annotations

import ast
import importlib.util
import json
import sqlite3
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

from crm import build as crm_build  # noqa: E402

T0 = "2026-12-01T10:00:00+00:00"
T1 = "2026-12-01T10:05:00+00:00"
T2 = "2026-12-01T10:10:00+00:00"
T3 = "2026-12-02T09:00:00+00:00"


def _schema(app: str, module: str) -> str:
    path = REPO / app / f"{module}.py"
    if module == "marketing":  # imports the app's config; read the literal instead
        for node in ast.parse(path.read_text()).body:
            if isinstance(node, ast.Assign) and getattr(node.targets[0], "id", "") == "_SCHEMA":
                return ast.literal_eval(node.value)
        raise AssertionError("no _SCHEMA in marketing.py")
    spec = importlib.util.spec_from_file_location(f"_crmb_{app}_{module}", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod._SCHEMA


class Funnel:
    """Two source files with the real schemas, plus terse inserts."""

    def __init__(self, root: Path, app: str = "kegeldoc_app") -> None:
        self.responses = root / "responses.sqlite3"
        self.billing = root / "billing.sqlite3"
        with sqlite3.connect(self.responses) as c:
            c.executescript(_schema(app, "storage") + _schema(app, "marketing"))
        with sqlite3.connect(self.billing) as c:
            c.executescript(_schema(app, "billing_store") + _schema(app, "telemetry"))

    def response(self, vk: str, at: str, status: str = "started", email: str = "",
                 referrer: str = "") -> None:
        answers = {"_email": [email]} if email else {}
        with sqlite3.connect(self.responses) as c:
            c.execute("insert into funnel_responses (visitor_key, occurred_at, status, offer_id, "
                      "answers_json, referrer) values (?, ?, ?, 'v1', ?, ?)",
                      (vk, at, status, json.dumps(answers), referrer))

    def consent(self, email: str, vk: str = "", opted_in: int = 1, unsub: str = "") -> None:
        with sqlite3.connect(self.responses) as c:
            c.execute("insert into marketing_consent (email, visitor_key, opted_in, consent_at, "
                      "unsubscribed_at, updated_at) values (?, ?, ?, ?, ?, ?)",
                      (email, vk, opted_in, T1, unsub, T1))

    def event(self, vk: str, at: str, event: str, *, amount: int = 0, refunded: int = 0,
              detail: dict | None = None, funding: str = "") -> None:
        with sqlite3.connect(self.billing) as c:
            c.execute("insert into trial_events (occurred_at, visitor_key, event, amount_minor, "
                      "refunded_minor, card_funding, detail_json) values (?, ?, ?, ?, ?, ?, ?)",
                      (at, vk, event, amount, refunded, funding, json.dumps(detail or {})))

    def subscription(self, vk: str, status: str, email: str = "", created: str = T2,
                     sub_id: str = "sub_1") -> None:
        with sqlite3.connect(self.billing) as c:
            c.execute("insert into funnel_subscriptions (visitor_key, subscription_id, "
                      "customer_id, email, status, plan, trial_end, created_at, updated_at) "
                      "values (?, ?, 'cus_1', ?, ?, 'full', '2026-12-08', ?, ?)",
                      (vk, sub_id, email, status, created, created))

    def build(self, out: Path, now: str = T3, **kw):
        return crm_build.build("kegeldoc", self.responses, self.billing, out, now=now, **kw)


def contacts(out: Path) -> dict[str, dict]:
    with sqlite3.connect(out) as c:
        c.row_factory = sqlite3.Row
        return {r["email"] or r["visitor_keys_json"]: dict(r)
                for r in c.execute("select * from contacts")}


def history(out: Path) -> list[tuple]:
    with sqlite3.connect(out) as c:
        return c.execute("select stage, previous_stage, recorded_at from contact_stage_history "
                         "order by id").fetchall()


@pytest.fixture
def funnel(tmp_path):
    return Funnel(tmp_path)


@pytest.fixture
def out(tmp_path):
    return tmp_path / "crm" / "crm.sqlite3"


# ---- identity and stages -------------------------------------------------------

def test_lead_from_kegeldoc_email_step(funnel, out):
    funnel.event("v1", T0, "lp_view", detail={"utm": {"utm_source": "meta",
                                                     "utm_content": "ad7", "fbclid": "x"}})
    funnel.response("v1", T1, email=" Ana@Example.com ", referrer="https://l.facebook.com/")
    result = funnel.build(out)
    row = contacts(out)["ana@example.com"]
    assert row["lifecycle_stage"] == "lead"
    assert (row["utm_source"], row["utm_content"]) == ("meta", "ad7")
    assert row["referrer"] == "https://l.facebook.com/"
    assert row["first_seen_at"] == T0 and row["last_seen_at"] == T1
    assert result.as_dict() == {"brand": "kegeldoc", "contacts": 1, "stage_changes": 1,
                                "by_stage": {"lead": 1}}


def test_anonymous_visitors_left_out_unless_asked(funnel, out):
    funnel.event("anon", T0, "lp_view")
    funnel.event("anon", T1, "checkout_viewed")
    assert funnel.build(out).contacts == 0
    funnel.build(out, include_anonymous=True)
    (row,) = contacts(out).values()
    assert row["email"] == "" and row["lifecycle_stage"] == "checkout_started"


def test_two_devices_join_on_email_and_subscription_wins(funnel, out):
    funnel.response("phone", T0, email="b@x.io")
    funnel.event("phone", T0, "lp_view", detail={"utm": {"utm_campaign": "first"}})
    funnel.event("laptop", T1, "lp_view", detail={"utm": {"utm_campaign": "second"}})
    funnel.event("laptop", T2, "trial_paid", amount=299, funding="prepaid",
                 detail={"via": "checkout"})
    funnel.subscription("laptop", "trialing", email="B@x.io")
    funnel.build(out)
    rows = contacts(out)
    assert list(rows) == ["b@x.io"]
    row = rows["b@x.io"]
    assert json.loads(row["visitor_keys_json"]) == ["laptop", "phone"]
    assert row["lifecycle_stage"] == "trialing"
    assert row["utm_campaign"] == "first"
    assert json.loads(row["last_touch_json"]) == {"utm_campaign": "second"}
    assert (row["paid_total_minor"], row["card_funding"]) == (299, "prepaid")
    assert row["stripe_customer_id"] == "cus_1"


def test_live_subscription_beats_newer_cancelled_one(funnel, out):
    funnel.subscription("v1", "active", email="c@x.io", created=T1, sub_id="sub_live")
    funnel.subscription("v2", "canceled", email="c@x.io", created=T2, sub_id="sub_old")
    funnel.build(out)
    row = contacts(out)["c@x.io"]
    assert (row["lifecycle_stage"], row["subscription_id"]) == ("active", "sub_live")


def test_consent_only_contact_and_unsubscribe(funnel, out):
    funnel.consent("d@x.io", opted_in=1, unsub=T2)
    funnel.consent("e@x.io", vk="v9", opted_in=1)
    funnel.event("v9", T0, "lp_view")
    funnel.build(out)
    rows = contacts(out)
    assert rows["d@x.io"]["marketing_opt_in"] == 0
    assert rows["d@x.io"]["unsubscribed_at"] == T2
    assert rows["d@x.io"]["lifecycle_stage"] == "lead"
    assert rows["e@x.io"]["marketing_opt_in"] == 1
    assert rows["e@x.io"]["first_seen_at"] == T0


# ---- money ------------------------------------------------------------------

def test_backfill_trial_paid_not_double_counted(funnel, out):
    funnel.subscription("v1", "canceled", email="f@x.io")
    funnel.event("v1", T1, "trial_paid", amount=299, detail={"via": "checkout"})
    funnel.event("v1", T2, "rebill_succeeded", amount=2499)
    funnel.event("v1", T3, "refund_issued", amount=2499, refunded=2499)
    funnel.event("v1", T3, "trial_paid", amount=299, detail={"via": "backfill"})
    funnel.build(out)
    row = contacts(out)["f@x.io"]
    assert (row["paid_total_minor"], row["refunded_minor"]) == (299 + 2499, 2499)
    assert row["lifecycle_stage"] == "refunded"
    assert json.loads(row["flags_json"]) == ["refunded"]


def test_backfill_counts_when_checkout_row_missing(funnel, out):
    funnel.subscription("v1", "canceled", email="g@x.io")
    funnel.event("v1", T3, "trial_paid", amount=299, detail={"via": "backfill"})
    funnel.build(out)
    assert contacts(out)["g@x.io"]["paid_total_minor"] == 299


# ---- history and idempotency ------------------------------------------------------

def test_rebuild_is_idempotent_and_history_tracks_changes(funnel, out):
    funnel.response("v1", T0, email="h@x.io")
    funnel.build(out, now=T1)
    funnel.build(out, now=T2)
    assert history(out) == [("lead", "", T1)]
    assert contacts(out)["h@x.io"]["stage_changed_at"] == T1

    funnel.subscription("v1", "trialing", email="h@x.io")
    result = funnel.build(out, now=T3)
    assert result.stage_changes == 1
    assert history(out) == [("lead", "", T1), ("trialing", "lead", T3)]
    assert contacts(out)["h@x.io"]["stage_changed_at"] == T3


def test_brands_do_not_overwrite_each_other(funnel, out, tmp_path):
    funnel.response("v1", T0, email="i@x.io")
    funnel.build(out)
    (tmp_path / "rl").mkdir()
    other = Funnel(tmp_path / "rl", app="funnel_app")
    other.response("w1", T0, email="i@x.io")
    other.subscription("w1", "active", email="i@x.io")
    crm_build.build("routinelab", other.responses, other.billing, out, now=T3)
    funnel.build(out)  # rebuilding kegeldoc leaves routinelab alone
    with sqlite3.connect(out) as c:
        got = sorted(c.execute("select brand, email, lifecycle_stage from contacts"))
    assert got == [("kegeldoc", "i@x.io", "lead"), ("routinelab", "i@x.io", "active")]


# ---- safety -------------------------------------------------------------------

def test_sources_are_not_modified(funnel, out):
    funnel.response("v1", T0, email="j@x.io")
    funnel.event("v1", T0, "lp_view")
    before = (funnel.responses.read_bytes(), funnel.billing.read_bytes())
    funnel.build(out)
    assert (funnel.responses.read_bytes(), funnel.billing.read_bytes()) == before


def test_missing_source_is_a_clear_error(tmp_path, out):
    with pytest.raises(crm_build.BuildError, match="no database at"):
        crm_build.build("kegeldoc", tmp_path / "nope.sqlite3", tmp_path / "nope2.sqlite3", out)
    assert not out.exists()


def test_cli_prints_summary(funnel, out, capsys):
    funnel.response("v1", T0, email="k@x.io")
    code = crm_build.main(["--brand", "kegeldoc", "--responses", str(funnel.responses),
                           "--billing", str(funnel.billing), "--out", str(out)])
    assert code == 0
    assert json.loads(capsys.readouterr().out)["by_stage"] == {"lead": 1}


def test_cli_missing_source_exits_1(tmp_path, capsys):
    code = crm_build.main(["--brand", "kegeldoc", "--responses", str(tmp_path / "a"),
                           "--billing", str(tmp_path / "b"), "--out", str(tmp_path / "o")])
    assert code == 1
    assert "crm build failed" in capsys.readouterr().err


def test_cli_unwritable_output_is_one_line(funnel, tmp_path, capsys):
    funnel.response("v1", T0, email="l@x.io")
    blocked = tmp_path / "ro"
    blocked.mkdir()
    blocked.chmod(0o500)
    try:
        code = crm_build.main(["--brand", "kegeldoc", "--responses", str(funnel.responses),
                               "--billing", str(funnel.billing),
                               "--out", str(blocked / "crm.sqlite3")])
    finally:
        blocked.chmod(0o700)
    assert code == 1
    assert capsys.readouterr().err.startswith("crm build failed: unable to open database file")
