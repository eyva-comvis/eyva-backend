from functools import lru_cache

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    app_env: str = "dev"
    cors_origins: str = "http://localhost:3000"
    # Dev: izinkan localhost/127.0.0.1 di port mana pun (mis. buka web lewat http://127.0.0.1:3000 atau port lain).
    cors_origin_regex: str = r"https?://(localhost|127\.0\.0\.1)(:[0-9]+)?$"

    inference_backend: str = "remote"  # remote | mock | yolo
    model_path: str = "models/best.pt"
    mock_scenario: str = "normal"  # normal | drowsy

    # Model API eksternal (hanya untuk INFERENCE_BACKEND=remote)
    model_api_url: str = "https://model-production-eyva.up.railway.app"
    model_api_key: str = ""
    model_api_timeout: float = 10.0

    # Parameter YOLO (hanya untuk INFERENCE_BACKEND=yolo)
    yolo_conf: float = 0.25  # batas bawah deteksi; filter lebih ketat ada di temporal.MIN_CONF
    yolo_imgsz: int = 640
    yolo_device: str = ""  # "" = otomatis (GPU jika ada), atau "cpu" / "0"
    # Peta nama kelas bila data.yaml berbeda dari yang diharapkan, mis. {"closed_eye":"eye_closed"}
    yolo_label_aliases: dict[str, str] = {}

    # Threshold sementara; dituning dari uji webcam.
    eye_closure_seconds: float = 1.5
    alert1_confirm_seconds: float = 3.0
    alert2_recheck_seconds: float = 5.0
    alert_recheck_recovery_seconds: float = 15.0
    alert_cooldown_seconds: float = 30.0

    # Parameter temporal & fusi mulut EYVA Hybrid RC1 (model/engine_config.json)
    # Default mata/kepala mengikuti RC1 (0.65) agar lirikan layar tidak memicu false-positive;
    # kelas mulut memakai ambang khusus (0.45) lalu diverifikasi MAR MediaPipe.
    temporal_min_confidence: float = 0.65
    # Ambang khusus kelas mulut (yawn/no_yawn): frame webcam terkompresi sering memberi conf yawn rendah.
    mouth_min_confidence: float = 0.45
    temporal_ambiguity_margin: float = 0.12
    temporal_window_s: float = 3.0
    temporal_min_samples: int = 3
    temporal_min_span_s: float = 0.7
    temporal_majority: float = 0.65
    temporal_max_gap_s: float = 3.5  # toleransi lonjakan latency Railway / 1x 503
    eye_closed_limit_s: float = 10.0
    yawn_window_s: float = 600.0
    yawn_count_trigger: int = 4
    yawn_min_seconds: float = 1.0  # nguap normal 1.5-2 dtk tetap terhitung di ~1 Hz
    yawn_max_seconds: float = 12.0
    yawn_cooldown_seconds: float = 8.0
    # Durasi status POSSIBLE_DROWSINESS pasca 1x menguap sebelum pulih ke NORMAL saat kembali fokus.
    yawn_recent_seconds: float = 8.0
    mar_threshold: float | None = 0.3180591656931752
    hybrid_max_gap_s: float = 2.0  # jeda polling HTTP tidak boleh selalu memutus akumulasi nguap
    # YOLO `yawn` dengan conf >= nilai ini dianggap valid walau `mar` sesaat None (landmark hilang).
    yawn_strong_confidence: float = 0.70
    # Log diagnostik ringkas per frame di /predict (tanpa image bytes / API key).
    debug_inference: bool = False

    supabase_url: str = ""
    supabase_jwt_secret: str = ""  # hanya untuk proyek lama (HS256); proyek baru memakai JWKS dari SUPABASE_URL
    supabase_jwt_audience: str = "authenticated"
    # Kunci publik (anon/publishable) untuk memanggil Supabase Auth (lupa password). Kosong = pakai service key.
    supabase_anon_key: str = ""
    # Batas umur login sejak waktu login terakhir (jam). Lewat batas = harus login ulang. 0 = nonaktif.
    session_max_hours: float = 12.0
    password_min_length: int = 8
    enable_detect: bool = False  # POST /detect (alat kumpul data, hanya untuk lokal; jangan aktifkan di produksi publik)
    supabase_service_key: str = ""
    # LLM (rekomendasi Summary + tip Break). Default OpenRouter + DeepSeek varian gratis; slug model bisa berubah,
    # cek https://openrouter.ai/models?q=deepseek&max_price=0 lalu isi LLM_MODEL.
    llm_api_key: str = ""
    llm_base_url: str = "https://openrouter.ai/api/v1"
    llm_model: str = "deepseek/deepseek-chat-v3-0324:free"
    llm_timeout_seconds: float = 20.0  # per permintaan
    llm_total_seconds: float = 45.0  # batas seluruh percobaan (semua model + ulang)
    # Model cadangan (dipisah koma) yang dicoba OpenRouter bila model utama kena rate limit/gagal.
    llm_fallback_models: str = ""

    @property
    def cors_origin_list(self) -> list[str]:
        return [o.strip() for o in self.cors_origins.split(",") if o.strip()]


@lru_cache
def get_settings() -> Settings:
    return Settings()
