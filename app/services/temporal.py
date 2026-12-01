"""Analisis temporal per sesi (EYVA Hybrid RC1):
deteksi YOLO + MAR MediaPipe -> blink / yawn (hybrid MAR fusion) / eye closure / head dropped.

Durasi dihitung dari timestamp monotonik nyata (bukan jumlah frame). Seluruh ambang
dapat dikonfigurasi melalui `Settings` (`app/core/config.py`).
"""
from collections import deque
from dataclasses import dataclass
import math

from app.core.config import Settings
from app.schemas.models import Detection

HEAD_DROPPED_MIN_SECONDS = 2.0


def _classify_pair(
    best: dict[str, float],
    positive: str,
    negative: str,
    min_conf: float,
    margin: float,
) -> str:
    a = best.get(positive, 0.0)
    b = best.get(negative, 0.0)
    if max(a, b) < min_conf or (a >= min_conf and b >= min_conf and abs(a - b) < margin):
        return "unknown"
    return positive if a > b else negative


def _fuse_mouth(mouth_raw: str, mar: float | None, threshold: float) -> str:
    if mar is None or not math.isfinite(mar) or mar < 0.0 or mouth_raw == "unknown":
        return "unknown"
    return "yawn" if mouth_raw == "yawn" and mar >= threshold else "no_yawn"


@dataclass
class FrameState:
    face_detected: bool
    eye_closed: bool
    yawning: bool
    head_dropped: bool
    closed_seconds: float
    head_dropped_seconds: float
    yawn_recent: bool
    mar: float | None = None
    yawn_count_window: int = 0
    yawn_triggered: bool = False


class TemporalTracker:
    def __init__(self, settings: Settings):
        self.s = settings
        self.blink_count = 0
        self.yawn_count = 0
        self.eye_closure_count = 0
        self._last_ts: float | None = None
        self._closed_since: float | None = None
        self._closure_counted = False
        self._yawn_since: float | None = None
        self._yawn_counted = False
        self._last_yawn_ts: float | None = None
        self._yawn_timestamps: deque[float] = deque()
        self._head_since: float | None = None
        # State fusi mulut EYVA Hybrid RC1
        self._hybrid_seconds: float = 0.0
        self._hybrid_last_positive: float | None = None
        self._hybrid_prev_positive: bool = False
        self._hybrid_wait_for_close: bool = False
        # True setelah endpoint pernah mengirim `mar` valid di sesi ini (False = endpoint lama tanpa MAR)
        self._mar_seen: bool = False

    def reset_continuity(self) -> None:
        """Bersihkan buffer kontinuitas aktif tanpa menghapus akumulasi hitungan sesi untuk Summary."""
        self._closed_since = None
        self._closure_counted = False
        self._yawn_since = None
        self._yawn_counted = False
        self._head_since = None
        self._hybrid_seconds = 0.0
        self._hybrid_last_positive = None
        self._hybrid_prev_positive = False
        self._hybrid_wait_for_close = False

    def clear_yawn_window(self) -> None:
        self._yawn_timestamps.clear()

    def _prune_yawn_window(self, now: float) -> None:
        cutoff = now - self.s.yawn_window_s
        while self._yawn_timestamps and self._yawn_timestamps[0] < cutoff:
            self._yawn_timestamps.popleft()

    def _update_hybrid_mouth(
        self, now: float, mouth_raw: str, mar: float | None, yawn_conf: float = 0.0
    ) -> bool:
        threshold = self.s.mar_threshold
        assert threshold is not None
        mar_valid = mar is not None and math.isfinite(mar) and mar >= 0.0
        if mar_valid:
            self._mar_seen = True
        closed_by_mar = mar_valid and mar < threshold
        # Tanpa MAR, `no_yawn` dari YOLO menjadi sinyal mulut menutup agar yawn berikutnya tetap bisa terhitung.
        closed_by_yolo = not mar_valid and mouth_raw == "no_yawn"
        fused = _fuse_mouth(mouth_raw, mar, threshold)

        in_cooldown = (
            self._last_yawn_ts is not None
            and (now - self._last_yawn_ts) < self.s.yawn_cooldown_seconds
        )
        last_pos = self._hybrid_last_positive
        gap_exceeded = last_pos is not None and (now - last_pos) > self.s.hybrid_max_gap_s
        too_long = self._yawn_since is not None and (now - self._yawn_since) > self.s.yawn_max_seconds

        # Saat `mar is None`:
        # - Jika MAR sudah aktif di sesi ini (`_mar_seen=True`), hanya izinkan fallback YOLO kuat
        #   untuk MELANJUTKAN menguap yang sudah terverifikasi MAR tinggi (tidak boleh memulai yawn baru).
        # - Jika endpoint tidak pernah mengirim MAR (`not _mar_seen`), izinkan mode YOLO saja.
        neutral = False
        if not mar_valid and not closed_by_yolo:
            can_fallback_start = not self._mar_seen
            can_fallback_continue = (
                last_pos is not None
                and not gap_exceeded
                and yawn_conf >= self.s.yawn_strong_confidence
            )
            if mouth_raw == "yawn" and (can_fallback_start or can_fallback_continue):
                fused = "yawn"
            else:
                neutral = True

        if closed_by_mar or closed_by_yolo:
            self._hybrid_wait_for_close = False

        blocked = self._hybrid_wait_for_close or in_cooldown

        if closed_by_mar or closed_by_yolo or blocked or gap_exceeded or too_long:
            self._yawn_since = None
            self._hybrid_last_positive = None
            last_pos = None
            self._hybrid_seconds = 0.0

        if neutral and not (blocked or gap_exceeded or too_long):
            return False  # pertahankan progres menguap sementara landmark sesaat hilang

        active = (fused == "yawn") and not blocked and not too_long
        confirmed = False
        if active:
            if last_pos is None:
                self._yawn_since = now
                self._hybrid_seconds = 0.0
            else:
                self._hybrid_seconds += now - last_pos
                confirmed = True  # minimal 2 frame positif berturut-turut (anti false-positive 1 frame)
            self._hybrid_last_positive = now

            if self._hybrid_seconds + 1e-9 >= self.s.yawn_min_seconds:
                self.yawn_count += 1
                self._yawn_timestamps.append(now)
                self._last_yawn_ts = now
                self._hybrid_wait_for_close = True
                self._yawn_since = None
                self._hybrid_last_positive = None
                self._hybrid_seconds = 0.0
                confirmed = True

        self._hybrid_prev_positive = active
        return confirmed

    def _update_yolo_only_mouth(self, now: float, mouth_raw: str) -> bool:
        in_cooldown = (
            self._last_yawn_ts is not None
            and (now - self._last_yawn_ts) < self.s.yawn_cooldown_seconds
        )
        yawning = mouth_raw == "yawn" and not in_cooldown
        confirmed = False
        if yawning:
            if self._yawn_since is None:
                self._yawn_since = now
                self._yawn_counted = False
            dur = now - self._yawn_since
            if dur > 0.0:
                confirmed = True
            if self.s.yawn_min_seconds <= dur <= self.s.yawn_max_seconds and not self._yawn_counted:
                self.yawn_count += 1
                self._yawn_counted = True
                self._last_yawn_ts = now
                self._yawn_timestamps.append(now)
                confirmed = True
            elif dur > self.s.yawn_max_seconds:
                self._yawn_since = None
                self._yawn_counted = False
                confirmed = False
        else:
            self._yawn_since = None
            self._yawn_counted = False
        return confirmed

    def update(
        self,
        now: float,
        detections: list[Detection],
        *,
        mar: float | None = None,
    ) -> FrameState:
        if self._last_ts is not None:
            if now < self._last_ts:
                now = self._last_ts
            elif (now - self._last_ts) > self.s.temporal_max_gap_s:
                self.reset_continuity()
        self._last_ts = now

        min_conf = self.s.temporal_min_confidence
        mouth_conf = min(self.s.mouth_min_confidence, min_conf)
        margin = self.s.temporal_ambiguity_margin
        best: dict[str, float] = {}
        for d in detections:
            floor = mouth_conf if d.label in ("yawn", "no_yawn") else min_conf
            if math.isfinite(d.confidence) and d.confidence >= floor:
                best[d.label] = max(best.get(d.label, 0.0), d.confidence)

        eye_state = _classify_pair(best, "eye_closed", "eye_open", min_conf, margin)
        mouth_raw = _classify_pair(best, "yawn", "no_yawn", mouth_conf, margin)
        yawn_conf = best.get("yawn", 0.0)
        head_state = _classify_pair(best, "head_dropped", "head_straight", min_conf, margin)

        face = any(x != "unknown" for x in (eye_state, mouth_raw, head_state))
        clean_mar = mar if (mar is not None and math.isfinite(mar) and mar >= 0.0) else None

        if not face:
            self._closed_since = None
            self._closure_counted = False
            self._head_since = None
            if self.s.mar_threshold is not None:
                self._update_hybrid_mouth(now, "unknown", clean_mar)
            else:
                self._yawn_since = None
                self._yawn_counted = False
            self._prune_yawn_window(now)
            yawn_win = len(self._yawn_timestamps)
            return FrameState(
                face_detected=False,
                eye_closed=False,
                yawning=False,
                head_dropped=False,
                closed_seconds=0.0,
                head_dropped_seconds=0.0,
                yawn_recent=self._yawn_in_window(now),
                mar=clean_mar,
                yawn_count_window=yawn_win,
                yawn_triggered=yawn_win >= self.s.yawn_count_trigger,
            )

        # --- mata ---
        closed = eye_state == "eye_closed"
        closed_seconds = 0.0
        if closed:
            if self._closed_since is None:
                self._closed_since = now
                self._closure_counted = False
            closed_seconds = now - self._closed_since
            if closed_seconds >= self.s.eye_closure_seconds and not self._closure_counted:
                self.eye_closure_count += 1
                self._closure_counted = True
        elif eye_state == "eye_open":
            if self._closed_since is not None and not self._closure_counted:
                self.blink_count += 1  # buka-tutup-buka singkat
            self._closed_since = None
            self._closure_counted = False
        else:
            # Frame mata ambigu ("unknown") memutus kontinuitas pejam agar 2 kedipan normal tidak tersambung.
            self._closed_since = None
            self._closure_counted = False

        # --- menguap (fusi mulut RC1 bila mar_threshold aktif) ---
        if self.s.mar_threshold is not None:
            yawning = self._update_hybrid_mouth(now, mouth_raw, clean_mar, yawn_conf)
        else:
            yawning = self._update_yolo_only_mouth(now, mouth_raw)

        # --- kepala ---
        head_dropped = head_state == "head_dropped"
        head_seconds = 0.0
        if head_dropped:
            if self._head_since is None:
                self._head_since = now
            head_seconds = now - self._head_since
        else:
            self._head_since = None

        self._prune_yawn_window(now)
        yawn_win = len(self._yawn_timestamps)
        return FrameState(
            face_detected=True,
            eye_closed=closed,
            yawning=yawning,
            head_dropped=head_dropped,
            closed_seconds=closed_seconds,
            head_dropped_seconds=head_seconds,
            yawn_recent=self._yawn_in_window(now),
            mar=clean_mar,
            yawn_count_window=yawn_win,
            yawn_triggered=yawn_win >= self.s.yawn_count_trigger,
        )

    def _yawn_in_window(self, now: float, window: float | None = None) -> bool:
        win = self.s.yawn_recent_seconds if window is None else window
        return self._last_yawn_ts is not None and now - self._last_yawn_ts <= win
