"""`/crm` on the live Telegram bot: counts from crm.sqlite3, never an email, never the model."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest

import finance_agent as fa

# finance_agent appended the repo root when it imported `crm`, so the CRM test helpers load too.
from crm.build import build  # noqa: E402
from crm.tests.test_build import T0, T1, T2, Funnel  # noqa: E402

NOW = datetime(2026, 12, 2, 9, 0, tzinfo=UTC)   # 24 h window starts 2026-12-01T09:00
LATER = "2026-12-01T12:00:00+00:00"


@pytest.fixture
def crm_db(tmp_path, monkeypatch):
    (tmp_path / "kd").mkdir()
    funnel = Funnel(tmp_path / "kd")
    funnel.response("v1", T0, email="secret.person@example.com")
    funnel.response("v2", T1, email="other.person@example.com")
    out = tmp_path / "crm.sqlite3"
    build("kegeldoc", funnel.responses, funnel.billing, out, now="2026-11-30T08:00:00+00:00")
    funnel.subscription("v1", "trialing", email="secret.person@example.com")
    build("kegeldoc", funnel.responses, funnel.billing, out, now=LATER)
    monkeypatch.setenv("CRM_DB_PATH", str(out))
    return out


def test_crm_reply_counts_per_brand_and_recent_moves(crm_db):
    reply = fa.handle_telegram_crm(NOW)
    assert reply.splitlines() == [
        "📇 <b>CRM</b> · built 12:00 UTC",
        "<b>kegeldoc</b> 2 — lead 1, trialing 1",
        "<b>routinelab</b> 0",
        "Last 24 h: 1 move(s) — kegeldoc lead→trialing 1",
    ]


def test_crm_reply_never_carries_an_email(crm_db):
    reply = fa.handle_telegram_crm(NOW)
    assert "@" not in reply and "person" not in reply


def test_crm_quiet_day(crm_db):
    later = datetime(2026, 12, 5, 9, 0, tzinfo=UTC)
    assert fa.handle_telegram_crm(later).splitlines()[-1] == "Last 24 h: no stage moves."


def test_crm_without_a_built_db_is_a_reply_not_an_error(tmp_path, monkeypatch):
    monkeypatch.setenv("CRM_DB_PATH", str(tmp_path / "none.sqlite3"))
    reply = fa.handle_telegram_crm(NOW)
    assert reply.startswith("📇 CRM unavailable: no CRM database at")
    assert not (tmp_path / "none.sqlite3").exists()


def test_crm_is_a_keyword_command_and_listed_in_help(crm_db):
    store = object()  # /crm never touches the finance store
    assert fa.handle_telegram_message(store, "/crm").startswith("📇 <b>CRM</b>")
    assert fa.handle_telegram_message(store, "/CRM please").startswith("📇 <b>CRM</b>")
    assert "/crm" in fa.TG_HELP


def test_crm_db_path_prefers_env_then_installed_file(tmp_path, monkeypatch):
    from crm import build as crm_build
    monkeypatch.delenv("CRM_DB_PATH", raising=False)
    monkeypatch.setattr(crm_build, "INSTALLED_DB", tmp_path / "installed.sqlite3")
    assert crm_build.crm_db_path() == crm_build.DEFAULT_OUT
    (tmp_path / "installed.sqlite3").write_bytes(b"")
    assert crm_build.crm_db_path() == tmp_path / "installed.sqlite3"
    monkeypatch.setenv("CRM_DB_PATH", str(tmp_path / "env.sqlite3"))
    assert crm_build.crm_db_path() == tmp_path / "env.sqlite3"
