"""Merkezi dosya yollari: dev modu ve PyInstaller --onedir (frozen) uyumlu."""
from __future__ import annotations

import os
import sys
from pathlib import Path

IS_FROZEN: bool = bool(getattr(sys, "frozen", False))

if IS_FROZEN:
    BUNDLE_DIR: Path = Path(sys._MEIPASS).resolve()  # type: ignore[attr-defined]
    EXE_DIR: Path = Path(sys.executable).resolve().parent
else:
    BUNDLE_DIR = Path(__file__).resolve().parent.parent
    EXE_DIR = BUNDLE_DIR

_env_data_dir = (os.environ.get("MTGA_COACH_DATA_DIR") or "").strip()
if _env_data_dir:
    APP_DATA_DIR: Path = Path(_env_data_dir).expanduser().resolve()
elif IS_FROZEN and not (EXE_DIR / "portable.flag").exists():
    _local_appdata = os.environ.get("LOCALAPPDATA") or str(Path.home() / "AppData" / "Local")
    APP_DATA_DIR = Path(_local_appdata) / "MTGA_AI_Coach"
else:
    APP_DATA_DIR = EXE_DIR / "data"

DB_PATH: Path = APP_DATA_DIR / "coach.db"
IMG_DIR: Path = APP_DATA_DIR / "card_images"
COLLECTION_CACHE_PATH: Path = APP_DATA_DIR / "collection_cache.json"
FORMATS_CACHE_PATH: Path = APP_DATA_DIR / "formats_cache.json"
LOG_PATH: Path = APP_DATA_DIR / "app.log"
WEBVIEW_CACHE_DIR: Path = APP_DATA_DIR / "webview_cache"

STATIC_DIR: Path = BUNDLE_DIR / "app" / "static"
SEED_FORMATS_PATH: Path = BUNDLE_DIR / "app" / "mtga" / "seed_formats.json"


def ensure_data_dir() -> Path:
    APP_DATA_DIR.mkdir(parents=True, exist_ok=True)
    return APP_DATA_DIR


def dotenv_candidates() -> list[Path]:
    """Frozen modda asla paket icindeki (BUNDLE_DIR) .env dosyasini okumaz."""
    if IS_FROZEN:
        return [APP_DATA_DIR / ".env", EXE_DIR / ".env"]
    return [APP_DATA_DIR / ".env", BUNDLE_DIR / ".env"]
