from contextlib import asynccontextmanager

from pathlib import Path

from fastapi import FastAPI
from fastapi.responses import FileResponse
from fastapi.middleware.cors import CORSMiddleware

from app.api import accounts, auth, detect, predict, profile, sessions, stats
from app.core.config import get_settings
from app.db.repository import Persister, build_repository
from app.services.inference import build_engine
from app.services.session_store import SessionStore


@asynccontextmanager
async def lifespan(app: FastAPI):
    settings = get_settings()
    app.state.store = SessionStore()
    app.state.engine = build_engine(settings)  # model dimuat sekali saat startup
    app.state.persister = Persister(build_repository(settings))
    yield
    if hasattr(app.state.engine, "close"):
        app.state.engine.close()
    await app.state.persister.drain()  # selesaikan tulisan yang tertunda saat shutdown


app = FastAPI(title="Smart Study Assistant API", version="2.0.0", lifespan=lifespan)

app.add_middleware(
    CORSMiddleware,
    allow_origins=get_settings().cors_origin_list,
    allow_origin_regex=get_settings().cors_origin_regex or None,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

app.include_router(auth.router)
app.include_router(accounts.router)
app.include_router(profile.router)
app.include_router(sessions.router)
app.include_router(predict.router)
app.include_router(stats.router)
app.include_router(detect.router)


@app.get("/health", tags=["meta"])
def health():
    s = get_settings()
    engine = getattr(app.state, "engine", None)
    raw_info = engine.info() if engine is not None else {}
    # Bila model remote sempat cold-start saat startup, coba probe ulang sekali agar hybrid_release tampil.
    if (
        raw_info.get("backend") == "remote"
        and raw_info.get("hybrid_release") is None
        and hasattr(engine, "probe_health")
        and not getattr(engine, "_custom_client", True)
    ):
        engine.probe_health()
        raw_info = engine.info()
    safe_info = {
        k: v for k, v in raw_info.items()
        if "key" not in k.lower() and "secret" not in k.lower() and "token" not in k.lower()
    }
    return {
        "status": "ok",
        "inference_backend": s.inference_backend,
        "inference": safe_info,
        "persistence": app.state.persister.repo.enabled,
        "auth": {"enabled": bool(s.supabase_url or s.supabase_jwt_secret), "required": True, "session_max_hours": s.session_max_hours},
        "llm": {
            "enabled": bool(s.llm_api_key),
            "model": s.llm_model,
            "fallbacks": [m.strip() for m in s.llm_fallback_models.split(",") if m.strip()],
        },
    }


@app.get("/privacy", include_in_schema=False)
def privacy():
    """Kebijakan privasi publik (dipakai di OAuth consent screen Google)."""
    return FileResponse(Path(__file__).parent / "static" / "privacy.html", media_type="text/html")


@app.get("/terms", include_in_schema=False)
def terms():
    """Ketentuan layanan publik (ditautkan dari halaman awal frontend)."""
    return FileResponse(Path(__file__).parent / "static" / "terms.html", media_type="text/html")


@app.get("/", include_in_schema=False)
def root():
    """Halaman sambutan agar membuka URL backend di browser tidak tampil 404."""
    return {"service": "Eyva Smart Study Assistant API", "status": "ok", "docs": "/docs", "health": "/health"}
