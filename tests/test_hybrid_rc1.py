"""TDD suite untuk integrasi EYVA Hybrid RC1 (`eyva-hybrid-v1-rc1`).

Mencakup:
- Parsing `mar` (float, null, invalid) & `hybrid_release` di RemoteInference.
- Penanganan HTTP 401, 408, 413 (server & >5 MiB lokal), 415, 422, serta 503 + Retry-After cooldown (skip frame basi).
- Fusi mulut RC1 di TemporalTracker (`yawn` valid hanya bila YOLO `yawn` DAN `mar >= mar_threshold`, aman saat `mar is None`).
- Konfigurasi RC1 di Settings (`model/engine_config.json`).
- Eksposur `url` & `hybrid_release` di `/health` tanpa pernah membocorkan `MODEL_API_KEY`.
- Isolasi state antar dua sesi paralel dan kompatibilitas kontrak `PredictResponse` untuk `eyva-frontend`.
"""
import base64
import httpx
import pytest
from fastapi.testclient import TestClient

from app.core.config import Settings
from app.main import app
from app.schemas.models import Detection
from app.services.inference import InferenceResult, RemoteInference, predict_frame
from app.services.temporal import TemporalTracker
from tests.conftest import make_token

SAMPLE_JPEG = b"\xff\xd8\xff\xe0\x00\x10JFIF\x00\x01\x01\x01\x00`\x00`\x00\x00"


def test_rc1_settings_defaults_match_engine_config():
    s = Settings()
    assert s.temporal_min_confidence == pytest.approx(0.65)
    assert s.mouth_min_confidence == pytest.approx(0.45)
    assert s.temporal_ambiguity_margin == pytest.approx(0.12)
    assert s.temporal_window_s == pytest.approx(3.0)
    assert s.temporal_min_samples == 3
    assert s.temporal_min_span_s == pytest.approx(0.7)
    assert s.temporal_majority == pytest.approx(0.65)
    assert s.temporal_max_gap_s == pytest.approx(3.5)
    assert s.eye_closed_limit_s == pytest.approx(10.0)
    assert s.yawn_window_s == pytest.approx(600.0)
    assert s.yawn_count_trigger == 4
    assert s.yawn_min_seconds == pytest.approx(1.0)
    assert s.yawn_max_seconds == pytest.approx(12.0)
    assert s.yawn_cooldown_seconds == pytest.approx(8.0)
    assert s.yawn_recent_seconds == pytest.approx(8.0)
    assert s.mar_threshold == pytest.approx(0.3180591656931752)
    assert s.hybrid_max_gap_s == pytest.approx(2.0)
    assert s.debug_inference is False


def test_remote_predict_frame_parses_mar_float_null_and_hybrid_release():
    payloads = [
        {
            "model_version": "ssa-yolo11n-v2",
            "hybrid_release": "eyva-hybrid-v1-rc1",
            "image_width": 640,
            "image_height": 480,
            "detections": [
                {"class_id": 3, "class_name": "yawn", "confidence": 0.88, "bbox_xyxy": [64, 48, 320, 240]},
            ],
            "mar": 0.412,
        },
        {
            "model_version": "ssa-yolo11n-v2",
            "hybrid_release": "eyva-hybrid-v1-rc1",
            "image_width": 640,
            "image_height": 480,
            "detections": [],
            "mar": None,
        },
        {
            "model_version": "ssa-yolo11n-v2",
            "hybrid_release": "eyva-hybrid-v1-rc1",
            "image_width": 640,
            "image_height": 480,
            "detections": [],
            "mar": -0.5,  # nilai negatif tidak valid -> dinormalisasi ke None
        },
    ]
    idx = {"i": 0}

    def handler(req: httpx.Request) -> httpx.Response:
        body = payloads[idx["i"]]
        idx["i"] += 1
        return httpx.Response(200, json=body)

    engine = RemoteInference(
        api_url="https://model-staging.example.com",
        api_key="NEVER_EXPOSE_THIS_STAGING_KEY_1234567890",
        client=httpx.Client(transport=httpx.MockTransport(handler)),
    )

    r1 = predict_frame(engine, SAMPLE_JPEG)
    assert isinstance(r1, InferenceResult)
    assert r1.mar == pytest.approx(0.412)
    assert r1.hybrid_release == "eyva-hybrid-v1-rc1"
    assert r1.model_version == "ssa-yolo11n-v2"
    assert len(r1.detections) == 1
    assert r1.detections[0].label == "yawn"
    assert r1.detections[0].bbox == pytest.approx([0.1, 0.1, 0.5, 0.5])

    r2 = predict_frame(engine, SAMPLE_JPEG)
    assert r2.mar is None
    assert r2.hybrid_release == "eyva-hybrid-v1-rc1"
    assert r2.detections == []

    # predict() lama tetap mengembalikan list[Detection] untuk kompatibilitas POST /detect
    dets_legacy = engine.predict(SAMPLE_JPEG)
    assert dets_legacy == []

    info = engine.info()
    assert info["url"] == "https://model-staging.example.com"
    assert info["hybrid_release"] == "eyva-hybrid-v1-rc1"
    assert info["model_version"] == "ssa-yolo11n-v2"
    assert "NEVER_EXPOSE_THIS_STAGING_KEY_1234567890" not in str(info)
    assert "api_key" not in info


def test_remote_503_respects_retry_after_and_skips_stale_frames():
    now = {"t": 100.0}
    calls = {"n": 0}

    def handler(req: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        if calls["n"] == 1:
            return httpx.Response(503, text="Model busy", headers={"Retry-After": "2"})
        return httpx.Response(
            200,
            json={
                "model_version": "ssa-yolo11n-v2",
                "hybrid_release": "eyva-hybrid-v1-rc1",
                "image_width": 640,
                "image_height": 480,
                "detections": [{"class_id": 1, "class_name": "eye_open", "confidence": 0.91, "bbox_xyxy": [0, 0, 64, 48]}],
                "mar": 0.18,
            },
        )

    engine = RemoteInference(
        api_url="https://model-staging.example.com",
        api_key="staging-test-key",
        client=httpx.Client(transport=httpx.MockTransport(handler)),
        clock=lambda: now["t"],
    )

    # Frame 1 -> 503 dengan Retry-After: 2 dtk
    r1 = engine.predict_frame(SAMPLE_JPEG)
    assert r1.detections == []
    assert r1.skipped_reason == "503_busy"
    assert calls["n"] == 1

    # Frame 2 & 3 masih dalam jendela cooldown (< 102.0) -> di-skip tanpa request jaringan!
    now["t"] = 100.7
    r2 = engine.predict_frame(SAMPLE_JPEG)
    assert r2.detections == []
    assert r2.skipped_reason == "retry_after_cooldown"
    assert calls["n"] == 1

    now["t"] = 101.9
    r3 = engine.predict_frame(SAMPLE_JPEG)
    assert r3.skipped_reason == "retry_after_cooldown"
    assert calls["n"] == 1

    # Frame 4 setelah cooldown lewat (>= 102.0) -> diproses normal
    now["t"] = 102.1
    r4 = engine.predict_frame(SAMPLE_JPEG)
    assert calls["n"] == 2
    assert r4.skipped_reason is None
    assert len(r4.detections) == 1
    assert r4.mar == pytest.approx(0.18)


@pytest.mark.parametrize(
    ("status_code", "expected_reason"),
    [
        (401, "401_unauthorized"),
        (408, "408_timeout"),
        (413, "413_too_large"),
        (415, "415_unsupported_media"),
        (422, "422_invalid_image"),
    ],
)
def test_remote_handles_handoff_http_statuses(status_code: int, expected_reason: str):
    engine = RemoteInference(
        api_url="https://model-staging.example.com",
        api_key="staging-test-key",
        client=httpx.Client(transport=httpx.MockTransport(lambda req: httpx.Response(status_code, text="err"))),
    )
    res = engine.predict_frame(SAMPLE_JPEG)
    assert res.detections == []
    assert res.mar is None
    assert res.skipped_reason == expected_reason


def test_remote_skips_oversized_payload_locally_before_network():
    called = {"n": 0}

    def handler(req: httpx.Request) -> httpx.Response:
        called["n"] += 1
        return httpx.Response(200, json={"detections": []})

    engine = RemoteInference(
        api_url="https://model-staging.example.com",
        api_key="staging-test-key",
        client=httpx.Client(transport=httpx.MockTransport(handler)),
    )
    oversized = SAMPLE_JPEG + (b"\x00" * (5 * 1024 * 1024 + 10))
    res = engine.predict_frame(oversized)
    assert res.detections == []
    assert res.skipped_reason == "413_too_large"
    assert called["n"] == 0


def test_temporal_mar_fusion_suppresses_reading_false_positive_and_counts_real_yawn():
    s = Settings()
    tracker = TemporalTracker(s)

    eye_open = Detection(label="eye_open", confidence=0.92)
    yolo_yawn = Detection(label="yawn", confidence=0.89)
    yolo_no_yawn = Detection(label="no_yawn", confidence=0.90)

    # 1) Membaca / berbicara: YOLO mendeteksi `yawn`, tetapi MAR rendah (0.21 < 0.318) -> BUKAN yawn!
    t = 0.0
    for _ in range(12):
        t = round(t + 0.25, 3)
        fs = tracker.update(t, [eye_open, yolo_yawn], mar=0.21)
        assert fs.yawning is False
    assert tracker.yawn_count == 0

    # 2) `mar is None` dengan YOLO `yawn` lemah (< 0.70) setelah MAR teramati: tetap netral & tidak dihitung palsu
    weak_yawn = Detection(label="yawn", confidence=0.58)
    for _ in range(10):
        t = round(t + 0.25, 3)
        fs = tracker.update(t, [eye_open, weak_yawn], mar=None)
        assert fs.yawning is False
    assert tracker.yawn_count == 0

    # 3) Menguap sungguhan: YOLO `yawn` + MAR tinggi (0.42 >= 0.318) kontinu dengan step 0.25s (<= 0.35s) selama >= 2.0s
    for _ in range(10):  # 10 step -> span 2.25s >= 2.0s
        t = round(t + 0.25, 3)
        fs = tracker.update(t, [eye_open, yolo_yawn], mar=0.42)
    assert tracker.yawn_count == 1
    assert fs.yawn_recent is True

    # 4) Selama mulut belum menutup & masih dalam cooldown 8 detik, tidak dihitung ganda
    for _ in range(6):
        t = round(t + 0.25, 3)
        tracker.update(t, [eye_open, yolo_yawn], mar=0.45)
    assert tracker.yawn_count == 1

    # Mulut menutup (MAR turun di bawah threshold) + lewat cooldown 8 detik -> siap menghitung yawn berikutnya
    t = round(t + 0.25, 3)
    tracker.update(t, [eye_open, yolo_no_yawn], mar=0.15)
    t = round(t + 8.5, 3)
    for _ in range(10):
        t = round(t + 0.25, 3)
        tracker.update(t, [eye_open, yolo_yawn], mar=0.44)
    assert tracker.yawn_count == 2


def test_health_exposes_remote_url_and_hybrid_release_without_secret():
    secret = "TOP_SECRET_STAGING_MODEL_KEY_DO_NOT_LEAK_999"

    def handler(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/health":
            return httpx.Response(
                200,
                json={"status": "ok", "model_version": "ssa-yolo11n-v2", "hybrid_release": "eyva-hybrid-v1-rc1"},
            )
        return httpx.Response(200, json={"detections": [], "mar": None, "hybrid_release": "eyva-hybrid-v1-rc1"})

    engine = RemoteInference(
        api_url="https://model-staging.up.railway.app",
        api_key=secret,
        client=httpx.Client(transport=httpx.MockTransport(handler)),
    )
    engine.probe_health()

    with TestClient(app) as c:
        prev_engine = app.state.engine
        app.state.engine = engine
        try:
            res = c.get("/health", headers={"Authorization": ""})
            assert res.status_code == 200
            raw_text = res.text
            body = res.json()
            assert secret not in raw_text
            assert body["inference"]["backend"] == "remote"
            assert body["inference"]["url"] == "https://model-staging.up.railway.app"
            assert body["inference"]["hybrid_release"] == "eyva-hybrid-v1-rc1"
            assert body["inference"]["model_version"] == "ssa-yolo11n-v2"
        finally:
            app.state.engine = prev_engine


def test_two_concurrent_sessions_keep_isolated_hybrid_state(monkeypatch):
    # Sesi A mengirim frame menguap valid (MAR=0.45), Sesi B mengirim frame membaca (MAR=0.19)
    MARKER_A = b"\xff\xd8\xff\xe0SESSION_A"
    MARKER_B = b"\xff\xd8\xff\xe0SESSION_B"

    def handler(req: httpx.Request) -> httpx.Response:
        raw = req.read()
        is_a = MARKER_A in raw
        return httpx.Response(
            200,
            json={
                "model_version": "ssa-yolo11n-v2",
                "hybrid_release": "eyva-hybrid-v1-rc1",
                "image_width": 640,
                "image_height": 480,
                "detections": [
                    {"class_id": 1, "class_name": "eye_open", "confidence": 0.93, "bbox_xyxy": [50, 50, 150, 100]},
                    {"class_id": 3, "class_name": "yawn", "confidence": 0.90, "bbox_xyxy": [100, 150, 220, 260]},
                ],
                "mar": 0.45 if is_a else 0.19,
            },
        )

    fake_clock = {"t": 1000.0}
    monkeypatch.setattr("app.api.predict.mono", lambda: fake_clock["t"])

    engine = RemoteInference(
        api_url="https://model-staging.example.com",
        api_key="staging-test-key",
        client=httpx.Client(transport=httpx.MockTransport(handler)),
    )

    headers_a = {"Authorization": f"Bearer {make_token('student-a')}"}
    headers_b = {"Authorization": f"Bearer {make_token('student-b')}"}
    b64_a = base64.b64encode(MARKER_A).decode("ascii")
    b64_b = base64.b64encode(MARKER_B).decode("ascii")

    with TestClient(app) as c:
        prev_engine = app.state.engine
        app.state.engine = engine
        try:
            sid_a = c.post("/sessions", json={"configured_study_seconds": 1500, "configured_break_seconds": 300}, headers=headers_a).json()["id"]
            c.post(f"/sessions/{sid_a}/blocks", headers=headers_a)

            sid_b = c.post("/sessions", json={"configured_study_seconds": 1500, "configured_break_seconds": 300}, headers=headers_b).json()["id"]
            c.post(f"/sessions/{sid_b}/blocks", headers=headers_b)

            resp_a = resp_b = None
            for _ in range(10):
                fake_clock["t"] = round(fake_clock["t"] + 0.25, 3)
                resp_a = c.post(f"/sessions/{sid_a}/predict", json={"image_b64": b64_a}, headers=headers_a).json()
                resp_b = c.post(f"/sessions/{sid_b}/predict", json={"image_b64": b64_b}, headers=headers_b).json()

            assert resp_a is not None and resp_b is not None
            # Kontrak PredictResponse untuk eyva-frontend tetap utuh & state terpisah per sesi
            assert resp_a["session_id"] == sid_a
            assert resp_a["yawn_count"] == 1
            assert resp_a["face_detected"] is True

            assert resp_b["session_id"] == sid_b
            assert resp_b["yawn_count"] == 0
            assert resp_b["face_detected"] is True
        finally:
            app.state.engine = prev_engine
