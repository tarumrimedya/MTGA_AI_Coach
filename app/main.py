"""MTG Arena AI Coach - FastAPI sunucusu ve arka plan Player.log izleyicisi."""
import asyncio
import html
import os
import re
import webbrowser
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Callable

from dotenv import load_dotenv
from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from app import coach, db, deck_advisor, harness, images, paths, report_jobs, security, sync
from app.mtga import mtga_data as mdata

STATIC_DIR = paths.STATIC_DIR

for _env_path in paths.dotenv_candidates():
    if _env_path.exists():
        load_dotenv(_env_path, override=False)

_last_log_mtime: float = 0.0
_last_sync_info: dict = {"ok": True, "imported": 0, "updated": 0}
_syncing: bool = False
_sync_wake: asyncio.Event | None = None
_folder_picker_cb: Callable[[], str | None] | None = None
_shutdown_cb: Callable[[], None] | None = None

_ALLOWED_EXTERNAL_URLS = {
    "https://aistudio.google.com/apikey",
    "https://aistudio.google.com/usage",
    "https://mtgaassistant.net/",
    "https://www.overwolf.com/",
}
_HOST_RE = re.compile(r"^(?:127\.0\.0\.1|localhost)(?::\d{1,5})?$", re.IGNORECASE)
_ORIGIN_RE = re.compile(r"^https?://(?:127\.0\.0\.1|localhost)(?::\d{1,5})?$", re.IGNORECASE)
_CSP_HEADER = (
    "default-src 'self'; "
    "img-src 'self' data:; "
    "style-src 'self' 'unsafe-inline'; "
    "script-src 'self'; "
    "connect-src 'self'; "
    "object-src 'none'; "
    "frame-ancestors 'none'; "
    "base-uri 'none'"
)


def set_folder_picker_callback(cb: Callable[[], str | None] | None) -> None:
    """Masaustu penceresi (pywebview) yerel klasor secici callback'ini baglar."""
    global _folder_picker_cb
    _folder_picker_cb = cb


def set_shutdown_callback(cb: Callable[[], None] | None) -> None:
    """Alt sunucu modunda temiz kapatma callback'ini baglar."""
    global _shutdown_cb
    _shutdown_cb = cb


def _get_mtga_status() -> dict:
    override = os.environ.get("MTGA_DIR") or db.get_setting("mtga_dir")
    overwolf_override = os.environ.get("OVERWOLF_DIR") or db.get_setting("overwolf_dir")
    return mdata.inspect_mtga_status(override, overwolf_override)


async def _log_watcher_loop():
    global _last_log_mtime, _last_sync_info, _syncing
    first_run = True
    while True:
        try:
            mtime = sync.get_log_mtime()
            if first_run or mtime > _last_log_mtime:
                first_run = False
                _syncing = True
                try:
                    res = await asyncio.to_thread(sync.sync_logs)
                    deck_advisor._inventory_cache = None
                    _last_sync_info = res
                    _last_log_mtime = mtime
                finally:
                    _syncing = False
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            _syncing = False
            _last_sync_info = {"ok": False, "error": security.scrub_secrets(str(exc))}
        if _sync_wake is not None:
            try:
                await asyncio.wait_for(_sync_wake.wait(), timeout=5.0)
                _sync_wake.clear()
                first_run = True
            except asyncio.TimeoutError:
                pass
        else:
            await asyncio.sleep(5)


@asynccontextmanager
async def lifespan(_app: FastAPI):
    global _sync_wake
    paths.ensure_data_dir()
    db.init_db()
    _sync_wake = asyncio.Event()
    task = asyncio.create_task(_log_watcher_loop())
    try:
        yield
    finally:
        task.cancel()


app = FastAPI(title="MTG Arena AI Coach", lifespan=lifespan)


@app.middleware("http")
async def _security_and_cache_middleware(request, call_next):
    host = (request.headers.get("host") or "").strip()
    if host and not _HOST_RE.match(host):
        return JSONResponse({"detail": "Gecersiz Host basligi."}, status_code=403)

    if request.method in ("POST", "PUT", "DELETE", "PATCH"):
        sec_fetch = (request.headers.get("sec-fetch-site") or "").lower()
        if sec_fetch == "cross-site":
            return JSONResponse({"detail": "Cross-site istek engellendi."}, status_code=403)
        origin = (request.headers.get("origin") or "").strip()
        if origin and origin != "null" and not _ORIGIN_RE.match(origin):
            return JSONResponse({"detail": "Gecersiz Origin basligi."}, status_code=403)
        tok = request.headers.get("x-app-token") or ""
        if tok != security.APP_SESSION_TOKEN:
            return JSONResponse({"detail": "Oturum belirteci eksik veya gecersiz."}, status_code=403)

    response = await call_next(request)
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["Referrer-Policy"] = "no-referrer"
    if request.url.path == "/":
        response.headers["Content-Security-Policy"] = _CSP_HEADER
    if request.url.path == "/" or request.url.path.startswith("/static/"):
        response.headers["Cache-Control"] = "no-store, max-age=0"
    return response


app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")


class SettingsPayload(BaseModel):
    gemini_api_key: str | None = None
    gemini_model: str | None = None
    gemini_match_model: str | None = None
    gemini_strategy_model: str | None = None
    min_matches_for_rec: int | None = None
    mtga_dir: str | None = None
    overwolf_dir: str | None = None


class QuestionPayload(BaseModel):
    question: str = Field(max_length=2000)


class CrossInsightPayload(BaseModel):
    match_ids: list[int] | None = None
    deck_name: str | None = None
    deck_family: str | None = None
    limit: int = 5


class DeckRecommendPayload(BaseModel):
    deck_name: str = Field(max_length=200)
    format_name: str = Field(default="Standard", max_length=60)


class DeckComparePayload(BaseModel):
    candidate_text: str = Field(max_length=50000)
    ref_deck_name: str | None = Field(default=None, max_length=200)


class FullReportPayload(BaseModel):
    deck_name: str | None = None
    deck_family: str | None = None
    format_name: str = "Standard"
    limit: int = 10
    force_deck_rec: bool = False
    eco_matches: bool = False
    sel_val: str | None = None


class DeckChatPayload(BaseModel):
    deck_family: str = Field(max_length=200)
    concrete_deck: str | None = Field(default=None, max_length=200)
    format_name: str = Field(default="Standard", max_length=60)
    scope: str = Field(max_length=32)
    message: str = Field(max_length=4000)


class ApplyDraftPayload(BaseModel):
    deck_name: str = Field(max_length=200)
    format_name: str = Field(default="Standard", max_length=60)
    draft: dict
    model: str | None = None


class OpenUrlPayload(BaseModel):
    url: str = Field(max_length=200)


@app.get("/")
def index():
    raw_html = (STATIC_DIR / "index.html").read_text(encoding="utf-8")
    meta_tag = f'<meta name="app-token" content="{html.escape(security.APP_SESSION_TOKEN, quote=True)}" />'
    injected = raw_html.replace("</head>", f"  {meta_tag}\n</head>", 1)
    return HTMLResponse(content=injected)


@app.get("/api/health")
def health():
    return {
        "ok": True,
        "has_api_key": bool(coach.get_api_key()),
        "model": coach.get_strategy_model(),
        "match_model": coach.get_match_model(),
        "strategy_model": coach.get_strategy_model(),
        "last_sync": _last_sync_info,
        "syncing": _syncing,
        "mtga_status": _get_mtga_status(),
    }


@app.post("/api/sync")
async def trigger_sync():
    global _last_log_mtime, _last_sync_info
    try:
        res = await asyncio.to_thread(sync.sync_logs, None, True)
        deck_advisor._inventory_cache = None
    except Exception as exc:
        res = {"ok": False, "error": str(exc), "imported": 0, "updated": 0}
    _last_sync_info = res
    _last_log_mtime = sync.get_log_mtime()
    return res


@app.get("/api/quota")
def get_quota():
    return coach.get_quota_status()


@app.get("/api/summary")
def get_summary():
    return {
        "stats": db.get_summary_stats(),
        "latest_insight": db.get_latest_cross_insight(),
        "has_api_key": bool(coach.get_api_key()),
        "model": coach.get_strategy_model(),
        "match_model": coach.get_match_model(),
        "strategy_model": coach.get_strategy_model(),
        "min_matches_for_rec": int(db.get_setting("min_matches_for_rec", "5") or 5),
        "syncing": _syncing,
        "mtga_status": _get_mtga_status(),
        "quota": coach.get_quota_status(),
        "active_report_job": report_jobs.get_job_status(),
    }


@app.get("/api/matches")
def list_matches(limit: int = 100, deck_name: str | None = None, deck_family: str | None = None):
    return {"matches": db.list_matches(limit=limit, deck_name=deck_name, deck_family=deck_family)}


@app.get("/api/decks/known-cards")
def get_known_cards(deck_family: str | None = None):
    return {"cards": db.get_known_cards_for_family(deck_family)}


_STATS_RE = re.compile(r"\((\d+/\d+)\)")
_DEATH_KINDS = frozenset(
    {"SBA_Damage", "SBA_Deathtouch", "SBA_ZeroToughness", "Destroy", "Exile", "Sacrifice"}
)
_COMBAT_PUMP_PHASES = frozenset({"Saldiri", "Blok", "Savas basi"})


def _build_turn_scene(match: dict, turn: int) -> dict:
    events = match.get("events") or []
    life_me = 20
    life_opp = 20

    for ev in events:
        if not isinstance(ev, dict):
            continue
        ev_turn = ev.get("turn")
        if isinstance(ev_turn, int) and ev_turn < turn and ev.get("kind") == "Life":
            lv = ev.get("life")
            if isinstance(lv, (int, float)):
                if ev.get("player") == "SEN":
                    life_me = int(lv)
                elif ev.get("player") == "RAKIP":
                    life_opp = int(lv)

    life_before_me = life_me
    life_before_opp = life_opp

    turn_evs = [e for e in events if isinstance(e, dict) and e.get("turn") == turn]
    active_player = next((e.get("activePlayer") for e in turn_evs if e.get("activePlayer")), None)

    for ev in turn_evs:
        if ev.get("kind") == "Life":
            lv = ev.get("life")
            if isinstance(lv, (int, float)):
                if ev.get("player") == "SEN":
                    life_me = int(lv)
                elif ev.get("player") == "RAKIP":
                    life_opp = int(lv)

    # Olum/removal olaylari (tuketilebilir liste - coklu kopya dogru eslesir)
    dead_pool: list[dict] = []
    for ev in turn_evs:
        kind = ev.get("kind")
        card = ev.get("card")
        if kind in _DEATH_KINDS and isinstance(card, str) and card.strip():
            dead_pool.append(
                {
                    "player": ev.get("player") if isinstance(ev.get("player"), str) else "",
                    "card": card.strip(),
                    "kind": kind,
                }
            )

    def _consume_death(card_name: str, player: str | None = None) -> bool:
        for i, d in enumerate(dead_pool):
            if d["card"] == card_name and (not player or not d["player"] or d["player"] == player):
                dead_pool.pop(i)
                return True
        if player:
            for i, d in enumerate(dead_pool):
                if d["card"] == card_name:
                    dead_pool.pop(i)
                    return True
        return False

    # Combat buff tespiti
    pumped_cards: set[tuple[str, str]] = set()
    for ev in turn_evs:
        if ev.get("kind") == "Ability" and ev.get("phase") in _COMBAT_PUMP_PHASES:
            card = ev.get("card")
            player = ev.get("player") or ""
            txt = str(ev.get("text") or "")
            if isinstance(card, str) and card.strip() and "+" in txt:
                pumped_cards.add((player, card.strip()))

    # Saldirilar
    attackers: list[dict] = []
    for ev in turn_evs:
        if ev.get("kind") != "Attack":
            continue
        card = ev.get("card")
        if not isinstance(card, str) or not card.strip():
            continue
        card = card.strip()
        player = ev.get("player") if isinstance(ev.get("player"), str) else (active_player or "SEN")
        raw_target = ev.get("target")
        target = raw_target.strip() if isinstance(raw_target, str) and raw_target.strip() else ("RAKIP" if player == "SEN" else "SEN")
        sm = _STATS_RE.search(str(ev.get("text") or ""))
        attackers.append(
            {
                "attacker": card,
                "player": player,
                "stats": sm.group(1) if sm else "",
                "target": target,
                "qty": 1,
                "pumped": (player, card) in pumped_cards,
                "blockers": [],
                "damage_to_target": 0,
                "damage_to_blockers": 0,
                "damage_taken": 0,
                "died": False,
            }
        )

    # Bloklar
    for ev in turn_evs:
        if ev.get("kind") != "Block":
            continue
        b_card = ev.get("card")
        if not isinstance(b_card, str) or not b_card.strip():
            continue
        b_card = b_card.strip()
        b_player = ev.get("player") if isinstance(ev.get("player"), str) else ("RAKIP" if active_player == "SEN" else "SEN")
        raw_targets = ev.get("target")
        if isinstance(raw_targets, list):
            t_names = [str(x).strip() for x in raw_targets if isinstance(x, str) and str(x).strip()]
        elif isinstance(raw_targets, str) and raw_targets.strip():
            t_names = [raw_targets.strip()]
        else:
            t_names = []
        for t_name in t_names:
            match_atk = next(
                (a for a in attackers if a["attacker"] == t_name and not a["blockers"]),
                None,
            ) or next((a for a in attackers if a["attacker"] == t_name), None)
            if match_atk is not None:
                match_atk["blockers"].append(
                    {
                        "blocker": b_card,
                        "player": b_player,
                        "pumped": (b_player, b_card) in pumped_cards,
                        "damage_dealt": 0,
                        "damage_taken": 0,
                        "died": False,
                    }
                )

    # Hasar dagitimi
    for ev in turn_evs:
        if ev.get("kind") != "Damage":
            continue
        src = ev.get("card")
        tgt = ev.get("target")
        amt_raw = ev.get("amount")
        if not isinstance(src, str) or not isinstance(tgt, str) or not isinstance(amt_raw, (int, float)):
            continue
        src = src.strip()
        tgt = tgt.strip()
        amt = int(amt_raw)
        if amt <= 0:
            continue

        if tgt in ("SEN", "RAKIP"):
            atk = next((a for a in attackers if a["attacker"] == src and a["target"] == tgt), None)
            if atk is not None:
                atk["damage_to_target"] += amt
            continue

        # Attacker -> Blocker
        handled = False
        for a in attackers:
            if a["attacker"] == src:
                blk = next((b for b in a["blockers"] if b["blocker"] == tgt), None)
                if blk is not None:
                    a["damage_to_blockers"] += amt
                    blk["damage_taken"] += amt
                    handled = True
                    break
        if handled:
            continue

        # Blocker -> Attacker
        for a in attackers:
            if a["attacker"] == tgt:
                blk = next((b for b in a["blockers"] if b["blocker"] == src), None)
                if blk is not None:
                    blk["damage_dealt"] += amt
                    a["damage_taken"] += amt
                    break

    # Olum isaretleri (saldiran/bloklayan)
    for a in attackers:
        if _consume_death(a["attacker"], a["player"]):
            a["died"] = True
        for b in a["blockers"]:
            if _consume_death(b["blocker"], b["player"]):
                b["died"] = True

    # Ayni bloklanmamis ve hayatta kalan saldiranlari grupla (orn: 2x Forsaken Miner)
    combat: list[dict] = []
    unblocked_groups: dict[tuple, dict] = {}
    for a in attackers:
        if not a["blockers"] and not a["died"] and not a["pumped"]:
            gkey = (a["player"], a["attacker"], a["stats"], a["target"])
            if gkey in unblocked_groups:
                g = unblocked_groups[gkey]
                g["qty"] += 1
                g["damage_to_target"] += a["damage_to_target"]
            else:
                unblocked_groups[gkey] = a
                combat.append(a)
        else:
            combat.append(a)

    # Buyu ve hedefli yetenekler
    plays: list[dict] = []
    countered_cards = [
        ev.get("card").strip()
        for ev in turn_evs
        if ev.get("kind") == "Countered" and isinstance(ev.get("card"), str) and ev.get("card").strip()
    ]
    for ev in turn_evs:
        kind = ev.get("kind")
        card = ev.get("card")
        if not isinstance(card, str) or not card.strip():
            continue
        card = card.strip()
        raw_t = ev.get("targets")
        targets = (
            [str(x).strip() for x in raw_t if isinstance(x, str) and str(x).strip()]
            if isinstance(raw_t, list)
            else []
        )
        player = ev.get("player") if isinstance(ev.get("player"), str) else ""
        if kind == "CastSpell":
            is_countered = False
            if card in countered_cards:
                countered_cards.remove(card)
                is_countered = True
            plays.append(
                {
                    "player": player,
                    "kind": "spell",
                    "card": card,
                    "targets": targets,
                    "phase": str(ev.get("phase") or ""),
                    "countered": is_countered,
                    "killed_targets": [],
                }
            )
        elif kind == "Ability" and targets:
            plays.append(
                {
                    "player": player,
                    "kind": "ability",
                    "card": card,
                    "targets": targets,
                    "phase": str(ev.get("phase") or ""),
                    "countered": False,
                    "killed_targets": [],
                }
            )

    # Hedefli removal -> kalan olumu esle
    for p in plays:
        for t in p["targets"]:
            if t in ("SEN", "RAKIP"):
                continue
            opp_player = "RAKIP" if p["player"] == "SEN" else ("SEN" if p["player"] == "RAKIP" else None)
            if _consume_death(t, opp_player):
                p["killed_targets"].append(t)

    hand_raw = (match.get("hands_by_turn") or {}).get(str(turn))
    hand_end = [str(c) for c in hand_raw[:8]] if isinstance(hand_raw, list) else []

    revealed_opp_hand: list[str] = []
    for r in match.get("revealed_opp_hands") or []:
        if isinstance(r, dict) and r.get("turn") == turn and isinstance(r.get("cards"), list):
            revealed_opp_hand.extend(str(c) for c in r["cards"] if isinstance(c, str))

    return {
        "match_id": match["id"],
        "deck_name": match.get("deck_name"),
        "start_time": match.get("start_time"),
        "winner": match.get("winner"),
        "turn": turn,
        "active_player": active_player,
        "life_me": life_me,
        "life_opp": life_opp,
        "life_delta_me": life_me - life_before_me,
        "life_delta_opp": life_opp - life_before_opp,
        "combat": combat,
        "plays": plays,
        "deaths": dead_pool,
        "hand_end": hand_end,
        "revealed_opp_hand": revealed_opp_hand,
    }


@app.get("/api/matches/{match_db_id}/turn-scene")
def get_match_turn_scene(match_db_id: int, turn: int):
    if turn < 1:
        raise HTTPException(status_code=400, detail="Tur numarasi 1 veya daha buyuk olmalidir.")
    match = db.get_match(match_db_id)
    if not match:
        raise HTTPException(status_code=404, detail="Mac bulunamadi.")
    scene = _build_turn_scene(match, turn)
    scene_cards: list[str] = []
    for c in scene.get("combat") or []:
        scene_cards.append(c.get("attacker", ""))
        for b in c.get("blockers") or []:
            scene_cards.append(b.get("blocker", ""))
    for p in scene.get("plays") or []:
        scene_cards.append(p.get("card", ""))
        scene_cards.extend(p.get("targets") or [])
    for d in scene.get("deaths") or []:
        scene_cards.append(d.get("card", ""))
    images.prefetch_cards(scene_cards, variant="art_crop", limit=24)
    return scene


@app.get("/api/matches/{match_db_id}")
def get_match(match_db_id: int):
    match = db.get_match(match_db_id)
    if not match:
        raise HTTPException(status_code=404, detail="Mac bulunamadi.")
    warm_names = list((match.get("card_texts") or {}).keys()) + [
        c.get("name", "") for c in (match.get("deck_list") or []) if isinstance(c, dict)
    ]
    images.prefetch_cards(warm_names, variant="art_crop", limit=20)
    return match


@app.post("/api/matches/{match_db_id}/analyze")
async def analyze_match_endpoint(match_db_id: int):
    match = db.get_match(match_db_id)
    if not match:
        raise HTTPException(status_code=404, detail="Mac bulunamadi.")
    try:
        return await asyncio.to_thread(coach.analyze_match, match)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"Gemini analiz hatasi: {exc}") from exc


@app.post("/api/matches/{match_db_id}/ask")
async def ask_match_endpoint(match_db_id: int, payload: QuestionPayload):
    q = payload.question.strip()
    if not q:
        raise HTTPException(status_code=400, detail="Soru bos olamaz.")
    match = db.get_match(match_db_id)
    if not match:
        raise HTTPException(status_code=404, detail="Mac bulunamadi.")
    try:
        return await asyncio.to_thread(coach.ask_match_question, match, q)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"Gemini soru-cevap hatasi: {exc}") from exc


@app.get("/api/insights/cross/latest")
def get_latest_cross_insight_endpoint(deck_name: str | None = None):
    return {"insight": db.get_latest_cross_insight(deck_name=deck_name)}


@app.post("/api/insights/cross")
async def generate_cross_insight(payload: CrossInsightPayload):
    deck_filter = payload.deck_name.strip() if payload.deck_name and payload.deck_name.strip() else None
    family_filter = payload.deck_family.strip() if payload.deck_family and payload.deck_family.strip() else None
    label = deck_filter or (f"{family_filter} (Tum Surumler)" if family_filter else None)
    if payload.match_ids:
        matches = [m for mid in payload.match_ids if (m := db.get_match(mid))]
    else:
        recent = db.list_matches(
            limit=max(1, min(payload.limit, 20)), deck_name=deck_filter, deck_family=family_filter
        )
        matches = [m for r in recent if (m := db.get_match(r["id"]))]
    if not matches:
        raise HTTPException(status_code=400, detail="Incelenecek mac bulunamadi.")
    try:
        return await asyncio.to_thread(coach.synthesize_matches, matches, None, label)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"Gemini coklu mac ozeti hatasi: {exc}") from exc


@app.get("/api/inventory")
async def get_inventory(force: bool = False):
    try:
        return await asyncio.to_thread(deck_advisor.get_inventory_summary, force)
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"Envanter okuma hatasi: {exc}") from exc


@app.get("/api/decks/recommendations/latest")
def get_latest_deck_rec(deck_name: str, strict: bool = False):
    rec = db.get_latest_deck_recommendation(deck_name, strict=strict)
    rec = deck_advisor.annotate_recommendation_with_subdecks(rec)
    fam, _ = db.split_deck_family(deck_name)
    return {
        "recommendation": rec,
        "family_versions": db.list_deck_versions_with_rec_status(fam),
    }


@app.post("/api/decks/recommendations")
async def create_deck_rec(payload: DeckRecommendPayload):
    dn = payload.deck_name.strip()
    if not dn:
        raise HTTPException(status_code=400, detail="Deste adi bos olamaz.")
    try:
        rec = await asyncio.to_thread(
            deck_advisor.generate_deck_recommendations, dn, payload.format_name.strip() or "Standard"
        )
        return deck_advisor.annotate_recommendation_with_subdecks(rec)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"Deste oneri hatasi: {exc}") from exc


@app.post("/api/decks/compare")
async def compare_deck_endpoint(payload: DeckComparePayload):
    try:
        return await asyncio.to_thread(
            deck_advisor.compare_pasted_deck, payload.candidate_text, payload.ref_deck_name
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"Deste karsilastirma hatasi: {exc}") from exc


@app.post("/api/reports/estimate")
async def estimate_report(payload: FullReportPayload):
    return await asyncio.to_thread(
        report_jobs.estimate_report_plan,
        payload.deck_name,
        payload.deck_family,
        payload.format_name,
        payload.limit,
        payload.force_deck_rec,
        payload.eco_matches,
    )


@app.post("/api/reports/start")
async def start_report(payload: FullReportPayload):
    try:
        job = await report_jobs.start_report_job(
            deck_name=payload.deck_name,
            deck_family=payload.deck_family,
            format_name=payload.format_name,
            limit=payload.limit,
            force_deck_rec=payload.force_deck_rec,
            eco_matches=payload.eco_matches,
            sel_val=payload.sel_val,
        )
        return {"job": job}
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except RuntimeError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@app.get("/api/reports/active")
def get_active_report():
    return {"job": report_jobs.get_job_status()}


@app.post("/api/reports/cancel")
def cancel_active_report():
    return {"job": report_jobs.cancel_report_job()}


@app.post("/api/reports/dismiss")
def dismiss_active_report():
    return {"ok": report_jobs.dismiss_report_job()}


@app.post("/api/decks/full-report/stream")
async def full_report_stream(payload: FullReportPayload):
    """Tek akista: incelenmemis maclari analiz et -> coklu mac ozeti -> 3 kademeli kart onerisi (SSE)."""
    import json as _json

    deck_filter = payload.deck_name.strip() if payload.deck_name and payload.deck_name.strip() else None
    family_filter = payload.deck_family.strip() if payload.deck_family and payload.deck_family.strip() else None
    format_name = payload.format_name.strip() or "Standard"
    limit = max(1, min(payload.limit, 15))

    def _sse(event_type: str, data: dict) -> str:
        return f"data: {_json.dumps({'type': event_type, **data}, ensure_ascii=False)}\n\n"

    async def _gen():
        try:
            if not coach.get_api_key():
                yield _sse("error", {"message": "Gemini API anahtari ayarlanmamis. Ayarlar'dan gir."})
                return

            listed = db.list_matches(limit=limit, deck_name=deck_filter, deck_family=family_filter)
            # Kart onerisi icin somut deste adi (en son oynanan surum veya secili deste)
            target_deck = deck_filter or (listed[0]["deck_name"] if listed else None) or family_filter
            cross_label = deck_filter or (f"{family_filter} (Tum Surumler)" if family_filter else None)

            min_matches = int(db.get_setting("min_matches_for_rec", "5") or 5)
            version_match_count = len(db.list_matches(limit=50, deck_name=target_deck)) if target_deck else 0
            should_run_deck_rec = bool(target_deck) and (
                payload.force_deck_rec or min_matches <= 0 or version_match_count >= min_matches
            )

            unanalyzed = [m for m in listed if not m["has_analysis"]]
            has_matches = len(listed) > 0
            total_steps = len(unanalyzed) + (1 if has_matches else 0) + (1 if should_run_deck_rec else 0)
            done_steps = 0

            yield _sse(
                "plan",
                {
                    "total_steps": total_steps,
                    "unanalyzed_count": len(unanalyzed),
                    "total_matches": len(listed),
                    "target_deck": target_deck,
                    "cross_label": cross_label,
                    "should_run_deck_rec": should_run_deck_rec,
                    "version_match_count": version_match_count,
                    "min_matches": min_matches,
                },
            )

            # Adim 1: Free-Tier kota dostu sirali mac analizi (429 carpmasini onler)
            for idx, m in enumerate(unanalyzed, start=1):
                yield _sse(
                    "progress",
                    {
                        "stage": "match",
                        "done": done_steps,
                        "total": total_steps,
                        "message": f"Mac analizi ({idx}/{len(unanalyzed)}): #{m['id']} ({m.get('deck_name') or '-'}, {m['turns']} tur) inceleniyor...",
                    },
                )
                try:
                    full_m = db.get_match(m["id"])
                    if full_m:
                        await asyncio.to_thread(coach.analyze_match, full_m)
                    done_steps += 1
                    yield _sse(
                        "match_done",
                        {
                            "match_id": m["id"],
                            "done": done_steps,
                            "total": total_steps,
                            "message": f"✓ Mac #{m['id']} ({m.get('deck_name') or '-'}) analizi tamamlandi.",
                        },
                    )
                except Exception as exc:
                    done_steps += 1
                    yield _sse(
                        "warn",
                        {
                            "done": done_steps,
                            "total": total_steps,
                            "message": f"⚠ Mac #{m['id']} analizinde hata (atlandi): {exc}",
                        },
                    )
                # Free-Tier RPM/TPM kotasini korimak icin adimlar arasi kisa nefes payi
                await asyncio.sleep(2.0)

            # Adim 2: Coklu mac ozeti (deste raporu)
            insight = None
            if has_matches:
                yield _sse(
                    "progress",
                    {
                        "stage": "cross",
                        "done": done_steps,
                        "total": total_steps,
                        "message": f"Deste kocu ozeti hazirlaniyor ({len(listed)} mac birlestiriliyor)...",
                    },
                )
                full_matches = [fm for item in listed if (fm := db.get_match(item["id"]))]
                insight = await asyncio.to_thread(coach.synthesize_matches, full_matches, None, cross_label)
                done_steps += 1
                yield _sse(
                    "cross_done",
                    {
                        "done": done_steps,
                        "total": total_steps,
                        "insight": insight,
                        "message": "✓ Deste kocu ozeti hazir!",
                    },
                )
                if target_deck:
                    await asyncio.sleep(2.0)

            # Adim 3: 3 kademeli kart onerisi (min mac siniri kontroluyle)
            rec = None
            if target_deck and should_run_deck_rec:
                yield _sse(
                    "progress",
                    {
                        "stage": "deck",
                        "done": done_steps,
                        "total": total_steps,
                        "message": f"'{target_deck}' icin koleksiyon + ozet verisiyle 3 kademeli kart onerisi uretiliyor...",
                    },
                )
                rec = await asyncio.to_thread(
                    deck_advisor.generate_deck_recommendations, target_deck, format_name
                )
                done_steps += 1
                yield _sse(
                    "deck_done",
                    {
                        "done": done_steps,
                        "total": total_steps,
                        "recommendation": rec,
                        "message": "✓ 3 kademeli kart onerisi hazir!",
                    },
                )
            elif target_deck and not should_run_deck_rec:
                yield _sse(
                    "warn",
                    {
                        "done": done_steps,
                        "total": total_steps,
                        "message": f"ℹ Kart onerisi atlandi: '{target_deck}' surumuyle {version_match_count}/{min_matches} mac oynandi. Kisir donguyu onlemek icin bu surumle en az {min_matches} mac tamamlandiginda yeni kart onerisi uretilir.",
                    },
                )

            yield _sse(
                "complete",
                {
                    "done": total_steps,
                    "total": total_steps,
                    "insight": insight,
                    "recommendation": rec,
                    "message": "✓ Tam rapor tamamlandi!",
                },
            )
        except Exception as exc:
            yield _sse("error", {"message": f"Rapor akisinda hata: {exc}"})

    return StreamingResponse(
        _gen(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@app.get("/api/deck-chat")
def get_deck_chat(deck_family: str, scope: str, limit: int = 50):
    fam = deck_family.strip()
    sc = scope.strip()
    if not fam or sc not in ("coaching", "deckbuilder"):
        raise HTTPException(status_code=400, detail="Gecersiz deck_family veya scope.")
    return {"messages": db.list_deck_chat_messages(fam, sc, limit=limit)}


@app.delete("/api/deck-chat")
def delete_deck_chat(deck_family: str, scope: str):
    fam = deck_family.strip()
    sc = scope.strip()
    if not fam or sc not in ("coaching", "deckbuilder"):
        raise HTTPException(status_code=400, detail="Gecersiz deck_family veya scope.")
    deleted = db.clear_deck_chat(fam, sc)
    return {"ok": True, "deleted": deleted}


@app.post("/api/deck-chat/stream")
async def deck_chat_stream(payload: DeckChatPayload):
    import json as _json

    fam = payload.deck_family.strip()
    sc = payload.scope.strip()
    concrete = (payload.concrete_deck or fam).strip()
    fmt = payload.format_name.strip() or "Standard"
    if not fam or sc not in ("coaching", "deckbuilder"):
        raise HTTPException(status_code=400, detail="Gecersiz deck_family veya scope.")
    if not payload.message.strip():
        raise HTTPException(status_code=400, detail="Mesaj bos olamaz.")

    async def _gen():
        async for ev in harness.run_deck_chat_stream(fam, concrete, fmt, sc, payload.message):
            yield f"data: {_json.dumps(ev, ensure_ascii=False)}\n\n"

    return StreamingResponse(
        _gen(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@app.post("/api/deck-chat/apply-draft")
async def apply_chat_draft(payload: ApplyDraftPayload):
    dn = payload.deck_name.strip()
    if not dn or not payload.draft:
        raise HTTPException(status_code=400, detail="Gecersiz deste adi veya taslak.")
    try:
        return await asyncio.to_thread(
            deck_advisor.apply_chat_draft_to_recommendations,
            dn,
            payload.format_name.strip() or "Standard",
            payload.draft,
            payload.model,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"Taslak kaydetme hatasi: {exc}") from exc


@app.get("/api/decks/family-tree")
async def get_deck_family_tree_endpoint(deck_family: str):
    fam = deck_family.strip()
    if not fam:
        raise HTTPException(status_code=400, detail="deck_family bos olamaz.")
    try:
        return await asyncio.to_thread(deck_advisor.get_deck_family_tree, fam)
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"Deste ailesi okuma hatasi: {exc}") from exc


@app.get("/api/card-image")
async def get_card_image(name: str, variant: str = "normal", grp_id: int | None = None):
    path = await asyncio.to_thread(images.get_card_image_path, name, variant, grp_id)
    if not path:
        raise HTTPException(status_code=404, detail="Kart gorseli bulunamadi.")
    return FileResponse(
        path,
        media_type="image/jpeg",
        headers={"Cache-Control": "public, max-age=604800"},
    )


@app.get("/api/settings")
def get_settings():
    api_key = coach.get_api_key()
    masked = f"{api_key[:6]}...{api_key[-4:]}" if api_key and len(api_key) > 12 else ("Ayarli" if api_key else "")
    return {
        "has_api_key": bool(api_key),
        "api_key_masked": masked,
        "gemini_model": coach.get_strategy_model(),
        "gemini_match_model": coach.get_match_model(),
        "gemini_strategy_model": coach.get_strategy_model(),
        "min_matches_for_rec": int(db.get_setting("min_matches_for_rec", "5") or 5),
        "available_models": coach.AVAILABLE_MODELS,
        "mtga_dir": db.get_setting("mtga_dir") or "",
        "overwolf_dir": db.get_setting("overwolf_dir") or "",
        "data_dir": str(paths.APP_DATA_DIR),
        "mtga_status": _get_mtga_status(),
    }


@app.post("/api/settings")
def update_settings(payload: SettingsPayload):
    if payload.gemini_api_key is not None:
        cleaned = payload.gemini_api_key.strip()
        if cleaned:
            db.set_setting("gemini_api_key", security.protect_secret(cleaned))
    if payload.gemini_match_model is not None and payload.gemini_match_model.strip():
        db.set_setting("gemini_match_model", payload.gemini_match_model.strip())
    if payload.gemini_strategy_model is not None and payload.gemini_strategy_model.strip():
        db.set_setting("gemini_strategy_model", payload.gemini_strategy_model.strip())
        db.set_setting("gemini_model", payload.gemini_strategy_model.strip())
    elif payload.gemini_model is not None and payload.gemini_model.strip():
        db.set_setting("gemini_model", payload.gemini_model.strip())
    if payload.min_matches_for_rec is not None:
        db.set_setting("min_matches_for_rec", str(max(0, min(payload.min_matches_for_rec, 50))))
    if payload.mtga_dir is not None:
        new_dir = payload.mtga_dir.strip()
        old_dir = db.get_setting("mtga_dir") or ""
        db.set_setting("mtga_dir", new_dir)
        if new_dir != old_dir:
            deck_advisor._inventory_cache = None
            images.clear_cache()
            if _sync_wake is not None:
                _sync_wake.set()
    if payload.overwolf_dir is not None:
        new_ow = payload.overwolf_dir.strip()
        old_ow = db.get_setting("overwolf_dir") or ""
        db.set_setting("overwolf_dir", new_ow)
        if new_ow != old_ow:
            deck_advisor._inventory_cache = None
    return get_settings()


@app.post("/api/system/open-url")
def open_external_url(payload: OpenUrlPayload):
    url = payload.url.strip()
    if url not in _ALLOWED_EXTERNAL_URLS:
        raise HTTPException(status_code=400, detail="Bu URL guvenlik nedeniyle acilamaz.")
    webbrowser.open(url)
    return {"ok": True}


@app.post("/api/system/open-data-dir")
def open_data_dir():
    d = paths.ensure_data_dir()
    try:
        os.startfile(str(d))  # type: ignore[attr-defined]
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc
    return {"ok": True, "path": str(d)}


@app.post("/api/system/pick-mtga-dir")
async def pick_mtga_dir():
    if _folder_picker_cb is None:
        return {"ok": False, "path": None, "detail": "Klasor secici bu modda kullanilamiyor."}
    selected = await asyncio.to_thread(_folder_picker_cb)
    return {"ok": bool(selected), "path": selected}


@app.post("/api/system/shutdown")
def shutdown_server():
    if _shutdown_cb is not None:
        _shutdown_cb()
        return {"ok": True}
    return {"ok": False}
