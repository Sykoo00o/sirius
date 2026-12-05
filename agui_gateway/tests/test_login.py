"""Password login, session cookie, lockout, and the retargeting export download."""

from __future__ import annotations

import hashlib
import io
import sqlite3

import pytest
from fastapi.testclient import TestClient

from agui_gateway import auth, set_password
from agui_gateway.server import create_app
from agui_gateway.tests.test_gateway import (  # noqa: F401 - `env` is the autouse fixture
    AUTH, HAPPY, TOKEN, client, env, events, run_body, types,
)

USER, PASSWORD = "owner", "correct horse battery"
FAST_HASH = auth.hash_password(PASSWORD, iterations=1000)


@pytest.fixture
def login(monkeypatch):
    monkeypatch.setenv("AGUI_LOGIN_USER", USER)
    monkeypatch.setenv("AGUI_LOGIN_PASSWORD_HASH", FAST_HASH)
    monkeypatch.setenv("AGUI_SESSION_SECRET", "s" * 40)
    monkeypatch.setenv("AGUI_COOKIE_SECURE", "false")


def browser() -> TestClient:
    return TestClient(create_app(), base_url="http://crm.test", follow_redirects=False)


def sign_in(c: TestClient, password: str = PASSWORD, user: str = USER, **headers):
    return c.post("/login", data={"username": user, "password": password}, headers=headers)


# ---- hashing and cookies -------------------------------------------------------

def test_hash_roundtrip_and_format():
    h = auth.hash_password("pw-123456789012", iterations=1000)
    assert h.startswith("pbkdf2_sha256$1000$") and "pw-1234" not in h
    assert auth.verify_password("pw-123456789012", h)
    assert not auth.verify_password("pw-123456789013", h)
    assert not auth.verify_password("x", "garbage") and not auth.verify_password("x", "md5$1$a$b")


def test_session_cookie_is_signed_expires_and_dies_with_password_change(login, monkeypatch):
    cfg = auth.LoginConfig.from_env()
    value, max_age = auth.make_session(cfg, now=1000)
    assert max_age == 12 * 3600
    assert auth.session_user(cfg, value, now=1001) == USER
    assert auth.session_user(cfg, value, now=1000 + max_age + 1) == ""
    user, expiry, sig = value.split("|")
    assert auth.session_user(cfg, f"{user}|{int(expiry) + 999}|{sig}", now=1001) == ""
    assert auth.session_user(cfg, "nonsense", now=1001) == ""
    monkeypatch.setenv("AGUI_LOGIN_PASSWORD_HASH", auth.hash_password("new password!!", iterations=1000))
    assert auth.session_user(auth.LoginConfig.from_env(), value, now=1001) == ""


def test_login_disabled_without_long_secret(login, monkeypatch):
    monkeypatch.setenv("AGUI_SESSION_SECRET", "short")
    assert not auth.LoginConfig.from_env().enabled


# ---- the flow ----------------------------------------------------------------

def test_dashboard_redirects_to_login_until_signed_in(login):
    c = browser()
    r = c.get("/")
    assert r.status_code == 303 and r.headers["location"] == "/login"
    page = c.get("/login")
    assert page.status_code == 200 and 'action="/login"' in page.text
    assert "form-action 'self'" in page.headers["content-security-policy"]
    assert "<script" not in page.text


def test_sign_in_sets_strict_httponly_cookie_and_opens_dashboard(login):
    c = browser()
    r = sign_in(c)
    assert r.status_code == 303 and r.headers["location"] == "/"
    cookie = r.headers["set-cookie"]
    assert "HttpOnly" in cookie and "SameSite=strict" in cookie and "Path=/" in cookie
    assert PASSWORD not in cookie
    assert c.get("/").status_code == 200
    assert c.get("/session").json() == {"login_enabled": True, "user": USER}
    assert c.get("/login").headers["location"] == "/"


def test_secure_cookie_by_default(login, monkeypatch):
    monkeypatch.delenv("AGUI_COOKIE_SECURE")
    assert "Secure" in sign_in(browser()).headers["set-cookie"]


def test_session_cookie_runs_views_without_a_token(login, monkeypatch):
    monkeypatch.delenv("AGUI_GATEWAY_TOKEN")
    c = browser()
    assert c.post("/agui/marketing", json=run_body("status")).status_code == 401
    sign_in(c)
    evts = events(c.post("/agui/marketing", json=run_body("status"),
                         headers={"Accept": "text/event-stream"}))
    assert types(evts) == HAPPY


def test_cross_origin_cookie_run_is_refused(login):
    c = browser()
    sign_in(c)
    r = c.post("/agui/marketing", json=run_body("status"),
               headers={"Accept": "text/event-stream", "Origin": "https://evil.example"})
    assert r.status_code == 403
    assert sign_in(browser(), Origin="https://evil.example").status_code == 403


def test_browser_form_post_with_null_origin(login):
    """Chrome sends `Origin: null` for a form POST under a no-referrer policy; the browser's
    Sec-Fetch-Site then decides. This is the bug the first public login hit."""
    ok = sign_in(browser(), Origin="null", **{"Sec-Fetch-Site": "same-origin"})
    assert ok.status_code == 303 and ok.headers["location"] == "/"
    for site in ("cross-site", "same-site", None):
        headers = {"Origin": "null", **({"Sec-Fetch-Site": site} if site else {})}
        assert sign_in(browser(), **headers).status_code == 403, site


def test_login_page_lets_the_browser_send_its_origin(login):
    assert browser().get("/login").headers["referrer-policy"] == "same-origin"


def test_wrong_password_and_lockout(login):
    c = browser()
    for _ in range(auth.PER_CLIENT_FAILURES - 1):
        assert sign_in(c, "nope").headers["location"] == "/login?e=bad"
    assert sign_in(c, "nope").headers["location"] == "/login?e=locked"
    # locked even with the right password now
    assert sign_in(c).headers["location"] == "/login?e=locked"
    assert c.get("/session").json()["user"] == ""
    assert "Too many wrong attempts" in c.get("/login?e=locked").text


def test_lockout_is_per_client_via_cloudflare_header(login):
    c = browser()
    for _ in range(auth.PER_CLIENT_FAILURES):
        sign_in(c, "nope", **{"CF-Connecting-IP": "203.0.113.9"})
    assert sign_in(c, **{"CF-Connecting-IP": "198.51.100.7"}).headers["location"] == "/"


def test_wrong_username_is_rejected(login):
    assert sign_in(browser(), user="admin").headers["location"] == "/login?e=bad"


def test_login_message_never_echoes_input(login):
    page = browser().get("/login?e=<script>alert(1)</script>").text
    assert "<script>alert" not in page and "login-msg" not in page


def test_logout_clears_cookie(login):
    c = browser()
    sign_in(c)
    r = c.post("/logout")
    assert r.headers["location"] == "/login?e=out"
    assert c.get("/session").json()["user"] == ""


def test_login_off_says_so_and_token_mode_still_works():
    page = browser().get("/login").text
    assert "not configured" in page
    assert sign_in(browser()).headers["location"] == "/login?e=off"
    assert browser().get("/").status_code == 200  # token mode: page, then token field


# ---- export download -------------------------------------------------------------

@pytest.fixture
def crm(monkeypatch, tmp_path):
    from crm.build import build
    from crm.tests.test_build import T0, T1, Funnel
    out = tmp_path / "crm.sqlite3"
    for brand, app in (("kegeldoc", "kegeldoc_app"), ("routinelab", "funnel_app")):
        (tmp_path / brand).mkdir()
        f = Funnel(tmp_path / brand, app=app)
        f.response("v1", T0, email="ana@x.io")
        f.event("v1", T1, "checkout_viewed")
        build(brand, f.responses, f.billing, out, now=T1)
    monkeypatch.setenv("CRM_DB_PATH", str(out))
    return out


def test_export_needs_auth(crm):
    assert browser().get("/export.csv?brand=routinelab&stages=checkout_started").status_code == 401


def test_export_download_with_session(login, crm):
    c = browser()
    sign_in(c)
    r = c.get("/export.csv?brand=routinelab&stages=checkout_started")
    assert r.status_code == 200 and r.headers["content-type"].startswith("text/csv")
    assert r.headers["content-disposition"].startswith('attachment; filename="routinelab-')
    assert r.headers["cache-control"] == "no-store"
    assert r.text.splitlines() == ["email", hashlib.sha256(b"ana@x.io").hexdigest()]


def test_export_kegeldoc_filename_flags_health(crm):
    r = client().get("/export.csv?brand=kegeldoc&stages=checkout_started",
                     headers={"Authorization": f"Bearer {TOKEN}"})
    assert 'filename="kegeldoc-SENSITIVE-HEALTH-' in r.headers["content-disposition"]


@pytest.mark.parametrize("query", ["brand=acme&stages=lead", "brand=kegeldoc&stages=disputed",
                                   "brand=kegeldoc&stages="])
def test_export_bad_input_is_400(crm, query):
    r = client().get(f"/export.csv?{query}", headers={"Authorization": f"Bearer {TOKEN}"})
    assert r.status_code == 400


def test_audience_view_previews_with_download_path(crm):
    evts = events(client().post("/agui/crm", json=run_body(
        "audience brand=kegeldoc stages=checkout_started"), headers=AUTH))
    assert types(evts) == HAPPY
    data = evts[2]["snapshot"]["data"]
    assert data["rows"] == 1 and data["sensitive"] is True and "health" in data["warning"]
    assert data["download"] == "/export.csv?brand=kegeldoc&stages=checkout_started"
    assert "ana@x.io" not in str(evts)
    assert "Under Meta's 100-person minimum" in evts[4]["delta"]


# ---- set_password ------------------------------------------------------------------

def test_set_password_writes_hash_only(tmp_path, monkeypatch):
    env = tmp_path / ".env"
    env.write_text("AGUI_GATEWAY_TOKEN=keep-me\n# AGUI_LOGIN_USER=commented\n")
    answers = iter([PASSWORD, PASSWORD])
    monkeypatch.setattr(set_password.getpass, "getpass", lambda prompt="": next(answers))
    monkeypatch.setattr(set_password, "hash_password",
                        lambda pw: auth.hash_password(pw, iterations=1000))
    assert set_password.main(["--env", str(env), "--user", USER]) == 0
    text = env.read_text()
    assert PASSWORD not in text and "AGUI_GATEWAY_TOKEN=keep-me" in text
    assert f"AGUI_LOGIN_USER={USER}" in text and "# AGUI_LOGIN_USER=commented" in text
    assert "AGUI_LOGIN_PASSWORD_HASH=pbkdf2_sha256$1000$" in text
    secret = [l for l in text.splitlines() if l.startswith("AGUI_SESSION_SECRET=")][0]
    assert len(secret.split("=", 1)[1]) >= 32
    assert oct(env.stat().st_mode & 0o777) == "0o600"
    # a second run keeps the session secret
    answers = iter([PASSWORD, PASSWORD])
    assert set_password.main(["--env", str(env), "--user", USER]) == 0
    assert secret in env.read_text()


def test_set_password_refuses_short_or_mismatched(tmp_path, monkeypatch):
    env = tmp_path / ".env"
    for pair in (["short", "short"], [PASSWORD, PASSWORD + "x"]):
        answers = iter(pair)
        monkeypatch.setattr(set_password.getpass, "getpass", lambda prompt="": next(answers))
        assert set_password.main(["--env", str(env), "--user", USER]) == 1
    assert not env.exists()
