"""Aturan status kantuk. Skor 0-100 adalah heuristik, BUKAN probabilitas medis."""
from app.core.config import Settings
from app.schemas.models import DrowsinessStatus
from app.services.temporal import HEAD_DROPPED_MIN_SECONDS, FrameState


def decide(fs: FrameState, s: Settings) -> tuple[DrowsinessStatus, int]:
    if not fs.face_detected:
        return DrowsinessStatus.UNCERTAIN, 0

    score = 0.0
    eye_ratio = min(fs.closed_seconds / s.eye_closure_seconds, 1.0)
    score += (eye_ratio ** 2) * 60  # pejam singkat <~65% durasi tetap NORMAL; berkelanjutan -> POSSIBLE_DROWSINESS
    if fs.yawn_recent:
        score += 15
    if fs.yawning or fs.yawn_recent:
        score = max(score, 25.0)  # sedang/baru menguap minimal POSSIBLE_DROWSINESS
    if fs.yawn_triggered:
        score = max(score, 65.0)
    if fs.head_dropped_seconds >= HEAD_DROPPED_MIN_SECONDS:
        score += 15  # indikator pendukung saja
    score = int(min(score, 100))

    if fs.closed_seconds >= s.eye_closure_seconds or fs.yawn_triggered:
        return DrowsinessStatus.DROWSY_NEED_REST, score
    if score >= 25:
        return DrowsinessStatus.POSSIBLE_DROWSINESS, score
    return DrowsinessStatus.NORMAL, score
