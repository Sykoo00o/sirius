from __future__ import annotations

import hashlib
import json

import pytest

from crm import export
from crm.build import build
from crm.tests.test_build import T0, T1, T2, Funnel


@pytest.fixture
def crm(tmp_path):
    out = tmp_path / "crm.sqlite3"
    for brand, app in (("kegeldoc", "kegeldoc_app"), ("routinelab", "funnel_app")):
        (tmp_path / brand).mkdir()
        f = Funnel(tmp_path / brand, app=app)
        f.response("v1", T0, email=" Ana@X.io ")                 # lead
        f.response("v2", T0, email="bob@x.io")                    # lead, unsubscribed
        f.consent("bob@x.io", vk="v2", opted_in=1, unsub=T1)
        f.response("v3", T0, email="cy@x.io")                     # checkout_started
        f.event("v3", T1, "checkout_viewed")
        f.response("v4", T0, email="di@x.io")                     # checkout + fraud flag
        f.event("v4", T1, "checkout_viewed")
        f.event("v4", T2, "radar_early_warning")
        f.response("v5", T0, email="ed@x.io")                     # disputed
        f.event("v5", T2, "dispute_created")
        f.subscription("v6", "active", email="fay@x.io")          # active customer
        build(brand, f.responses, f.billing, out, now=T2)
    return out


def sha(email: str) -> str:
    return hashlib.sha256(email.encode()).hexdigest()


def test_hashes_normalised_email_only(crm):
    a = export.build_audience(crm, "routinelab", "lead", today="2026-12-05")
    assert a.csv_text.splitlines() == ["email", sha("ana@x.io")]
    assert "ana" not in a.csv_text and "@" not in a.csv_text
    assert a.excluded == {"no_email": 0, "unsubscribed": 1, "dispute_refund_or_fraud": 0}
    assert a.filename == "routinelab-lead-2026-12-05-sha256.csv"
    assert a.warning == ""


def test_fraud_flag_and_multi_stage(crm):
    a = export.build_audience(crm, "routinelab", "checkout_started, lead,checkout_started")
    assert a.stages == ("checkout_started", "lead")
    assert sorted(a.csv_text.splitlines()[1:]) == sorted([sha("ana@x.io"), sha("cy@x.io")])
    assert a.excluded["dispute_refund_or_fraud"] == 1
    assert a.excluded["unsubscribed"] == 1


def test_kegeldoc_is_allowed_but_flagged(crm):
    a = export.build_audience(crm, "kegeldoc", ["active"], today="2026-12-05")
    assert a.rows == 1 and a.csv_text.splitlines()[1] == sha("fay@x.io")
    assert a.filename == "kegeldoc-SENSITIVE-HEALTH-active-2026-12-05-sha256.csv"
    assert "health information" in a.warning
    s = a.summary()
    assert s["sensitive"] is True and s["below_meta_minimum"] is True
    assert "csv_text" not in s


@pytest.mark.parametrize("stages", ["disputed", "refunded", "lead,disputed", "", "customer"])
def test_refused_stages(crm, stages):
    with pytest.raises(ValueError):
        export.build_audience(crm, "routinelab", stages)


def test_unknown_brand(crm):
    with pytest.raises(ValueError, match="brand must be"):
        export.build_audience(crm, "acme", "lead")


def test_cli(crm, capsys):
    assert export.main(["--brand", "kegeldoc", "--stage", "lead", "--crm", str(crm)]) == 0
    captured = capsys.readouterr()
    assert captured.out.splitlines() == ["email", sha("ana@x.io")]
    summary_line, warning_line = captured.err.strip().splitlines()
    assert json.loads(summary_line)["rows"] == 1
    assert warning_line.startswith("WARNING: kegeldoc is a health product")
    assert export.main(["--brand", "kegeldoc", "--stage", "disputed", "--crm", str(crm)]) == 1
