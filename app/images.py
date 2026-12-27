"""Kart gorseli onbellegi: Scryfall'dan tam kart gorseli indirir ve APP_DATA_DIR/card_images/ altinda saklar."""
from __future__ import annotations

import hashlib
import os
import re
import sqlite3
import threading
import time
import urllib.parse
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Iterable

import requests
from requests.adapters import HTTPAdapter

from app import db, paths
from app.mtga import mtga_data as mdata

IMG_DIR = paths.IMG_DIR
USER_AGENT = "mtga-ai-coach/0.3"
MAX_IMAGE_BYTES = 5 * 1024 * 1024
API_MIN_GAP_SEC = 0.075
MISS_TTL_SEC = 1800.0
_ALLOWED_REDIRECT_SUFFIXES = (".scryfall.io", ".scryfall.com")

_rate_lock = threading.Lock()
_next_api_slot = 0.0

_inflight_guard = threading.Lock()
_inflight_locks: dict[str, threading.Lock] = {}

_miss_lock = threading.Lock()
_miss_cache: dict[str, float] = {}

_grp_cache: dict[str, int | None] = {}
_card_db_path: str | None = None
_thread_local = threading.local()
_prefetch_pool = ThreadPoolExecutor(max_workers=4, thread_name_prefix="img-pre")


def _get_session() -> requests.Session:
    sess = getattr(_thread_local, "session", None)
    if sess is None:
        sess = requests.Session()
        adapter = HTTPAdapter(pool_connections=8, pool_maxsize=8)
        sess.mount("https://", adapter)
        sess.headers.update({"User-Agent": USER_AGENT, "Accept": "image/*,*/*;q=0.8"})
        _thread_local.session = sess
    return sess


def clear_cache() -> None:
    """MTGA klasoru degistiginde yerel kart DB yol, GrpId ve negatif onbellegi temizler."""
    global _card_db_path
    _card_db_path = None
    _grp_cache.clear()
    with _miss_lock:
        _miss_cache.clear()


def _safe_filename(name: str, variant: str = "normal", grp_id: int | None = None) -> Path:
    clean = re.sub(r"[^a-z0-9]+", "_", name.lower().strip()).strip("_")
    digest = hashlib.sha1(name.lower().strip().encode("utf-8")).hexdigest()[:8]
    if variant == "normal" and grp_id is None:
        return IMG_DIR / f"{clean[:48]}_{digest}.jpg"
    prefix = "art" if variant == "art_crop" else variant
    grp_part = f"_{grp_id}" if grp_id is not None else ""
    return IMG_DIR / f"{prefix}_{clean[:40]}{grp_part}_{digest}.jpg"


def _is_miss_cached(cache_key: str) -> bool:
    with _miss_lock:
        ts = _miss_cache.get(cache_key)
        if ts is None:
            return False
        if time.monotonic() - ts < MISS_TTL_SEC:
            return True
        _miss_cache.pop(cache_key, None)
        return False


def _mark_miss(cache_key: str) -> None:
    with _miss_lock:
        _miss_cache[cache_key] = time.monotonic()


def _get_target_lock(key: str) -> threading.Lock:
    with _inflight_guard:
        lock = _inflight_locks.get(key)
        if lock is None:
            lock = threading.Lock()
            _inflight_locks[key] = lock
        return lock


def _find_grp_id(name: str) -> int | None:
    global _card_db_path
    key = name.lower().strip()
    if key in _grp_cache:
        return _grp_cache[key]
    try:
        if _card_db_path is None:
            override = os.environ.get("MTGA_DIR") or db.get_setting("mtga_dir")
            gd = mdata.find_game_dir(override)
            _card_db_path = mdata.card_db_path(gd)
        uri = Path(_card_db_path).as_uri() + "?mode=ro"
        conn = sqlite3.connect(uri, uri=True)
        try:
            row = conn.execute(
                """
                SELECT c.GrpId FROM Cards c
                JOIN Localizations_enUS l ON c.TitleId = l.LocId
                WHERE lower(l.Loc) = ?
                ORDER BY c.IsPrimaryCard DESC, c.IsToken ASC
                LIMIT 1
                """,
                (key,),
            ).fetchone()
            grp = int(row[0]) if row else None
        finally:
            conn.close()
    except (mdata.MtgaError, SystemExit, Exception):
        grp = None
    _grp_cache[key] = grp
    return grp


def _is_valid_image_bytes(data: bytes) -> bool:
    if len(data) < 1000 or len(data) > MAX_IMAGE_BYTES:
        return False
    if data.startswith(b"\xff\xd8\xff"):
        return True
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return True
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return True
    return False


def _is_allowed_scryfall_url(url: str) -> bool:
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme != "https" or not parsed.hostname:
        return False
    host = parsed.hostname.lower()
    return any(host == s.lstrip(".") or host.endswith(s) for s in _ALLOWED_REDIRECT_SUFFIXES)


def _wait_api_slot() -> None:
    """api.scryfall.com isteklerini kilit tutmadan en az API_MIN_GAP_SEC arayla siralar."""
    global _next_api_slot
    with _rate_lock:
        now = time.monotonic()
        wait = max(0.0, _next_api_slot - now)
        _next_api_slot = max(now, _next_api_slot) + API_MIN_GAP_SEC
    if wait > 0:
        time.sleep(wait)


def _read_image_response(resp: requests.Response) -> bytes | None:
    ctype = (resp.headers.get("content-type") or "").lower()
    if not ctype.startswith("image/"):
        return None
    chunks: list[bytes] = []
    total = 0
    for chunk in resp.iter_content(chunk_size=65536):
        if not chunk:
            continue
        total += len(chunk)
        if total > MAX_IMAGE_BYTES:
            return None
        chunks.append(chunk)
    data = b"".join(chunks)
    return data if _is_valid_image_bytes(data) else None


def _download_bytes(url: str) -> tuple[bytes | None, int]:
    """(veri, http_status) dondurur. 302 CDN yonlendirmesini hiz siniri beklemeden paralel indirir."""
    sess = _get_session()
    if "api.scryfall.com" in url:
        _wait_api_slot()
    try:
        with sess.get(url, timeout=10, allow_redirects=False, stream=True) as resp:
            if resp.status_code in (301, 302, 303, 307, 308):
                loc = resp.headers.get("Location") or ""
                if not loc:
                    return None, resp.status_code
                next_url = urllib.parse.urljoin(url, loc)
                if not _is_allowed_scryfall_url(next_url):
                    return None, 403
            elif resp.status_code == 200:
                return _read_image_response(resp), 200
            else:
                return None, resp.status_code

        # CDN indirmesi: rate-limit kilidi yok, tam paralel
        with sess.get(next_url, timeout=10, allow_redirects=True, stream=True) as cdn_resp:
            if cdn_resp.status_code != 200:
                return None, cdn_resp.status_code
            return _read_image_response(cdn_resp), 200
    except requests.RequestException:
        return None, 0


def _write_atomic(target: Path, data: bytes) -> None:
    tmp = target.with_name(f"{target.name}.tmp.{threading.get_ident()}")
    try:
        tmp.write_bytes(data)
        os.replace(tmp, target)
    except OSError:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
        target.write_bytes(data)


def get_card_image_path(
    name: str, variant: str = "normal", grp_id: int | None = None
) -> Path | None:
    """Kart adina gore yerel onbellekteki JPG yolunu dondurur; yoksa Scryfall'dan indirir."""
    cleaned = name.strip()
    if not cleaned:
        return None
    norm_variant = "art_crop" if variant == "art_crop" else "normal"
    IMG_DIR.mkdir(parents=True, exist_ok=True)
    target = _safe_filename(cleaned, variant=norm_variant, grp_id=grp_id)
    if target.exists() and target.stat().st_size > 1000:
        return target
    if _is_miss_cached(target.name):
        return None

    lock = _get_target_lock(target.name)
    with lock:
        if target.exists() and target.stat().st_size > 1000:
            return target
        if _is_miss_cached(target.name):
            return None

        variants_to_try = [norm_variant]
        if norm_variant == "art_crop":
            variants_to_try.append("normal")

        got_named_404 = False
        for var in variants_to_try:
            urls: list[tuple[str, bool]] = []
            if grp_id:
                urls.append((f"https://api.scryfall.com/cards/arena/{grp_id}?format=image&version={var}", False))
            if not (got_named_404 and var != norm_variant):
                urls.append(
                    (
                        f"https://api.scryfall.com/cards/named?exact={urllib.parse.quote(cleaned, safe='')}&format=image&version={var}",
                        True,
                    )
                )
                if "//" in cleaned:
                    front = cleaned.split("//", 1)[0].strip()
                    urls.append(
                        (
                            f"https://api.scryfall.com/cards/named?exact={urllib.parse.quote(front, safe='')}&format=image&version={var}",
                            False,
                        )
                    )

            for url, is_named in urls:
                data, status = _download_bytes(url)
                if data:
                    _write_atomic(target, data)
                    return target
                if is_named and status == 404:
                    got_named_404 = True

            # Sadece acik grp_id yoksa ve named basarisiz olduysa yerel SQLite fallback'i dene
            if not grp_id and var == norm_variant:
                resolved_grp = _find_grp_id(cleaned)
                if resolved_grp:
                    data, _ = _download_bytes(
                        f"https://api.scryfall.com/cards/arena/{resolved_grp}?format=image&version={var}"
                    )
                    if data:
                        _write_atomic(target, data)
                        return target

            if got_named_404 and not grp_id:
                break

        _mark_miss(target.name)
        return None


def prefetch_cards(names: Iterable[str], variant: str = "art_crop", limit: int = 24) -> None:
    """Verilen kartlarin onbellekte olmayanlarini arka plan havuzunda paralel olarak isitir."""
    norm_variant = "art_crop" if variant == "art_crop" else "normal"
    seen: set[str] = set()
    queued = 0
    for raw in names:
        if queued >= limit:
            break
        if not isinstance(raw, str):
            continue
        cleaned = raw.strip()
        if len(cleaned) < 2 or cleaned.lower() in ("gizli kart", "sen", "rakip"):
            continue
        key = cleaned.lower()
        if key in seen:
            continue
        seen.add(key)
        target = _safe_filename(cleaned, variant=norm_variant)
        if target.exists() and target.stat().st_size > 1000:
            continue
        if _is_miss_cached(target.name):
            continue
        queued += 1
        _prefetch_pool.submit(get_card_image_path, cleaned, norm_variant, None)
