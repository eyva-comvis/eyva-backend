"""Regression suite TDD untuk bug deteksi menguap (yawn) pada polling HTTP web (~0.8-1.4 dtk/frame)."""
import base64
import logging

import httpx
import pytest
from fastapi.testclient import TestClient

from app.core.config import Settings
from app.main import app
from app.schemas.models import Detection, DrowsinessStatus
from app.services.decision_engine import decide
from app.services.inference import RemoteInference
from app.services.temporal import TemporalTracker
from tests.conftest import make_token

SAMPLE_JPEG = b"\xff\xd8\xff\xe0\x00\x10JFIF_SECRET_IMAGE_BYTES_DO_NOT_LOG"


def test_web_polling_real_yawn_counts_and_sets_possible_drowsiness(monkeypatch):
    """5a: Jeda polling HTTP nyata (0.9s - 1.2s) selama ~2 detik (`yawn` + `mar >= 0.32`)
    wajib menaikkan `yawn_count` menjadi 1 dan mengembalikan `POSSIBLE_DROWSINESS`.
    Termasuk deteksi `yawn` pada frame webcam terkompresi (conf ~0.55).
    """
    frames = [
        # Frame 1 (t=10.0): mulai menguap, conf 0.56 (di antara 0.45..0.65), MAR 0.38 >= 0.318
        ([("eye_open", 0.91), ("head_straight", 0.88), ("yawn", 0.56)], 0.38),
        # Frame 2 (t=10.95, dt=0.95s): masih menguap
        ([("eye_open", 0.89), ("head_straight", 0.86), ("yawn", 0.61)], 0.43),
        # Frame 3 (t=12.10, dt=1.15s -> total span 2.10s >= yawn_min_seconds): puncak menguap
        ([("eye_open", 0.90), ("head_straight", 0.87), ("yawn", 0.58)], 0.41),
        # Frame 4 (t=13.05, dt=0.95s): mulut sudah menutup, tetapi yawn_recent masih aktif
        ([("eye_open", 0.93), ("head_straight", 0.90), ("no_yawn", 0.89)], 0.15),
    ]
    timestamps = [10.0, 10.95, 12.10, 13.05]
    idx = {"i": 0}
    fake_clock = {"t": timestamps[0]}
    monkeypatch.setattr("app.api.predict.mono", lambda: fake_clock["t"])

    def handler(req: httpx.Request) -> httpx.Response:
        dets, mar = frames[idx["i"]]
        idx["i"] += 1
        return httpx.Response(
            200,
            json={
                "model_version": "ssa-yolo11n-v2",
                "hybrid_release": "eyva-hybrid-v1-rc1",
                "image_width": 320,
                "image_height": 240,
                "detections": [
                    {"class_id": 0, "class_name": lbl, "confidence": conf, "bbox_xyxy": [10, 10, 100, 100]}
                    for lbl, conf in dets
                ],
                "mar": mar,
            },
        )

    engine = RemoteInference(
        api_url="https://model-staging.example.com",
        api_key="test-key-web-yawn",
        client=httpx.Client(transport=httpx.MockTransport(handler)),
    )
    headers = {"Authorization": f"Bearer {make_token('web-yawn-user')}"}
    b64_img = base64.b64encode(SAMPLE_JPEG).decode("ascii")

    with TestClient(app) as c:
        prev_engine = app.state.engine
        app.state.engine = engine
        try:
            sid = c.post(
                "/sessions",
                json={"configured_study_seconds": 1500, "configured_break_seconds": 300},
                headers=headers,
            ).json()["id"]
            sess = app.state.store.get(sid)
            sess.settings = Settings(eye_closure_seconds=1.5)
            sess.tracker = TemporalTracker(sess.settings)
            c.post(f"/sessions/{sid}/blocks", headers=headers)

            results = []
            for t in timestamps:
                fake_clock["t"] = t
                r = c.post(f"/sessions/{sid}/predict", json={"image_b64": b64_img}, headers=headers)
                assert r.status_code == 200
                results.append(r.json())

            # Frame 1 (t=10.0, 0.0s span): baru 1 frame, belum dikonfirmasi -> tetap NORMAL (anti false-positive)
            assert results[0]["status"] == "NORMAL"
            assert results[0]["yawn_count"] == 0

            # Frame 2 (t=10.95, 2 frame berturut-turut menguap): sudah terkonfirmasi -> POSSIBLE_DROWSINESS
            assert results[1]["status"] == "POSSIBLE_DROWSINESS"
            assert results[1]["drowsiness_score"] >= 25

            # Setelah ~2.1s menguap (Frame 3), yawn_count bertambah menjadi 1 & status POSSIBLE_DROWSINESS
            assert results[2]["yawn_count"] == 1
            assert results[2]["status"] == "POSSIBLE_DROWSINESS"
            assert results[2]["drowsiness_score"] >= 25

            # Sesaat setelah mulut menutup (Frame 4), yawn_recent menjaga status POSSIBLE_DROWSINESS
            assert results[3]["yawn_count"] == 1
            assert results[3]["status"] == "POSSIBLE_DROWSINESS"
            assert results[3]["drowsiness_score"] >= 25
        finally:
            app.state.engine = prev_engine


def test_yawn_count_trigger_four_yawns_in_ten_minutes_triggers_drowsy_need_rest():
    """5b: 4x menguap dalam jendela 10 menit (600s) wajib memicu `DROWSY_NEED_REST`."""
    s = Settings(eye_closure_seconds=1.5)
    tracker = TemporalTracker(s)
    eye_open = Detection(label="eye_open", confidence=0.92)
    yawn_det = Detection(label="yawn", confidence=0.80)
    closed_mouth = Detection(label="no_yawn", confidence=0.88)

    t = 0.0
    last_state = None
    for i in range(4):
        # 2 frame HTTP berjarak 1.1s (>= yawn_min_seconds=1.0s, <= hybrid_max_gap_s=2.0s)
        t = round(t + 1.0, 2)
        tracker.update(t, [eye_open, yawn_det], mar=0.40)
        t = round(t + 1.1, 2)
        last_state = tracker.update(t, [eye_open, yawn_det], mar=0.44)
        assert tracker.yawn_count == i + 1

        status, score = decide(last_state, s)
        if i < 3:
            assert status == DrowsinessStatus.POSSIBLE_DROWSINESS
            assert score >= 25
        else:
            assert last_state.yawn_triggered is True
            assert status == DrowsinessStatus.DROWSY_NEED_REST
            assert score >= 65

        # Tutup mulut & maju melewati cooldown 8s (masih jauh di dalam 600s)
        t = round(t + 1.0, 2)
        tracker.update(t, [eye_open, closed_mouth], mar=0.14)
        t = round(t + 10.0, 2)


def test_talking_low_mar_rejected_with_zero_yawn_and_normal_status():
    """5c: Berbicara/membaca (`yawn` dari YOLO tetapi `mar < mar_threshold`)
    wajib ditolak (`yawn_count == 0`, `yawning == False`, status `NORMAL`).
    """
    s = Settings(eye_closure_seconds=1.5)
    tracker = TemporalTracker(s)
    eye_open = Detection(label="eye_open", confidence=0.93)
    head_ok = Detection(label="head_straight", confidence=0.90)
    yolo_yawn = Detection(label="yawn", confidence=0.87)

    t = 0.0
    for step in (0.9, 1.0, 1.1, 0.95, 1.05, 1.0):
        t = round(t + step, 2)
        fs = tracker.update(t, [eye_open, head_ok, yolo_yawn], mar=0.22)
        status, score = decide(fs, s)
        assert fs.yawning is False
        assert tracker.yawn_count == 0
        assert status == DrowsinessStatus.NORMAL
        assert score == 0


def test_mar_none_dropout_and_legacy_endpoint_without_mar_still_detect_yawn():
    """5d:
    1) 1 frame `mar=None` di tengah menguap (landmark hilang sesaat) dalam batas `hybrid_max_gap_s`
       tidak mereset progres menguap.
    2) Endpoint lama / lokal yang tidak pernah mengirim `mar` (`mar=None` terus) tetap mendeteksi
       menguap secara berulang tanpa mati diam-diam.
    """
    s = Settings(eye_closure_seconds=1.5)

    # Skenario 1A: 1 frame `mar=None` netral (conf sedang) di antara dua frame hybrid valid
    tracker_dropout = TemporalTracker(s)
    eye_open = Detection(label="eye_open", confidence=0.92)
    no_yawn = Detection(label="no_yawn", confidence=0.90)
    strong_yawn = Detection(label="yawn", confidence=0.82)
    mid_yawn = Detection(label="yawn", confidence=0.55)

    tracker_dropout.update(0.0, [eye_open, no_yawn], mar=0.16)  # MAR tersedia di sesi ini
    tracker_dropout.update(1.0, [eye_open, strong_yawn], mar=0.39)  # mulai nguap
    tracker_dropout.update(1.7, [eye_open, mid_yawn], mar=None)  # 1 frame landmark hilang!
    fs_after = tracker_dropout.update(2.4, [eye_open, strong_yawn], mar=0.42)  # span 1.4s <= 2.0s
    assert tracker_dropout.yawn_count == 1
    assert decide(fs_after, s)[0] == DrowsinessStatus.POSSIBLE_DROWSINESS

    # Skenario 1B: 1 frame `mar=None` saat puncak nguap dengan YOLO `yawn` kuat >= 0.70
    tracker_peak = TemporalTracker(s)
    tracker_peak.update(0.0, [eye_open, no_yawn], mar=0.16)
    tracker_peak.update(1.0, [eye_open, strong_yawn], mar=0.38)
    fs_peak = tracker_peak.update(2.1, [eye_open, strong_yawn], mar=None)  # conf 0.82 >= 0.70
    assert tracker_peak.yawn_count == 1
    assert decide(fs_peak, s)[0] == DrowsinessStatus.POSSIBLE_DROWSINESS

    # Skenario 2: Endpoint lama tanpa dukungan `mar` sama sekali (`mar=None` di semua frame)
    tracker_legacy = TemporalTracker(s)
    tracker_legacy.update(0.0, [eye_open, mid_yawn], mar=None)
    fs_leg1 = tracker_legacy.update(1.1, [eye_open, mid_yawn], mar=None)
    assert tracker_legacy.yawn_count == 1
    assert decide(fs_leg1, s)[0] == DrowsinessStatus.POSSIBLE_DROWSINESS

    # Pastikan setelah mulut menutup (`no_yawn`) + lewat cooldown, yawn ke-2 tetap bisa dihitung!
    tracker_legacy.update(2.0, [eye_open, no_yawn], mar=None)
    tracker_legacy.update(11.0, [eye_open, mid_yawn], mar=None)
    tracker_legacy.update(12.2, [eye_open, mid_yawn], mar=None)
    assert tracker_legacy.yawn_count == 2


def test_railway_latency_spike_up_to_3_5s_preserves_temporal_continuity():
    """1: Jeda jaringan ~2.2s (> 1.5s lama, <= 3.5s baru) tidak mereset kontinuitas mata/kepala."""
    s = Settings(eye_closure_seconds=1.5)
    tracker = TemporalTracker(s)
    closed_eye = Detection(label="eye_closed", confidence=0.88)

    tracker.update(0.0, [closed_eye], mar=0.15)
    fs = tracker.update(2.2, [closed_eye], mar=0.15)
    assert fs.closed_seconds == pytest.approx(2.2)
    assert tracker.eye_closure_count == 1


def test_debug_inference_logs_concise_telemetry_without_secrets(monkeypatch, caplog):
    """4: Saat `debug_inference=True`, log memuat `dt`, `mar`, `label:conf`, `yawning`,
    `yawn_count`, `status`, dan `skipped_reason`, serta TIDAK pernah memuat image bytes / API key.
    """
    secret_key = "SUPER_SECRET_MODEL_KEY_NEVER_LOG_777"
    fake_clock = {"t": 50.0}
    monkeypatch.setattr("app.api.predict.mono", lambda: fake_clock["t"])

    calls = {"n": 0}

    def handler(req: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        if calls["n"] == 3:
            return httpx.Response(503, text="busy", headers={"Retry-After": "1"})
        return httpx.Response(
            200,
            json={
                "model_version": "ssa-yolo11n-v2",
                "hybrid_release": "eyva-hybrid-v1-rc1",
                "image_width": 320,
                "image_height": 240,
                "detections": [
                    {"class_id": 1, "class_name": "eye_open", "confidence": 0.91, "bbox_xyxy": [0, 0, 50, 50]},
                    {"class_id": 3, "class_name": "yawn", "confidence": 0.77, "bbox_xyxy": [10, 10, 80, 80]},
                ],
                "mar": 0.41,
            },
        )

    engine = RemoteInference(
        api_url="https://model-staging.example.com",
        api_key=secret_key,
        client=httpx.Client(transport=httpx.MockTransport(handler)),
        clock=lambda: fake_clock["t"],
    )
    headers = {"Authorization": f"Bearer {make_token('debug-log-user')}"}
    b64_img = base64.b64encode(SAMPLE_JPEG).decode("ascii")

    with TestClient(app) as c:
        prev_engine = app.state.engine
        app.state.engine = engine
        try:
            sid = c.post(
                "/sessions",
                json={"configured_study_seconds": 1500, "configured_break_seconds": 300},
                headers=headers,
            ).json()["id"]
            sess = app.state.store.get(sid)
            sess.settings = Settings(eye_closure_seconds=1.5, debug_inference=True)
            sess.tracker = TemporalTracker(sess.settings)
            c.post(f"/sessions/{sid}/blocks", headers=headers)

            with caplog.at_level(logging.INFO):
                fake_clock["t"] = 50.0
                c.post(f"/sessions/{sid}/predict", json={"image_b64": b64_img}, headers=headers)
                fake_clock["t"] = 51.0
                c.post(f"/sessions/{sid}/predict", json={"image_b64": b64_img}, headers=headers)
                fake_clock["t"] = 52.0
                c.post(f"/sessions/{sid}/predict", json={"image_b64": b64_img}, headers=headers)

            log_text = "\n".join(r.getMessage() for r in caplog.records)
            assert "dt=" in log_text
            assert "mar=0.41" in log_text or "mar=0.410" in log_text
            assert "yawn:0.77" in log_text
            assert "yawning=True" in log_text
            assert "yawn_count=" in log_text
            assert "status=POSSIBLE_DROWSINESS" in log_text
            assert "skipped_reason=503_busy" in log_text
            assert secret_key not in log_text
            assert b64_img not in log_text
            assert "SECRET_IMAGE_BYTES" not in log_text
        finally:
            app.state.engine = prev_engine


def test_focused_blink_with_ambiguous_eye_frame_never_fakes_continuous_closure():
    """Kedipan normal + 1 frame mata ambigu (`unknown`) + kedipan berikutnya TIDAK boleh menyambung
    durasi `_closed_since` menjadi penutupan mata 2 detik palsu.
    """
    s = Settings(eye_closure_seconds=1.5)
    tracker = TemporalTracker(s)
    head_ok = Detection(label="head_straight", confidence=0.88)
    no_yawn = Detection(label="no_yawn", confidence=0.76)

    # Frame 1 (t=0.0): kedipan alami tertangkap kamera
    fs1 = tracker.update(0.0, [head_ok, no_yawn, Detection(label="eye_closed", confidence=0.80)], mar=0.06)
    assert decide(fs1, s)[0] == DrowsinessStatus.NORMAL

    # Frame 2 (t=1.0): mata terbuka melihat layar bawah -> skor ambigu (eye_state == "unknown")
    fs2 = tracker.update(
        1.0,
        [head_ok, no_yawn, Detection(label="eye_open", confidence=0.72), Detection(label="eye_closed", confidence=0.68)],
        mar=0.06,
    )
    assert decide(fs2, s)[0] == DrowsinessStatus.NORMAL

    # Frame 3 (t=2.0): kedipan alami kedua -> harus mulai ulang dari 0.0s, bukan 2.0s!
    fs3 = tracker.update(2.0, [head_ok, no_yawn, Detection(label="eye_closed", confidence=0.80)], mar=0.06)
    status3, score3 = decide(fs3, s)
    assert fs3.closed_seconds == pytest.approx(0.0)
    assert status3 == DrowsinessStatus.NORMAL
    assert score3 == 0


def test_borderline_low_conf_eye_closed_and_head_dropped_ignored_while_focused():
    """Deteksi mata/kepala borderline (0.50..0.64, di bawah RC1 0.65) saat melirik layar laptop
    harus diabaikan agar fokus normal tidak memicu POSSIBLE_DROWSINESS.
    """
    s = Settings(eye_closure_seconds=1.5)
    tracker = TemporalTracker(s)
    no_yawn = Detection(label="no_yawn", confidence=0.78)

    for t in (0.0, 1.0, 2.0, 3.0):
        fs = tracker.update(
            t,
            [
                no_yawn,
                Detection(label="eye_closed", confidence=0.58),
                Detection(label="head_dropped", confidence=0.57),
            ],
            mar=0.07,
        )
        status, score = decide(fs, s)
        assert fs.eye_closed is False
        assert fs.head_dropped is False
        assert status == DrowsinessStatus.NORMAL
        assert score == 0


def test_brief_downward_glance_stays_normal_while_sustained_closure_triggers():
    """Lirikan ke keyboard/catatan <0.95s tetap NORMAL; pejam >=1.0s -> POSSIBLE_DROWSINESS; >=1.5s -> DROWSY_NEED_REST."""
    s = Settings(eye_closure_seconds=1.5)
    tracker = TemporalTracker(s)
    head_ok = Detection(label="head_straight", confidence=0.89)
    closed = Detection(label="eye_closed", confidence=0.85)

    fs0 = tracker.update(0.0, [head_ok, closed], mar=0.06)
    assert decide(fs0, s)[0] == DrowsinessStatus.NORMAL

    # 0.80s: masih bisa kedipan lambat / melirik catatan -> tetap NORMAL
    fs_brief = tracker.update(0.8, [head_ok, closed], mar=0.06)
    assert decide(fs_brief, s)[0] == DrowsinessStatus.NORMAL

    # 1.05s: pejam berkelanjutan -> POSSIBLE_DROWSINESS
    fs_warn = tracker.update(1.05, [head_ok, closed], mar=0.06)
    assert decide(fs_warn, s)[0] == DrowsinessStatus.POSSIBLE_DROWSINESS

    # 1.55s: melewati eye_closure_seconds -> DROWSY_NEED_REST
    fs_drowsy = tracker.update(1.55, [head_ok, closed], mar=0.06)
    assert decide(fs_drowsy, s)[0] == DrowsinessStatus.DROWSY_NEED_REST


def test_single_frame_mouth_open_spike_does_not_flash_possible_drowsiness():
    """1 frame mulut terbuka sesaat (tertawa/batuk/minum) lalu menutup TIDAK boleh memicu POSSIBLE_DROWSINESS."""
    s = Settings(eye_closure_seconds=1.5)
    tracker = TemporalTracker(s)
    eye_open = Detection(label="eye_open", confidence=0.86)
    head_ok = Detection(label="head_straight", confidence=0.90)

    fs_spike = tracker.update(1.0, [eye_open, head_ok, Detection(label="yawn", confidence=0.76)], mar=0.39)
    assert fs_spike.yawning is False
    assert decide(fs_spike, s) == (DrowsinessStatus.NORMAL, 0)

    fs_next = tracker.update(2.0, [eye_open, head_ok, Detection(label="no_yawn", confidence=0.85)], mar=0.08)
    assert tracker.yawn_count == 0
    assert decide(fs_next, s) == (DrowsinessStatus.NORMAL, 0)


def test_possible_drowsiness_recovers_to_normal_shortly_after_single_yawn():
    """Setelah 1x menguap, status POSSIBLE_DROWSINESS tampil singkat (<= yawn_recent_seconds=8s),
    lalu pulih ke NORMAL saat pengguna kembali fokus — BUKAN terkunci 60 detik penuh.
    """
    s = Settings(eye_closure_seconds=1.5)
    tracker = TemporalTracker(s)
    eye_open = Detection(label="eye_open", confidence=0.88)
    head_ok = Detection(label="head_straight", confidence=0.90)
    yawn_det = Detection(label="yawn", confidence=0.80)
    no_yawn = Detection(label="no_yawn", confidence=0.86)

    tracker.update(0.0, [eye_open, head_ok, yawn_det], mar=0.40)
    fs_counted = tracker.update(1.2, [eye_open, head_ok, yawn_det], mar=0.43)
    assert tracker.yawn_count == 1
    assert decide(fs_counted, s)[0] == DrowsinessStatus.POSSIBLE_DROWSINESS

    # 3 detik setelah menguap: masih dalam jendela tampilan singkat -> POSSIBLE_DROWSINESS
    fs_soon = tracker.update(4.2, [eye_open, head_ok, no_yawn], mar=0.08)
    assert decide(fs_soon, s)[0] == DrowsinessStatus.POSSIBLE_DROWSINESS

    # 9 detik setelah menguap (> yawn_recent_seconds=8s) dan mata terbuka fokus -> pulih NORMAL!
    fs_recovered = tracker.update(10.3, [eye_open, head_ok, no_yawn], mar=0.06)
    assert fs_recovered.yawn_recent is False
    assert decide(fs_recovered, s) == (DrowsinessStatus.NORMAL, 0)


def test_mar_none_cannot_start_phantom_yawn_after_mar_is_active():
    """Saat endpoint mendukung MAR (`_mar_seen=True`), frame `mar=None` TIDAK boleh memulai
    yawn baru dari nol (hanya boleh melanjutkan yawn yang sudah terverifikasi MAR tinggi).
    """
    s = Settings(eye_closure_seconds=1.5)
    tracker = TemporalTracker(s)
    eye_open = Detection(label="eye_open", confidence=0.88)
    no_yawn = Detection(label="no_yawn", confidence=0.86)
    strong_yawn = Detection(label="yawn", confidence=0.82)

    tracker.update(0.0, [eye_open, no_yawn], mar=0.07)  # MAR aktif
    fs1 = tracker.update(1.0, [eye_open, strong_yawn], mar=None)
    fs2 = tracker.update(2.2, [eye_open, strong_yawn], mar=None)
    assert tracker.yawn_count == 0
    assert fs1.yawning is False and fs2.yawning is False
    assert decide(fs2, s) == (DrowsinessStatus.NORMAL, 0)
