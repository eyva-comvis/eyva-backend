"""Lapisan inferensi. Antarmuka tetap sama untuk mock, YOLO lokal, dan remote API (EYVA Hybrid RC1).

Kelas yang dipakai pipeline temporal (verifikasi dengan data.yaml kantukv2):
eye_open, eye_closed, yawn, no_yawn, head_straight, head_dropped
"""
import base64
from dataclasses import dataclass, field
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
import logging
import math
import threading
import time
from pathlib import Path
from typing import Any, Callable, Protocol

import httpx

from app.core.config import Settings
from app.schemas.models import Detection

log = logging.getLogger("inference")

BACKEND_DIR = Path(__file__).resolve().parents[2]
EXPECTED_CLASSES = {"eye_open", "eye_closed", "yawn", "no_yawn", "head_straight", "head_dropped"}
MAX_REMOTE_IMAGE_BYTES = 5 * 1024 * 1024  # 5 MiB sesuai EYVA_BACKEND_HANDOFF.md
MAX_RETRY_AFTER_SECONDS = 30.0


@dataclass(frozen=True)
class InferenceResult:
    """Hasil satu frame inferensi (YOLO detections + MAR MediaPipe opsional dari EYVA Hybrid RC1)."""

    detections: list[Detection] = field(default_factory=list)
    mar: float | None = None
    hybrid_release: str | None = None
    model_version: str | None = None
    skipped_reason: str | None = None


class InferenceEngine(Protocol):
    def predict(self, image_bytes: bytes, imgsz: int | None = None) -> list[Detection]: ...
    def info(self) -> dict: ...


def predict_frame(engine: Any, image_bytes: bytes, imgsz: int | None = None) -> InferenceResult:
    """Jalankan inferensi lengkap (`InferenceResult`) sambil tetap kompatibel dengan stub `.predict()` lama."""
    if hasattr(engine, "predict_frame"):
        return engine.predict_frame(image_bytes, imgsz=imgsz)
    dets = engine.predict(image_bytes, imgsz) if imgsz is not None else engine.predict(image_bytes)
    return InferenceResult(detections=dets)


class MockInference:
    """Pengganti model sampai best.pt tersedia. Tidak membaca gambar."""

    def __init__(self, scenario: str = "normal"):
        self.scenario = scenario

    def predict(self, image_bytes: bytes, imgsz: int | None = None) -> list[Detection]:
        if self.scenario == "drowsy":
            return [
                Detection(label="eye_closed", confidence=0.9),
                Detection(label="head_straight", confidence=0.8),
            ]
        return [
            Detection(label="eye_open", confidence=0.9),
            Detection(label="head_straight", confidence=0.8),
        ]

    def predict_frame(self, image_bytes: bytes, imgsz: int | None = None) -> InferenceResult:
        return InferenceResult(detections=self.predict(image_bytes, imgsz=imgsz))

    def info(self) -> dict:
        return {"backend": "mock", "scenario": self.scenario}


def _norm(label: str) -> str:
    return label.strip().lower().replace(" ", "_").replace("-", "_")


def _sanitize_mar(raw: Any) -> float | None:
    if raw is None or isinstance(raw, bool):
        return None
    try:
        val = float(raw)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(val) or val < 0.0:
        return None
    return val


def _parse_retry_after(raw: str | None, default: float = 1.0) -> float:
    if not raw or not raw.strip():
        return default
    text = raw.strip()
    try:
        secs = float(text)
        if math.isfinite(secs) and secs > 0:
            return min(max(secs, 0.1), MAX_RETRY_AFTER_SECONDS)
    except ValueError:
        try:
            dt = parsedate_to_datetime(text)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            secs = (dt - datetime.now(timezone.utc)).total_seconds()
            if secs > 0:
                return min(max(secs, 0.1), MAX_RETRY_AFTER_SECONDS)
        except Exception:
            pass
    return default


def _cv2_decode(image_bytes: bytes) -> Any:
    import cv2
    import numpy as np  # butuh requirements-ml.txt

    return cv2.imdecode(np.frombuffer(image_bytes, np.uint8), cv2.IMREAD_COLOR)


class YoloInference:
    """Membungkus model Ultralytics YOLO.

    `model` dan `decoder` bisa disuntik agar logika ini bisa diuji tanpa torch/opencv.
    """

    def __init__(self, model: Any, *, conf: float = 0.25, imgsz: int = 640, device: str = "",
                 aliases: dict[str, str] | None = None, decoder: Callable[[bytes], Any] = _cv2_decode,
                 model_path: str = "", warmup: Any = None):
        self.model, self.conf, self.imgsz, self.device = model, conf, imgsz, device
        self.decoder, self.model_path = decoder, model_path
        self._lock = threading.Lock()  # satu model tidak aman dipanggil paralel dari banyak thread

        aliases = {_norm(k): _norm(v) for k, v in (aliases or {}).items()}
        raw_names = model.names if isinstance(model.names, dict) else dict(enumerate(model.names))
        self.class_map = {int(i): aliases.get(_norm(n), _norm(n)) for i, n in raw_names.items()}
        self._validate_classes()

        if warmup is not None:  # inferensi pertama lambat; lakukan sebelum request pertama
            self._predict_raw(warmup)

    @classmethod
    def from_path(cls, model_path: str, settings: Settings) -> "YoloInference":
        path = Path(model_path)
        if not path.is_absolute():
            path = (BACKEND_DIR / path).resolve()
        if not path.exists():  # cek dulu agar pesan jelas walau requirements-ml belum terpasang
            raise RuntimeError(
                f"Model YOLO tidak ditemukan di {path}. Letakkan best.pt di sana, atau set "
                "INFERENCE_BACKEND=mock untuk pengembangan tanpa model."
            )
        from ultralytics import YOLO  # butuh requirements-ml.txt
        import numpy as np

        return cls(
            YOLO(str(path)), conf=settings.yolo_conf, imgsz=settings.yolo_imgsz,
            device=settings.yolo_device, aliases=settings.yolo_label_aliases, model_path=str(path),
            warmup=np.zeros((settings.yolo_imgsz, settings.yolo_imgsz, 3), dtype=np.uint8),
        )

    def _validate_classes(self) -> None:
        got = set(self.class_map.values())
        missing = EXPECTED_CLASSES - got
        if not (got & EXPECTED_CLASSES):
            raise RuntimeError(
                f"Tidak ada kelas model yang dikenali pipeline. Kelas model: {sorted(got)}. "
                f"Diharapkan: {sorted(EXPECTED_CLASSES)}. Atur YOLO_LABEL_ALIASES atau periksa model/data.yaml."
            )
        if missing:
            log.warning("Kelas berikut tidak ada di model dan tidak akan pernah terdeteksi: %s", sorted(missing))
        extra = got - EXPECTED_CLASSES
        if extra:
            log.warning("Kelas model di luar pipeline (diabaikan): %s", sorted(extra))

    def _predict_raw(self, img: Any, imgsz: int | None = None) -> list[Detection]:
        kwargs: dict[str, Any] = {"conf": self.conf, "imgsz": imgsz or self.imgsz, "verbose": False}
        if self.device:
            kwargs["device"] = self.device
        with self._lock:
            result = self.model.predict(img, **kwargs)[0]
        boxes = result.boxes
        if boxes is None or len(boxes) == 0:
            return []
        out: list[Detection] = []
        for cls_id, conf, box in zip(boxes.cls.tolist(), boxes.conf.tolist(), boxes.xyxyn.tolist()):
            label = self.class_map.get(int(cls_id))
            if label in EXPECTED_CLASSES:  # kelas asing dibuang, bukan dikirim ke temporal
                out.append(Detection(label=label, confidence=float(conf), bbox=[float(v) for v in box]))
        return out

    def predict(self, image_bytes: bytes, imgsz: int | None = None) -> list[Detection]:
        img = self.decoder(image_bytes)
        if img is None:  # JPEG rusak: sama dengan "tidak ada wajah", bukan error 500
            return []
        return self._predict_raw(img, imgsz)

    def predict_frame(self, image_bytes: bytes, imgsz: int | None = None) -> InferenceResult:
        return InferenceResult(detections=self.predict(image_bytes, imgsz=imgsz))

    def info(self) -> dict:
        return {"backend": "yolo", "model_path": self.model_path, "classes": sorted(set(self.class_map.values())),
                "conf": self.conf, "imgsz": self.imgsz, "device": self.device or "auto"}


class RemoteInference:
    """Inferensi via REST API EYVA Hybrid RC1 (`POST /v1/predict`).

    Mengirim gambar mentah (JPEG/PNG) dengan `X-API-Key`, mem-parsing `detections`, `mar`,
    dan `hybrid_release`, serta menghormati `503` + `Retry-After` dengan men-skip frame basi
    selama jendela cooldown tanpa mengantrekan request.
    """

    def __init__(
        self,
        api_url: str,
        api_key: str,
        timeout: float = 10.0,
        client: httpx.Client | None = None,
        clock: Callable[[], float] = time.monotonic,
    ):
        self.api_url = api_url.rstrip("/")
        self.api_key = api_key
        self.timeout = timeout
        self.predict_url = f"{self.api_url}/v1/predict"
        self.health_url = f"{self.api_url}/health"
        self._custom_client = client is not None
        self._client = client or httpx.Client(timeout=timeout)
        self._clock = clock
        self._cooldown_until: float = 0.0
        self._hybrid_release: str | None = None
        self._model_version: str | None = None

    def probe_health(self) -> dict | None:
        """Ambil metadata rilis (`model_version`, `hybrid_release`) dari GET /health tanpa mengirim API key."""
        try:
            resp = self._client.get(self.health_url, timeout=min(self.timeout, 3.0))
            if resp.status_code == 200:
                data = resp.json()
                if isinstance(data, dict):
                    hr = data.get("hybrid_release")
                    mv = data.get("model_version")
                    if isinstance(hr, str) and hr.strip():
                        self._hybrid_release = hr.strip()
                    if isinstance(mv, str) and mv.strip():
                        self._model_version = mv.strip()
                    return data
        except Exception as exc:
            log.debug("Probe /health remote model dilewati (%s): %s", self.health_url, exc)
        return None

    def predict_frame(self, image_bytes: bytes, imgsz: int | None = None) -> InferenceResult:
        if not image_bytes:
            return InferenceResult(detections=[], skipped_reason="empty_image")

        if len(image_bytes) > MAX_REMOTE_IMAGE_BYTES:
            log.warning(
                "Ukuran frame (%d bytes) melebihi batas 5 MiB; frame dilewati sebelum dikirim.",
                len(image_bytes),
            )
            return InferenceResult(detections=[], skipped_reason="413_too_large")

        now = self._clock()
        if now < self._cooldown_until:
            return InferenceResult(
                detections=[],
                hybrid_release=self._hybrid_release,
                model_version=self._model_version,
                skipped_reason="retry_after_cooldown",
            )

        content_type = "image/png" if image_bytes.startswith(b"\x89PNG\r\n\x1a\n") else "image/jpeg"
        headers = {
            "X-API-Key": self.api_key,
            "Content-Type": content_type,
        }

        try:
            resp = self._client.post(self.predict_url, content=image_bytes, headers=headers)
        except httpx.TimeoutException as exc:
            log.warning("Timeout saat memanggil remote model (%s): %s", self.predict_url, exc)
            return InferenceResult(detections=[], skipped_reason="408_timeout")
        except httpx.RequestError as exc:
            log.warning("Koneksi gagal ke remote model (%s): %s", self.predict_url, exc)
            return InferenceResult(detections=[], skipped_reason="network_error")
        except Exception as exc:
            log.error("Error tak terduga saat request remote model: %s", exc)
            return InferenceResult(detections=[], skipped_reason="unexpected_error")

        status = resp.status_code
        if status == 200:
            try:
                data = resp.json()
            except Exception as exc:
                log.warning("Gagal parsing JSON dari remote model: %s", exc)
                return InferenceResult(detections=[], skipped_reason="invalid_json")

            if not isinstance(data, dict):
                return InferenceResult(detections=[], skipped_reason="invalid_json")

            hr_raw = data.get("hybrid_release")
            mv_raw = data.get("model_version")
            hybrid_release = hr_raw.strip() if isinstance(hr_raw, str) and hr_raw.strip() else None
            model_version = mv_raw.strip() if isinstance(mv_raw, str) and mv_raw.strip() else None
            if hybrid_release:
                self._hybrid_release = hybrid_release
            if model_version:
                self._model_version = model_version

            mar = _sanitize_mar(data.get("mar"))
            w = float(data.get("image_width") or 0)
            h = float(data.get("image_height") or 0)
            detections: list[Detection] = []

            raw_dets = data.get("detections")
            if isinstance(raw_dets, list):
                for item in raw_dets:
                    if not isinstance(item, dict):
                        continue
                    raw_name = str(item.get("class_name") or "")
                    label = _norm(raw_name)
                    if label not in EXPECTED_CLASSES:
                        continue

                    try:
                        conf = float(item.get("confidence") or 0.0)
                    except (TypeError, ValueError):
                        continue
                    if not math.isfinite(conf):
                        continue

                    raw_bbox = item.get("bbox_xyxy")
                    bbox: list[float] | None = None
                    if isinstance(raw_bbox, (list, tuple)) and len(raw_bbox) == 4 and w > 0 and h > 0:
                        try:
                            x1, y1, x2, y2 = [float(v) for v in raw_bbox]
                            if all(math.isfinite(v) for v in (x1, y1, x2, y2)):
                                bbox = [
                                    max(0.0, min(1.0, x1 / w)),
                                    max(0.0, min(1.0, y1 / h)),
                                    max(0.0, min(1.0, x2 / w)),
                                    max(0.0, min(1.0, y2 / h)),
                                ]
                        except (TypeError, ValueError):
                            bbox = None

                    detections.append(Detection(label=label, confidence=conf, bbox=bbox))

            return InferenceResult(
                detections=detections,
                mar=mar,
                hybrid_release=hybrid_release or self._hybrid_release,
                model_version=model_version or self._model_version,
            )

        if status == 401:
            log.error("Autentikasi model API gagal (401 Unauthorized). Periksa MODEL_API_KEY.")
            return InferenceResult(detections=[], skipped_reason="401_unauthorized")
        if status == 408:
            log.warning("Model API mengembalikan 408: upload/inferensi timeout, lanjutkan frame terbaru.")
            return InferenceResult(detections=[], skipped_reason="408_timeout")
        if status == 413:
            log.warning("Model API mengembalikan 413: ukuran atau dimensi gambar melebihi batas.")
            return InferenceResult(detections=[], skipped_reason="413_too_large")
        if status == 415:
            log.warning("Model API mengembalikan 415: Content-Type harus image/jpeg atau image/png.")
            return InferenceResult(detections=[], skipped_reason="415_unsupported_media")
        if status == 422:
            log.warning("Model API mengembalikan 422: format gambar kosong atau rusak.")
            return InferenceResult(detections=[], skipped_reason="422_invalid_image")
        if status == 503:
            delay = _parse_retry_after(resp.headers.get("Retry-After"), default=1.0)
            self._cooldown_until = self._clock() + delay
            log.warning("Model API sibuk (503); skip frame selama %.2f dtk (Retry-After).", delay)
            return InferenceResult(detections=[], skipped_reason="503_busy")

        log.warning("Model API mengembalikan HTTP status %d: %s", status, resp.text[:200])
        return InferenceResult(detections=[], skipped_reason=f"http_{status}")

    def predict(self, image_bytes: bytes, imgsz: int | None = None) -> list[Detection]:
        return self.predict_frame(image_bytes, imgsz=imgsz).detections

    def info(self) -> dict:
        # Keamanan: JANGAN PERNAH menyertakan self.api_key di dictionary info!
        return {
            "backend": "remote",
            "url": self.api_url,
            "timeout": self.timeout,
            "hybrid_release": self._hybrid_release,
            "model_version": self._model_version,
        }

    def close(self) -> None:
        if self._client and not self._custom_client:
            self._client.close()


def decode_image(image_b64: str) -> bytes:
    if "," in image_b64[:50]:  # toleransi prefix data:image/jpeg;base64,
        image_b64 = image_b64.split(",", 1)[1]
    return base64.b64decode(image_b64)


def build_engine(settings: Settings) -> InferenceEngine:
    if settings.inference_backend == "yolo":
        t0 = time.perf_counter()
        engine = YoloInference.from_path(settings.model_path, settings)
        log.info("Model YOLO dimuat dalam %.1f dtk: %s", time.perf_counter() - t0, engine.info())
        return engine
    if settings.inference_backend == "remote":
        if not settings.model_api_url or not settings.model_api_url.strip():
            raise RuntimeError(
                "INFERENCE_BACKEND=remote membutuhkan MODEL_API_URL yang valid. "
                "Set di .env atau environment variables."
            )
        if not settings.model_api_key or not settings.model_api_key.strip():
            raise RuntimeError(
                "INFERENCE_BACKEND=remote membutuhkan MODEL_API_KEY yang valid. "
                "Set di .env atau environment variables."
            )
        log.info(
            "Remote inference engine diinisialisasi: url=%s, timeout=%.1fs",
            settings.model_api_url,
            settings.model_api_timeout,
        )
        remote = RemoteInference(
            api_url=settings.model_api_url,
            api_key=settings.model_api_key,
            timeout=settings.model_api_timeout,
        )
        remote.probe_health()
        return remote
    return MockInference(settings.mock_scenario)
