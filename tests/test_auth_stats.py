"""Tes autentikasi wajib (JWT Supabase HS256), umur login, kepemilikan sesi, refleksi, pause, dan statistik."""
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient

from app.api.stats import compute_stats
from app.core.config import get_settings
from app.main import app
from app.schemas.models import SessionListItem
from tests.conftest import SECRET, make_token

ANON = {"Authorization": ""}  # menimpa token default TestClient = tanpa login
CFG = {"configured_study_seconds": 60, "configured_break_seconds": 60}


def token(sub: str, **kw) -> dict:
    return {"Authorization": f"Bearer {make_token(sub, **kw)}"}


@pytest.fixture
def client(monkeypatch):
    s = get_settings()
    monkeypatch.setattr(s, "supabase_jwt_secret", SECRET)
    with TestClient(app) as c:
        yield c


def make(c, headers=None, **extra) -> str:
    r = c.post("/sessions", json={**CFG, **extra}, headers=headers or {})
    assert r.status_code == 201, r.text
    return r.json()["id"]


def test_me_reports_identity(client):
    assert client.get("/me", headers=ANON).status_code == 401
    r = client.get("/me", headers=token("user-a")).json()
    assert r["authenticated"] and r["user_id"] == "user-a" and r["auth_enabled"]
    assert r["session_expires_at"] is None  # token uji tanpa klaim amr


def test_invalid_expired_or_wrong_audience_tokens_are_rejected(client):
    for h in (token("u", secret="x" * 40), token("u", exp_in=-10), token("u", aud="anon"), {"Authorization": "Bearer garbage"}):
        assert client.get("/me", headers=h).status_code == 401


def test_small_future_iat_clock_skew_is_accepted_but_large_future_rejected(client):
    import jwt as pyjwt
    import time as _time
    from tests.conftest import SECRET

    now = int(_time.time())
    skew_ok = pyjwt.encode({"sub": "u-skew", "aud": "authenticated", "iat": now + 15, "exp": now + 3600}, SECRET, algorithm="HS256")
    assert client.get("/me", headers={"Authorization": f"Bearer {skew_ok}"}).status_code == 200

    skew_bad = pyjwt.encode({"sub": "u-skew", "aud": "authenticated", "iat": now + 120, "exp": now + 3600}, SECRET, algorithm="HS256")
    assert client.get("/me", headers={"Authorization": f"Bearer {skew_bad}"}).status_code == 401


def test_login_is_required_everywhere_no_guest_mode(client):
    sid = make(client, token("u1"))
    for method, url in (("post", "/sessions"), ("get", "/sessions"), ("get", "/stats?days=7"), ("get", "/me"),
                        ("post", f"/sessions/{sid}/blocks"), ("get", f"/sessions/{sid}/summary"),
                        ("post", f"/sessions/{sid}/predict")):
        r = getattr(client, method)(url, headers=ANON, **({"json": CFG} if url == "/sessions" and method == "post" else {}))
        assert r.status_code == 401, (method, url, r.status_code)
    assert client.get("/health", headers=ANON).status_code == 200  # health tetap publik


def test_auth_not_configured_returns_503(client, monkeypatch):
    s = get_settings()
    monkeypatch.setattr(s, "supabase_jwt_secret", "")
    monkeypatch.setattr(s, "supabase_url", "")
    assert client.get("/me").status_code == 503


def test_login_session_expires_after_max_age_even_if_token_is_fresh(client):
    ok = token("age", login_ago=3600)  # login 1 jam lalu, batas 12 jam
    old = token("age", login_ago=13 * 3600)  # access token baru direfresh, tetapi login sudah 13 jam lalu
    r = client.get("/me", headers=ok)
    assert r.status_code == 200 and r.json()["session_expires_at"]
    r = client.get("/me", headers=old)
    assert r.status_code == 401 and "login ulang" in r.json()["detail"]


def test_login_age_limit_can_be_disabled(client, monkeypatch):
    monkeypatch.setattr(get_settings(), "session_max_hours", 0)
    assert client.get("/me", headers=token("age", login_ago=999 * 3600)).status_code == 200


def test_sessions_are_private_to_their_owner(client):
    a, b = token("owner-a"), token("owner-b")
    sid = make(client, a, title="Thesis")
    assert client.post(f"/sessions/{sid}/blocks", headers=a).status_code == 201
    for h in (b,):  # pengguna lain: 404, bukan 403
        assert client.post(f"/sessions/{sid}/blocks", headers=h).status_code == 404
        assert client.get(f"/sessions/{sid}/summary", headers=h).status_code == 404
        assert client.post(f"/sessions/{sid}/end", headers=h).status_code == 404
    assert client.get(f"/sessions/{sid}/summary", headers=a).json()["title"] == "Thesis"


def test_history_is_per_user(client):
    mine = make(client, token("hist-a"))
    theirs = make(client, token("hist-b"))
    ids_a = {i["id"] for i in client.get("/sessions?limit=100", headers=token("hist-a")).json()["items"]}
    assert mine in ids_a and theirs not in ids_a


def test_title_validation_and_defaults(client):
    assert client.post("/sessions", json={**CFG, "title": ""}).status_code == 422
    assert client.post("/sessions", json={**CFG, "title": "x" * 81}).status_code == 422
    r = client.post("/sessions", json=CFG).json()
    assert r["title"] == "Study Session" and r["mandatory_break"] is True


def test_reflection_is_saved_and_validated(client):
    h = token("refl")
    sid = make(client, h)
    client.post(f"/sessions/{sid}/end", json={"reason": "MANUAL"}, headers=h)
    assert client.post(f"/sessions/{sid}/reflection", json={"mood": "great"}, headers=h).status_code == 422
    assert client.post(f"/sessions/{sid}/reflection", json={"mood": "good"}, headers=h).json()["reflection"] == "good"
    assert client.get(f"/sessions/{sid}/summary", headers=h).json()["reflection"] == "good"
    item = next(i for i in client.get("/sessions", headers=h).json()["items"] if i["id"] == sid)
    assert item["reflection"] == "good"
    assert client.post(f"/sessions/{sid}/reflection", json={"mood": "okay"}, headers=token("other")).status_code == 404


def test_manual_pause_then_resume(client):
    sid = make(client)  # memakai token default TestClient
    bid = client.post(f"/sessions/{sid}/blocks").json()["id"]
    assert client.post(f"/sessions/{sid}/blocks/{bid}/pause").json()["timer_paused"] is True
    assert client.post(f"/sessions/{sid}/blocks/{bid}/resume").json()["timer_paused"] is False
    events = [e["event_type"] for e in client.get(f"/sessions/{sid}/summary").json()["events"]]
    assert "PAUSED_BY_USER" in events
    assert client.post(f"/sessions/{sid}/blocks/nope/pause").status_code == 404


def _item(days_ago: int, study_min: int, alerts: int = 0, drowsy_s: int = 0, mood: str | None = None) -> SessionListItem:
    started = datetime(2026, 10, 30, 10, tzinfo=timezone.utc) - timedelta(days=days_ago)
    return SessionListItem(id=f"s{days_ago}{study_min}", status="ENDED", started_at=started, ended_at=started, end_reason="MANUAL",
                           total_study_seconds=study_min * 60, total_break_seconds=300, estimated_drowsy_seconds=drowsy_s,
                           blink_count=0, yawn_count=0, eye_closure_count=0, alert_1_count=alerts, alert_2_count=0, reflection=mood)


def test_stats_totals_per_day_streak_and_insight():
    now = datetime(2026, 10, 30, 12, tzinfo=timezone.utc)
    items = [_item(0, 25), _item(0, 30, alerts=2, drowsy_s=300, mood="good"), _item(1, 20), _item(2, 40), _item(20, 99)]
    st = compute_stats(items, 14, now)
    assert st.sessions == 4 and st.total_focus_seconds == (25 + 30 + 20 + 40) * 60  # sesi 20 hari lalu di luar jendela
    assert st.current_streak_days == 3 and st.alerts == 2 and st.mood_counts == {"good": 1}
    assert len(st.per_day) == 14 and st.per_day[-1].focus_minutes == 55 and st.per_day[-1].sessions == 2
    assert st.per_day[0].focus_minutes == 0
    assert compute_stats([], 7, now).insight.startswith("No sessions yet")


def test_stats_endpoint_is_per_user(client):
    h = token("stats-user")
    sid = make(client, h)
    client.post(f"/sessions/{sid}/end", json={"reason": "MANUAL"}, headers=h)
    mine = client.get("/stats?days=7", headers=h).json()
    assert mine["sessions"] == 1 and len(mine["per_day"]) == 7
    assert client.get("/stats?days=7", headers=token("nobody")).json()["sessions"] == 0
    assert client.get("/stats?days=3", headers=token("nobody")).status_code == 422


def test_detect_endpoint_is_disabled_by_default_and_returns_boxes_when_enabled(client, monkeypatch):
    img = {"image_b64": "AAAA"}
    assert client.post("/detect", json=img).status_code == 404
    monkeypatch.setattr(get_settings(), "enable_detect", True)
    r = client.post("/detect", json=img)
    assert r.status_code == 200 and isinstance(r.json()["detections"], list)
    assert client.post("/detect", json={"image_b64": "AAAA", "imgsz": 50}).status_code == 422


def test_history_includes_soundtrack(client):
    h = token("music-fan")
    sid = make(client, h, soundtrack="Ambient Rain")
    item = next(i for i in client.get("/sessions", headers=h).json()["items"] if i["id"] == sid)
    assert item["soundtrack"] == "Ambient Rain"
