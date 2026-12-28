"""Faz 2: Koleksiyon, Wildcard, Aday Deste Karsilastirma ve AI Deste/Kart Oneri Motoru."""
import json
import os
import re
import sqlite3
from collections import Counter
from pathlib import Path
from typing import Any

from app import coach, db, paths
from app.mtga import mtga_data as mdata
from app.mtga import mtga_game as mgame

BASIC_LANDS = {"swamp", "forest", "plains", "island", "mountain", "wastes"}
RARITY_MAP = {1: "land", 2: "common", 3: "uncommon", 4: "rare", 5: "mythic"}
RARITY_ORDER = {"mythic": 0, "rare": 1, "uncommon": 2, "common": 3, "land": 4, "unknown": 5}

DECK_ADVICE_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "diagnosis": {
            "type": "string",
            "description": "Mevcut destenin guclu ve zayif yanlarini (mac verisi ve egriye gore) ozetleyen 2-3 cumle.",
        },
        "tiers": {
            "type": "array",
            "description": "3 kademeli yukseltme onerisi: 0 Wildcard, Ekonomik ve Tam Meta/Hedef.",
            "items": {
                "type": "object",
                "properties": {
                    "tier": {"type": "string", "enum": ["zero_wc", "budget", "full_meta"]},
                    "title": {"type": "string"},
                    "summary": {"type": "string"},
                    "estimated_winrate_delta": {
                        "type": "string",
                        "description": "Bu degisikligin uzun vadede beklenen tahmini kazanma orani artisi araligi (or. '+%1-2', '+%2-4', '+%3-5'). Abartma, gercekci ol.",
                    },
                    "winrate_rationale": {
                        "type": "string",
                        "description": "Bu tahmini artisin hangi eslesmelerde ve neden olusacagini aciklayan 1 kisa cumle.",
                    },
                    "cuts": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "properties": {
                                "name": {"type": "string"},
                                "qty": {"type": "integer"},
                                "reason": {"type": "string"},
                            },
                            "required": ["name", "qty", "reason"],
                        },
                    },
                    "adds": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "properties": {
                                "name": {"type": "string"},
                                "qty": {"type": "integer"},
                                "reason": {"type": "string"},
                            },
                            "required": ["name", "qty", "reason"],
                        },
                    },
                },
                "required": [
                    "tier",
                    "title",
                    "summary",
                    "estimated_winrate_delta",
                    "winrate_rationale",
                    "cuts",
                    "adds",
                ],
            },
        },
    },
    "required": ["diagnosis", "tiers"],
}

_inventory_cache: dict[str, Any] | None = None


def _get_game_dir() -> Path:
    override = os.environ.get("MTGA_DIR") or db.get_setting("mtga_dir")
    return mdata.find_game_dir(override)


def parse_arena_deck(text: str) -> tuple[Counter, Counter]:
    """MTG Arena import bicimindeki metni (mainboard, sideboard) olarak ayristirir."""
    main: Counter[str] = Counter()
    side: Counter[str] = Counter()
    target = main
    line_re = re.compile(r"^(\d+)\s+(.+?)(?:\s+\([A-Z0-9]{2,5}\)\s+\S+)?\s*$")

    for raw in text.splitlines():
        line = raw.strip()
        if not line:
            continue
        low = line.lower()
        if low in ("deck", "mainboard", "maindeck", "commander", "companion"):
            target = main
            continue
        if low == "sideboard":
            target = side
            continue
        m = line_re.match(line)
        if m:
            qty = int(m.group(1))
            name = m.group(2).strip()
            target[name] += qty
    return main, side


def _norm_card_name(raw: str | None) -> str:
    if not raw:
        return ""
    return re.sub(r"\s+", " ", raw.replace("///", "//")).strip()


def _load_db_rarities(db_path: str) -> dict[str, str]:
    rarities: dict[str, str] = {}
    uri = Path(db_path).as_uri() + "?mode=ro"
    conn = sqlite3.connect(uri, uri=True)
    try:
        cur = conn.cursor()
        cur.execute(
            """
            SELECT l.Loc, c.Rarity
            FROM Cards c
            JOIN Localizations_enUS l ON c.TitleId = l.LocId
            WHERE c.IsToken = 0 AND c.IsPrimaryCard = 1
            """
        )
        for loc, rar in cur.fetchall():
            if loc:
                key = _norm_card_name(loc).lower()
                if key not in rarities:
                    rarities[key] = RARITY_MAP.get(rar, "unknown")
    finally:
        conn.close()
    return rarities


COLLECTION_CACHE_PATH = paths.COLLECTION_CACHE_PATH
WORKSPACE_COLLECTION_PATH = (
    paths.APP_DATA_DIR / "collection.json"
    if paths.IS_FROZEN
    else (paths.APP_DATA_DIR / "collection.json" if (paths.APP_DATA_DIR / "collection.json").exists() else paths.BUNDLE_DIR / "collection.json")
)


def _apply_played_decks_floor(owned: Counter[str], owned_display: dict[str, str]) -> None:
    """Arena eksik kartla mac oynatmadigi icin oynanan maclardaki deste kartlarini en az o adette sahip sayar."""
    try:
        for m in db.list_matches(limit=50):
            full = db.get_match(m["id"])
            for item in (full or {}).get("deck_list") or []:
                nm = _norm_card_name(item.get("name"))
                qty = int(item.get("qty", 0))
                if not nm or qty <= 0:
                    continue
                low = nm.lower()
                if low in BASIC_LANDS:
                    continue
                if owned[low] < qty:
                    owned[low] = qty
                    owned_display.setdefault(low, nm)
    except Exception:
        pass


def load_inventory(force: bool = False) -> dict[str, Any]:
    """Wildcard, koleksiyon ve logdaki desteleri okur (bellekte + diskte onbellekler)."""
    global _inventory_cache
    if _inventory_cache is not None and not force:
        return _inventory_cache

    game_dir = None
    card_db_file = None
    rarities: dict[str, str] = {}
    decks_error = None
    try:
        game_dir = _get_game_dir()
        card_db_file = mdata.card_db_path(game_dir)
        rarities = _load_db_rarities(card_db_file)
    except (mdata.MtgaError, SystemExit, Exception) as exc:
        decks_error = str(exc)

    wildcards: dict[str, int] = {}
    log_decks: list[dict] = []
    if game_dir is not None:
        try:
            d_info = mdata.decks(game_dir, True)
            wildcards = d_info.get("wildcards") or {}
            log_decks = d_info.get("decks") or []
        except (mdata.MtgaError, SystemExit, Exception) as exc:
            decks_error = str(exc)

    owned: Counter[str] = Counter()
    owned_display: dict[str, str] = {}
    cache_file_time = None
    collection_error = None
    collection_source = "live"
    unique_owned = 0
    c_info = None

    if game_dir is not None:
        try:
            overwolf_override = os.environ.get("OVERWOLF_DIR") or db.get_setting("overwolf_dir")
            c_info = mdata.collection(game_dir, overwolf_override=overwolf_override)
            if c_info and c_info.get("cards"):
                COLLECTION_CACHE_PATH.parent.mkdir(parents=True, exist_ok=True)
                COLLECTION_CACHE_PATH.write_text(
                    json.dumps(c_info, ensure_ascii=False), encoding="utf-8"
                )
        except (mdata.MtgaError, SystemExit, Exception) as exc:
            collection_error = str(exc)

    # AetherHub LevelDB .log -> .ldb sikistirmasi yaptiysa yedek onbellege dus
    if not c_info or not c_info.get("cards"):
        for fallback_path, src_label in (
            (COLLECTION_CACHE_PATH, "cached"),
            (WORKSPACE_COLLECTION_PATH, "workspace_backup"),
        ):
            if fallback_path.exists():
                try:
                    c_info = json.loads(fallback_path.read_text(encoding="utf-8"))
                    if c_info.get("cards"):
                        collection_source = src_label
                        collection_error = None
                        break
                except Exception:
                    pass

    if c_info and c_info.get("cards"):
        cache_file_time = c_info.get("cacheFileTime")
        cards = c_info.get("cards") or []
        unique_owned = len(cards)
        for card in cards:
            name = _norm_card_name(card.get("name"))
            if not name:
                continue
            low = name.lower()
            owned[low] += int(card.get("quantity", 0))
            owned_display.setdefault(low, name)
            if card.get("rarity"):
                rarities[low] = card["rarity"]

    _apply_played_decks_floor(owned, owned_display)
    if unique_owned == 0 and owned:
        unique_owned = len(owned)
        collection_source = "played_decks_only"

    deck_tiles = _load_deck_tiles(game_dir) if game_dir is not None else {}

    if log_decks:
        try:
            snaps = []
            for ld in log_decks:
                nm = (ld.get("name") or "").strip()
                if not nm:
                    continue
                tile = deck_tiles.get(nm.lower()) or {}
                dlist = [
                    {"name": _norm_card_name(it["name"]), "qty": int(it["quantity"])}
                    for it in (ld.get("MainDeck") or [])
                    if it.get("name") and int(it.get("quantity", 0)) > 0
                ]
                snaps.append(
                    {
                        "deck_name": nm,
                        "format_name": ld.get("format"),
                        "tile_grp_id": tile.get("tile_grp_id"),
                        "tile_card_name": tile.get("tile_card_name"),
                        "deck_list": dlist,
                    }
                )
            db.upsert_deck_snapshots(snaps)
        except Exception:
            pass

    _inventory_cache = {
        "game_dir": str(game_dir) if game_dir is not None else None,
        "card_db": card_db_file,
        "wildcards": {
            "common": int(wildcards.get("WildCardCommons", 0)),
            "uncommon": int(wildcards.get("WildCardUnCommons", 0)),
            "rare": int(wildcards.get("WildCardRares", 0)),
            "mythic": int(wildcards.get("WildCardMythics", 0)),
        },
        "owned": owned,
        "owned_display": owned_display,
        "unique_owned": unique_owned,
        "cache_file_time": cache_file_time,
        "collection_source": collection_source,
        "rarities": rarities,
        "log_decks": log_decks,
        "deck_tiles": deck_tiles,
        "decks_error": decks_error,
        "collection_error": collection_error,
    }
    return _inventory_cache


def _load_deck_tiles(game_dir: Path) -> dict[str, dict[str, Any]]:
    """Player.log StartHook DeckSummaries icinden her destenin gercek Arena kapak kartini (DeckTileId) okur."""
    tiles: dict[str, dict[str, Any]] = {}
    try:
        hook = mdata.start_hook()
        summaries = hook.get("DeckSummaries") or []
        if not summaries:
            return tiles
        cdb = mdata.CardDb(game_dir)
        try:
            for s in summaries:
                nm = (s.get("Name") or "").strip()
                tid = s.get("DeckTileId")
                if not nm or not tid:
                    continue
                tname = _norm_card_name(cdb.name(int(tid)))
                if tname:
                    tiles[nm.lower()] = {"tile_grp_id": int(tid), "tile_card_name": tname}
        finally:
            cdb.conn.close()
    except (mdata.MtgaError, SystemExit, Exception):
        return tiles
    return tiles


def get_deck_family_tree(deck_family: str) -> dict[str, Any]:
    """Bir deste ailesindeki ana desteyi ve tum alt surumleri kapak gorselleri, renkler ve kart farklariyla doner."""
    from app import harness_tools  # dongusel importu onle

    inv = load_inventory()
    card_index = harness_tools.get_card_index(Path(inv["game_dir"])) if inv.get("game_dir") else None
    deck_tiles = inv.get("deck_tiles") or {}
    snapshots = db.list_deck_snapshots(deck_family)
    snap_by_low = {s["deck_name"].lower(): s for s in snapshots}
    live_arena_names = {
        (ld.get("name") or "").strip().lower() for ld in (inv.get("log_decks") or []) if ld.get("name")
    }
    has_live_arena = bool(live_arena_names)
    color_order = ("W", "U", "B", "R", "G")

    entries_by_name: dict[str, dict[str, Any]] = {}

    # 1. Oynanan maclardan gelen desteler (SQLite)
    for d in db.get_summary_stats().get("decks") or []:
        dn = d.get("name") or ""
        if not dn or dn == "Bilinmeyen Deste":
            continue
        fam, ver = db.split_deck_family(dn)
        if fam != deck_family:
            continue
        counter: Counter[str] = Counter()
        card_texts: dict[str, Any] = {}
        fmt_name = None
        for m in db.list_matches(limit=5, deck_name=dn):
            full = db.get_match(m["id"])
            if full and full.get("deck_list"):
                for item in full["deck_list"]:
                    counter[_norm_card_name(item["name"])] += int(item["qty"])
                card_texts = full.get("card_texts") or {}
                raw_fmt = full.get("format") or ""
                if raw_fmt and not raw_fmt.startswith("SuperFormat_"):
                    fmt_name = raw_fmt
                break
        entries_by_name[dn.lower()] = {
            "name": dn,
            "version": ver,
            "source": "played",
            "wins": int(d.get("wins", 0)),
            "losses": int(d.get("losses", 0)),
            "total": int(d.get("total", 0)),
            "format": fmt_name,
            "counter": counter,
            "card_texts": card_texts,
        }

    # 2. Player.log'da olup henuz oynanmamis ayni ailedeki MTGA desteleri
    for ld in inv.get("log_decks") or []:
        dn = (ld.get("name") or "").strip()
        if not dn:
            continue
        fam, ver = db.split_deck_family(dn)
        if fam != deck_family:
            continue
        key = dn.lower()
        if key in entries_by_name:
            if not entries_by_name[key]["format"] and ld.get("format"):
                entries_by_name[key]["format"] = ld.get("format")
            if not entries_by_name[key]["counter"]:
                c_tmp: Counter[str] = Counter()
                for item in ld.get("MainDeck") or []:
                    c_tmp[_norm_card_name(item["name"])] += int(item["quantity"])
                entries_by_name[key]["counter"] = c_tmp
            continue
        c_new: Counter[str] = Counter()
        for item in ld.get("MainDeck") or []:
            c_new[_norm_card_name(item["name"])] += int(item["quantity"])
        entries_by_name[key] = {
            "name": dn,
            "version": ver,
            "source": "arena",
            "wins": 0,
            "losses": 0,
            "total": 0,
            "format": ld.get("format"),
            "counter": c_new,
            "card_texts": {},
        }

    # 3. Kalici arsivde (deck_snapshots) olup Arena'dan silinmis desteler
    for snap in snapshots:
        dn = (snap.get("deck_name") or "").strip()
        if not dn:
            continue
        key = dn.lower()
        if key in entries_by_name:
            if not entries_by_name[key]["format"] and snap.get("format_name"):
                entries_by_name[key]["format"] = snap.get("format_name")
            if not entries_by_name[key]["counter"] and snap.get("deck_list"):
                c_tmp: Counter[str] = Counter()
                for item in snap["deck_list"]:
                    c_tmp[_norm_card_name(item["name"])] += int(item["qty"])
                entries_by_name[key]["counter"] = c_tmp
            continue
        c_arch: Counter[str] = Counter()
        for item in snap.get("deck_list") or []:
            c_arch[_norm_card_name(item["name"])] += int(item["qty"])
        entries_by_name[key] = {
            "name": dn,
            "version": snap.get("deck_version") or db.split_deck_family(dn)[1],
            "source": "archived",
            "wins": 0,
            "losses": 0,
            "total": 0,
            "format": snap.get("format_name"),
            "counter": c_arch,
            "card_texts": {},
        }

    raw_list = list(entries_by_name.values())
    if not raw_list:
        return {"deck_family": deck_family, "base_name": None, "versions": []}

    # Ana desteyi sec: 'Orijinal' varsa o, yoksa en kisa adli deste
    base_entry = next((e for e in raw_list if e["version"] == "Orijinal"), None)
    if base_entry is None:
        base_entry = min(raw_list, key=lambda e: (len(e["name"]), e["name"].lower()))

    base_counter: Counter[str] = base_entry["counter"]
    base_norm_map: dict[str, str] = {}
    base_norm_qty: Counter[str] = Counter()
    for nm, q in base_counter.items():
        if q > 0:
            low = nm.lower()
            base_norm_map[low] = nm
            base_norm_qty[low] += q

    # Sirala: ana deste ilk, sonra oynananlar (cok mac -> az), sonra arena-only
    raw_list.sort(
        key=lambda e: (
            0 if e["name"] == base_entry["name"] else 1,
            0 if e["source"] == "played" else 1,
            -e["total"],
            e["name"].lower(),
        )
    )

    versions_out: list[dict[str, Any]] = []
    for e in raw_list:
        counter: Counter[str] = e["counter"]
        is_base = e["name"] == base_entry["name"]
        dn = e["name"]

        # Kapak karti: once canli Arena DeckTileId, sonra kalici arsiv, yoksa en yuksek nadirlikli toprak-disi kart
        tile = deck_tiles.get(dn.lower()) or snap_by_low.get(dn.lower())
        tile_grp_id = tile.get("tile_grp_id") if tile else None
        tile_card_name = tile.get("tile_card_name") if tile else None

        color_set: set[str] = set()
        fallback_best = None
        fallback_rank = (-1, -1)
        cur_norm_map: dict[str, str] = {}
        cur_norm_qty: Counter[str] = Counter()
        cards_out: list[dict[str, Any]] = []

        for cname, qty in counter.items():
            if qty <= 0:
                continue
            low = cname.lower()
            cur_norm_map[low] = cname
            cur_norm_qty[low] += qty

            c_info = card_index.lookup(cname) if card_index else None
            t_info = e["card_texts"].get(cname) or {}
            ctype = (c_info or {}).get("type") or t_info.get("type") or ""
            is_land = low in BASIC_LANDS or "land" in ctype.lower()
            mana_cost = t_info.get("manaCost") or (c_info or {}).get("mana_cost") or ""
            rarity = (c_info or {}).get("rarity") or _lookup_rarity(cname, inv["rarities"])

            if not is_land and c_info:
                for col in (c_info.get("colors") or c_info.get("color_identity") or []):
                    if col in color_order:
                        color_set.add(col)
                r_score = (5 - RARITY_ORDER.get(rarity, 5), c_info.get("cmc") or 0)
                if r_score > fallback_rank:
                    fallback_rank = r_score
                    fallback_best = cname

            diff_delta = 0 if is_base else (qty - base_norm_qty.get(low, 0))
            cards_out.append(
                {
                    "name": cname,
                    "qty": qty,
                    "mana_cost": mana_cost,
                    "rarity": rarity,
                    "is_land": is_land,
                    "diff_delta": diff_delta,
                }
            )

        if not tile_card_name:
            tile_card_name = fallback_best or (cards_out[0]["name"] if cards_out else None)

        cards_out.sort(key=lambda c: (1 if c["is_land"] else 0, c["name"].lower()))
        colors = [col for col in color_order if col in color_set] or ["C"]

        # Ana desteye gore fark (alt desteler icin)
        removed: list[dict[str, Any]] = []
        added: list[dict[str, Any]] = []
        if not is_base and base_norm_qty:
            all_keys = sorted(set(base_norm_qty.keys()) | set(cur_norm_qty.keys()))
            for k in all_keys:
                bq = base_norm_qty.get(k, 0)
                nq = cur_norm_qty.get(k, 0)
                if bq == nq:
                    continue
                disp = cur_norm_map.get(k) or base_norm_map.get(k) or k
                if bq > nq:
                    removed.append({"name": disp, "qty": bq - nq, "base_qty": bq, "new_qty": nq})
                else:
                    added.append({"name": disp, "qty": nq - bq, "base_qty": bq, "new_qty": nq})

        total_games = e["total"]
        winrate = round((e["wins"] / total_games) * 100) if total_games else None

        versions_out.append(
            {
                "name": dn,
                "version": e["version"],
                "is_base": is_base,
                "source": e["source"],
                "in_arena": (dn.lower() in live_arena_names) if has_live_arena else True,
                "format": e["format"] or "Standard",
                "wins": e["wins"],
                "losses": e["losses"],
                "total": total_games,
                "winrate": winrate,
                "total_cards": sum(counter.values()),
                "tile_grp_id": tile_grp_id,
                "tile_card_name": tile_card_name,
                "colors": colors,
                "cards": cards_out,
                "diff_from_base": {"removed": removed, "added": added},
                "arena_export": _format_arena_export(counter, export_name=dn),
            }
        )

    return {
        "deck_family": deck_family,
        "base_name": base_entry["name"],
        "versions": versions_out,
    }


def get_inventory_summary(force: bool = False) -> dict[str, Any]:
    inv = load_inventory(force=force)
    # Oynanan desteleri (SQLite'tan) + logdaki desteleri birlestir
    stats = db.get_summary_stats()
    played_names = {d["name"] for d in stats.get("decks") or [] if d["name"] != "Bilinmeyen Deste"}
    decks_out = []
    for d in stats.get("decks") or []:
        if d["name"] != "Bilinmeyen Deste":
            decks_out.append(
                {
                    "name": d["name"],
                    "source": "played",
                    "wins": d["wins"],
                    "losses": d["losses"],
                    "total": d["total"],
                }
            )
    for ld in inv["log_decks"]:
        nm = ld.get("name")
        if nm and nm not in played_names:
            decks_out.append(
                {
                    "name": nm,
                    "source": "arena",
                    "format": ld.get("format"),
                    "wins": 0,
                    "losses": 0,
                    "total": 0,
                }
            )
            played_names.add(nm)

    return {
        "wildcards": inv["wildcards"],
        "unique_owned": inv["unique_owned"],
        "cache_file_time": inv["cache_file_time"],
        "collection_source": inv.get("collection_source"),
        "decks_error": inv["decks_error"],
        "collection_error": inv["collection_error"],
        "decks": decks_out,
    }


def _lookup_owned(name: str, owned: Counter) -> int:
    low = _norm_card_name(name).lower()
    if low in BASIC_LANDS:
        return 999
    if low in owned:
        return min(4, owned[low])
    if "//" in low:
        front = low.split("//", 1)[0].strip()
        if front in owned:
            return min(4, owned[front])
    return 0


def _lookup_rarity(name: str, rarities: dict[str, str]) -> str:
    low = _norm_card_name(name).lower()
    if low in BASIC_LANDS:
        return "land"
    if low in rarities:
        return rarities[low]
    if "//" in low:
        front = low.split("//", 1)[0].strip()
        if front in rarities:
            return rarities[front]
    return "unknown"


def _resolve_deck_cards(deck_name: str, inv: dict[str, Any]) -> tuple[Counter[str], str | None]:
    """Deste kartlarini once oynanan maclardan, yoksa Player.log'daki StartHook destelerinden bulur."""
    log_fmt = None
    for ld in inv["log_decks"]:
        if (ld.get("name") or "").lower() == deck_name.lower():
            log_fmt = ld.get("format")
            break

    matches = db.list_matches(limit=5, deck_name=deck_name)
    for m in matches:
        full = db.get_match(m["id"])
        if full and full.get("deck_list"):
            c: Counter[str] = Counter()
            for item in full["deck_list"]:
                c[_norm_card_name(item["name"])] += int(item["qty"])
            raw_fmt = full.get("format") or ""
            detected_fmt = log_fmt if (not raw_fmt or raw_fmt.startswith("SuperFormat_")) else raw_fmt
            return c, detected_fmt

    for ld in inv["log_decks"]:
        if (ld.get("name") or "").lower() == deck_name.lower():
            c = Counter()
            for item in ld.get("MainDeck") or []:
                c[_norm_card_name(item["name"])] += int(item["quantity"])
            return c, ld.get("format")

    return Counter(), None


def evaluate_deck_cost(
    candidate_main: Counter[str],
    inv: dict[str, Any],
    ref_main: Counter[str] | None = None,
) -> dict[str, Any]:
    """Bir deste listesinin koleksiyona gore eksik kart ve wildcard maliyetini deterministik hesaplar."""
    owned = inv["owned"]
    rarities = inv["rarities"]
    wc = inv["wildcards"]

    ref_low: Counter[str] | None = None
    if ref_main is not None:
        ref_low = Counter()
        for k, v in ref_main.items():
            ref_low[k.lower()] += v

    total = sum(candidate_main.values())
    shared = 0
    missing = []
    wc_cost: Counter[str] = Counter()

    for name, qty in candidate_main.items():
        if qty <= 0:
            continue
        if ref_low is not None:
            r_qty = ref_low[name.lower()]
            if r_qty == 0 and "//" in name:
                r_qty = ref_low[name.split("//", 1)[0].strip().lower()]
            shared += min(qty, r_qty)

        have = _lookup_owned(name, owned)
        need = max(0, qty - have)
        if need > 0:
            rar = _lookup_rarity(name, rarities)
            wc_cost[rar] += need
            missing.append(
                {"name": name, "required": qty, "owned": have, "missing": need, "rarity": rar}
            )

    missing.sort(key=lambda x: (RARITY_ORDER.get(x["rarity"], 9), x["name"]))
    affordable = (
        wc_cost["mythic"] <= wc["mythic"]
        and wc_cost["rare"] <= wc["rare"]
        and wc_cost["uncommon"] <= wc["uncommon"]
        and wc_cost["common"] <= wc["common"]
        and wc_cost["unknown"] == 0
    )

    return {
        "total_cards": total,
        "shared_with_ref": shared if ref_low is not None else None,
        "wildcard_cost": {
            "mythic": wc_cost["mythic"],
            "rare": wc_cost["rare"],
            "uncommon": wc_cost["uncommon"],
            "common": wc_cost["common"],
            "other": wc_cost["land"] + wc_cost["unknown"],
        },
        "affordable": affordable,
        "missing": missing,
    }


def _check_cache_freshness(ref_main: Counter[str], owned: Counter[str]) -> str | None:
    missing_ref = []
    for name, qty in ref_main.items():
        if name.lower() in BASIC_LANDS:
            continue
        have = _lookup_owned(name, owned)
        if have < qty:
            missing_ref.append(f"{name} ({have}/{qty})")
    if missing_ref:
        sample = ", ".join(missing_ref[:5])
        return f"Koleksiyon onbellegi guncel olmayabilir; oynadigin destede eksik gorunen kartlar: {sample}"
    return None


def compare_pasted_deck(candidate_text: str, ref_deck_name: str | None = None) -> dict[str, Any]:
    """Yapistirilan Arena import listesini koleksiyon ve referans desteyle karsilastirir."""
    main, side = parse_arena_deck(candidate_text)
    if not main:
        raise ValueError("Gecerli bir MTG Arena deste listesi bulunamadi (or. '4 Healer's Hawk').")

    inv = load_inventory()
    ref_main: Counter[str] | None = None
    cache_warning = None
    if ref_deck_name:
        ref_main, _ = _resolve_deck_cards(ref_deck_name, inv)
        if ref_main:
            cache_warning = _check_cache_freshness(ref_main, inv["owned"])

    eval_res = evaluate_deck_cost(main, inv, ref_main=ref_main)
    return {
        "ref_deck": ref_deck_name,
        "wildcards": inv["wildcards"],
        "cache_file_time": inv["cache_file_time"],
        "cache_warning": cache_warning,
        "sideboard_count": sum(side.values()),
        **eval_res,
    }


def _format_arena_export(deck_counter: Counter[str], export_name: str | None = None) -> str:
    lines: list[str] = []
    if export_name:
        lines.extend(["About", f"Name {export_name}", ""])
    lines.append("Deck")
    for name, qty in sorted(deck_counter.items(), key=lambda kv: (kv[0].lower() in BASIC_LANDS, kv[0].lower())):
        if qty > 0:
            lines.append(f"{qty} {name}")
    return "\n".join(lines)


def _get_format_rules(format_name: str, card_db: mdata.CardDb) -> tuple[set[str] | None, set[str]]:
    """Format kurallarini kalici onbellek/seed destegiyle harness_tools uzerinden alir."""
    from app import harness_tools

    gd = None
    try:
        gd = _get_game_dir()
    except (mdata.MtgaError, SystemExit, Exception):
        gd = None
    rules = harness_tools.get_format_rules_cached(format_name, gd)
    return rules.get("sets"), set(rules.get("banned") or set())


def _is_card_legal_in_format(
    card_name: str,
    card_db: mdata.CardDb,
    legal_sets: set[str] | None,
    banned_low: set[str],
) -> bool:
    low = card_name.lower().strip()
    if low in BASIC_LANDS:
        return True
    if low in banned_low:
        return False
    if legal_sets is None:
        return True
    rows = card_db.conn.execute(
        """
        SELECT c.ExpansionCode FROM Cards c
        JOIN Localizations_enUS l ON c.TitleId = l.LocId
        WHERE lower(l.Loc) = ? AND c.IsToken = 0 AND c.IsPrimaryCard = 1
        """,
        (low,),
    ).fetchall()
    if not rows and "//" in low:
        front = low.split("//", 1)[0].strip()
        rows = card_db.conn.execute(
            """
            SELECT c.ExpansionCode FROM Cards c
            JOIN Localizations_enUS l ON c.TitleId = l.LocId
            WHERE lower(l.Loc) = ? AND c.IsToken = 0 AND c.IsPrimaryCard = 1
            """,
            (front,),
        ).fetchall()
    sets = {r[0] for r in rows}
    return bool(sets & legal_sets)


_CANDIDATE_BUCKETS = (
    ("interaction", "Etkilesim/Removal"),
    ("disruption_utility", "El Bozma/Koruma/Deger"),
    ("early_threats", "Erken Tehdit (1-2M)"),
    ("mid_threats", "Orta Tehdit (3M)"),
    ("top_end", "Ust Egri (4-5+M)"),
    ("lands", "Toprak"),
)
_INTERACTION_RE = re.compile(
    r"destroy target|exile target|deals \d+ damage|counter target|gets -\d+/-?\d+|"
    r"sacrifices a creature|sacrifice a creature|\bfight\b|\bbite\b|deals damage equal to",
    re.IGNORECASE,
)
_DISRUPTION_UTIL_RE = re.compile(
    r"\bdiscards?\b|reveals? (?:their|his or her) hand|look at target opponent's hand|"
    r"exile (?:a|up to .*?) (?:nonland )?card from (?:it|a graveyard)|exile .* graveyard|"
    r"\bhexproof\b|\bindestructible\b|\bdraws?\b|\bsurveil\b|\bscry\b|"
    r"search your library for a .* land|add \{",
    re.IGNORECASE,
)
_DUAL_OR_RAMP_RE = re.compile(r"enters tapped|pay 2 life|basic land|surveil 1|add \{", re.IGNORECASE)
_COLOR_TO_CODE = {
    "white": "W", "w": "W",
    "blue": "U", "u": "U",
    "black": "B", "b": "B",
    "red": "R", "r": "R",
    "green": "G", "g": "G",
}
_CODE_TO_COLOR_NAME = {"W": "White", "U": "Blue", "B": "Black", "R": "Red", "G": "Green"}
_RARITY_TIEBREAK = {"mythic": 1.35, "rare": 1.15, "uncommon": 0.65, "common": 0.2, "land": 0.2, "unknown": 0.0}
_OWNED_BUCKET_QUOTAS = {
    "interaction": 12,
    "disruption_utility": 8,
    "early_threats": 10,
    "mid_threats": 8,
    "top_end": 6,
    "lands": 4,
}
_CRAFT_BUCKET_QUOTAS = {
    "interaction": 10,
    "disruption_utility": 6,
    "early_threats": 8,
    "mid_threats": 6,
    "top_end": 4,
    "lands": 2,
}


def _normalize_color_codes(colors: set[str] | list[str]) -> set[str]:
    out: set[str] = set()
    for c in colors:
        code = _COLOR_TO_CODE.get(str(c).strip().lower())
        if code:
            out.add(code)
    return out


def _classify_candidate_bucket(card: dict[str, Any]) -> str:
    t_low = (card.get("type") or "").lower()
    if "land" in t_low:
        return "lands"
    cmc = int(card.get("cmc") if card.get("cmc") is not None else 99)
    txt = card.get("_search_text") or " ".join(card.get("abilities") or []).lower()
    is_creature = "creature" in t_low
    is_spell = ("instant" in t_low) or ("sorcery" in t_low) or ("enchantment" in t_low) or ("artifact" in t_low)

    if cmc <= 3 and is_spell and _INTERACTION_RE.search(txt):
        return "interaction"
    if cmc <= 3 and _DISRUPTION_UTIL_RE.search(txt):
        return "disruption_utility"
    if cmc <= 2 and (is_creature or "vehicle" in t_low):
        return "early_threats"
    if cmc == 3 and (is_creature or "planeswalker" in t_low or "enchantment" in t_low or "artifact" in t_low):
        return "mid_threats"
    if cmc <= 2 and _INTERACTION_RE.search(txt):
        return "interaction"
    return "top_end"


def _score_candidate(card: dict[str, Any], bucket: str, qty: int, for_owned: bool) -> float:
    cmc = int(card.get("cmc") if card.get("cmc") is not None else 6)
    txt = card.get("_search_text") or ""
    rarity = card.get("rarity") or "unknown"
    t_low = (card.get("type") or "").lower()
    score = _RARITY_TIEBREAK.get(rarity, 0.0)

    if bucket == "lands":
        ci_len = len(card.get("color_identity") or [])
        if ci_len >= 2:
            score += 3.0
        # Untapped dual / shock / fast / verge / surveil / creature lands
        if re.search(r"becomes a \d+/\d+", txt):
            score += 3.2
        if re.search(r"pay 2 life", txt):
            score += 3.2
        if re.search(r"enters tapped unless|activate only if you control|if you control a (?:plains|island|swamp|mountain|forest)", txt):
            score += 2.6
        if "surveil" in txt:
            score += 2.5
        if "draw a card" in txt:
            score += 1.4
        if "enters tapped." in txt and not re.search(r"surveil|becomes a \d+/\d+", txt):
            score -= 1.8
        if "gate" in t_low:
            score -= 1.0
    elif bucket == "interaction":
        if "instant" in t_low:
            score += 1.8
        score += max(0.0, 4.0 - cmc) * 1.1
        if re.search(r"destroy target (?:creature|permanent|artifact|enchantment)|exile target|counter target", txt):
            score += 2.0
        if "flash" in txt or "or planeswalker" in txt or "can't be countered" in txt:
            score += 0.7
        if "sacrifices" not in txt and "sacrifice " in txt and cmc == 1 and "artifact" in t_low:
            score -= 1.5  # Goblin Firebomb gibi pahali aktivasyonlu artefaktlar geriye
    elif bucket == "disruption_utility":
        score += max(0.0, 4.0 - cmc) * 0.9
        if re.search(r"reveals? (?:their|his or her) hand|look at target opponent's hand|target opponent discards|target player discards|discards? that card", txt):
            score += 3.2
        if re.search(r"exile .* graveyard", txt):
            score += 1.8
        if re.search(r"hexproof|indestructible|protection from", txt):
            score += 1.8
        if re.search(r"draw (?:a|two|\d+) card|surveil|scry", txt):
            score += 1.1
        if "instant" in t_low:
            score += 0.6
        if "equipment" in t_low:
            score -= 1.2
    elif bucket == "early_threats":
        score += max(0.0, 3.0 - cmc) * 0.9
        if re.search(r"flying|deathtouch|lifelink|haste|menace|flash|vigilance|ward|draw a card|surveil|look at target opponent's hand", txt):
            score += 1.4
        if "creature" in t_low:
            score += 0.8
    elif bucket == "mid_threats":
        if re.search(r"flying|deathtouch|lifelink|ward|draw a card|destroy target|exile target|token|return .* graveyard", txt):
            score += 1.6
        if "creature" in t_low or "planeswalker" in t_low or "enchantment" in t_low:
            score += 0.8
    else:  # top_end
        has_cheap_alt = bool(re.search(r"impending \d+—\{[0-3]|\bwarp\b|\bplot\b|\bprototype\b", txt))
        if cmc == 4:
            score += 2.5
        elif cmc == 5:
            score += 2.4 if has_cheap_alt else 1.5
        elif cmc >= 6:
            score += 0.2 if has_cheap_alt else -2.5  # 6+ MV sadece ucuz alternatif varsa veya cok sinirli girsin
        if re.search(r"destroy all|exile all|each opponent|return .* battlefield|return .* graveyard|draw", txt):
            score += 1.5

    # Dusuk kaliteli/sadece limited vanilya kartlardan kacin
    if bucket in ("early_threats", "mid_threats") and not (card.get("abilities") or []):
        score -= 1.0

    # Sahip olunan havuzda 3-4 kopya olan kartlara hafif bonus ver (tutarli deste kurulsun)
    if for_owned:
        score += min(qty, 4) * 0.35
    elif rarity in ("rare", "mythic"):
        score += 0.9

    return round(score, 3)


def _format_candidate_line(card: dict[str, Any], bucket_label: str, qty: int, for_craft: bool = False) -> str:
    ab = " | ".join(a.replace("\n", " ") for a in (card.get("abilities") or []))[:140]
    face_extra = ""
    if card.get("linked_faces"):
        f0 = card["linked_faces"][0]
        fab = " | ".join(a.replace("\n", " ") for a in (f0.get("abilities") or []))[:75]
        face_extra = f" // {f0.get('name')} ({f0.get('type')}): {fab}"
    cmc = card.get("cmc") if card.get("cmc") is not None else "-"
    if for_craft:
        qty_note = f"elde {qty}x — craft ile tamamlanabilir" if qty > 0 else "elde 0x — craft gerekir"
    else:
        qty_note = f"elde {qty}x"
    return (
        f"- {card['name']} [Rol:{bucket_label}] "
        f"({qty_note}, {card.get('rarity')}, {card.get('mana_cost') or '-'}, CMC:{cmc}, {card.get('type')}): "
        f"{ab}{face_extra}"
    )


def _pick_from_buckets(
    buckets: dict[str, list[tuple[float, int, dict[str, Any]]]],
    quotas: dict[str, int],
    target_total: int,
    for_craft: bool = False,
) -> list[str]:
    label_map = dict(_CANDIDATE_BUCKETS)
    picked: list[str] = []
    used_names: set[str] = set()
    remainders: dict[str, list[tuple[float, int, dict[str, Any]]]] = {}
    high_mv_count = 0

    for bkey, _blabel in _CANDIDATE_BUCKETS:
        items = sorted(buckets.get(bkey, []), key=lambda x: (-x[0], x[2].get("cmc") or 99, x[2]["name"]))
        q = quotas.get(bkey, 0)
        kept = 0
        rem: list[tuple[float, int, dict[str, Any]]] = []
        for entry in items:
            _sc, qty, card = entry
            if card["name_low"] in used_names:
                continue
            cmc = int(card.get("cmc") if card.get("cmc") is not None else 0)
            if bkey == "top_end" and cmc >= 6 and high_mv_count >= 2:
                rem.append(entry)
                continue
            if kept < q:
                picked.append(_format_candidate_line(card, label_map[bkey], qty, for_craft=for_craft))
                used_names.add(card["name_low"])
                kept += 1
                if bkey == "top_end" and cmc >= 6:
                    high_mv_count += 1
            else:
                rem.append(entry)
        remainders[bkey] = rem

    # Bos kalan slotlari once interaction/disruption/early/mid sepetlerinden dengeli doldur
    fill_order = ["interaction", "disruption_utility", "early_threats", "mid_threats", "top_end", "lands"]
    while len(picked) < target_total:
        added_any = False
        for bkey in fill_order:
            rem = remainders.get(bkey) or []
            while rem:
                _sc, qty, card = rem.pop(0)
                if card["name_low"] in used_names:
                    continue
                cmc = int(card.get("cmc") if card.get("cmc") is not None else 0)
                if bkey == "top_end" and cmc >= 6 and high_mv_count >= 2:
                    continue
                picked.append(_format_candidate_line(card, label_map[bkey], qty, for_craft=for_craft))
                used_names.add(card["name_low"])
                if bkey == "top_end" and cmc >= 6:
                    high_mv_count += 1
                added_any = True
                break
            if len(picked) >= target_total:
                break
        if not added_any:
            break
    return picked


def _collect_legal_candidates(
    card_db: mdata.CardDb | None,
    inv: dict[str, Any],
    deck_colors: set[str],
    deck_cards_low: set[str],
    legal_sets: set[str] | None,
    banned_low: set[str],
    format_name: str = "Standard",
    owned_limit: int = 48,
    craft_limit: int = 36,
) -> tuple[list[str], list[str]]:
    """Hedef formatta KESIN YASAL aday kartlari rol/egri/nadirlik dengeli 6 sepette secer."""
    from app import harness_tools

    owned = inv["owned"]
    color_codes = _normalize_color_codes(deck_colors)
    is_paper = (format_name or "Standard").strip().lower().replace(" ", "") in harness_tools.PAPER_FORMATS
    card_index = harness_tools.get_card_index(Path(inv["game_dir"]))

    owned_buckets: dict[str, list[tuple[float, int, dict[str, Any]]]] = {k: [] for k, _ in _CANDIDATE_BUCKETS}
    craft_buckets: dict[str, list[tuple[float, int, dict[str, Any]]]] = {k: [] for k, _ in _CANDIDATE_BUCKETS}

    for card in card_index.primary_cards:
        low = card["name_low"]
        if low in deck_cards_low or low in BASIC_LANDS or low in banned_low:
            continue
        if is_paper and card.get("is_digital_only"):
            continue
        if legal_sets is not None and not (card["sets"] & legal_sets):
            continue
        t_low = (card.get("type") or "").lower()
        if not t_low or any(bad in t_low for bad in ("scheme", "plane ", "vanguard", "conspiracy")):
            continue

        is_land = "land" in t_low
        card_cols = set(card.get("colors") or [])
        card_ci = set(card.get("color_identity") or [])
        if color_codes:
            if is_land:
                # Tek renkli destelerde cok renkli topraklari disla; 2+ renkli destelerde uyumlu dual'lari al
                if card_ci and not card_ci.issubset(color_codes):
                    continue
                if len(color_codes) == 1 and len(card_ci) >= 2:
                    continue
            else:
                if card_cols and not card_cols.issubset(color_codes):
                    continue
                if not card_cols and card_ci and not card_ci.issubset(color_codes):
                    continue

        bucket = _classify_candidate_bucket(card)
        qty = _lookup_owned(card["name"], owned)
        rarity = card.get("rarity") or "unknown"
        if qty > 0:
            sc = _score_candidate(card, bucket, qty, for_owned=True)
            owned_buckets[bucket].append((sc, qty, card))
        # Craft havuzuna hem 0x kartlar hem de 1-2x sahip olunan Rare/Mythic veya toprak yukseltmeleri girsin
        if qty == 0 or (qty in (1, 2) and (rarity in ("rare", "mythic") or is_land)):
            sc_c = _score_candidate(card, bucket, qty, for_owned=False)
            craft_buckets[bucket].append((sc_c, qty, card))

    owned_picked = _pick_from_buckets(owned_buckets, _OWNED_BUCKET_QUOTAS, owned_limit, for_craft=False)
    craft_picked = _pick_from_buckets(craft_buckets, _CRAFT_BUCKET_QUOTAS, craft_limit, for_craft=True)
    return owned_picked, craft_picked


def _next_ai_version(base_name: str, inv: dict[str, Any]) -> int:
    """Ayni deste ailesindeki mevcut surumlere bakarak bir sonraki AI surum numarasini (1, 2, 3...) dondurur."""
    candidates: set[str] = set()
    for d in db.get_summary_stats().get("decks") or []:
        if d.get("name"):
            candidates.add(d["name"])
    for ld in inv.get("log_decks") or []:
        if ld.get("name"):
            candidates.add(ld["name"])
    try:
        with db.get_conn() as conn:
            rows = conn.execute("SELECT DISTINCT deck_name FROM deck_recommendations").fetchall()
            for r in rows:
                if r["deck_name"]:
                    candidates.add(r["deck_name"])
    except Exception:
        pass

    max_ver = 0
    for name in candidates:
        fam, _ = db.split_deck_family(name)
        if fam != base_name:
            continue
        m_ver = re.search(r"_AI_v(\d+)", name, re.IGNORECASE)
        if m_ver:
            max_ver = max(max_ver, int(m_ver.group(1)))
        elif re.search(r"_AI_", name, re.IGNORECASE):
            count = len(re.findall(r"(?:^|[\s_-])AI(?=[\s_-]|$)", name, re.IGNORECASE))
            max_ver = max(max_ver, count)
    return max_ver + 1


def generate_deck_recommendations(
    deck_name: str, format_name: str = "Standard", model_override: str | None = None
) -> dict[str, Any]:
    """Mevcut deste + mac gecmisi + koleksiyon + wildcard butcesiyle 3 kademeli AI kart onerisi uretir."""
    inv = load_inventory()
    if not inv.get("game_dir"):
        raise ValueError("MTG Arena oyun klasoru bulunamadi. Kurulum Rehberi veya Ayarlar'dan klasoru sec.")
    ref_main, detected_fmt = _resolve_deck_cards(deck_name, inv)
    if not ref_main:
        raise ValueError(f"'{deck_name}' destesi icin kart listesi bulunamadi.")

    cache_warning = _check_cache_freshness(ref_main, inv["owned"])
    target_format = format_name or detected_fmt or "Standard"

    from app import harness_tools

    card_index = harness_tools.get_card_index(Path(inv["game_dir"]))
    card_db = mdata.CardDb(Path(inv["game_dir"]))
    cur_total = sum(ref_main.values())
    lands_cnt = creatures_cnt = spells_cnt = other_cnt = 0
    curve_buckets: Counter[int] = Counter()
    try:
        legal_sets, banned_low = _get_format_rules(target_format, card_db)
        deck_color_codes: set[str] = set()
        deck_card_lines: list[str] = []
        changeling_cards: list[str] = []
        for cname, qty in sorted(ref_main.items()):
            info = card_index.lookup(cname)
            if info:
                t_low = (info.get("type") or "").lower()
                if "changeling" in (info.get("_search_text") or ""):
                    changeling_cards.append(cname)
                if cname.lower() in BASIC_LANDS or "land" in t_low:
                    lands_cnt += qty
                    deck_color_codes.update(info.get("color_identity") or [])
                else:
                    if "creature" in t_low:
                        creatures_cnt += qty
                    elif "instant" in t_low or "sorcery" in t_low:
                        spells_cnt += qty
                    else:
                        other_cnt += qty
                    cmc = info.get("cmc")
                    if cmc is not None:
                        curve_buckets[min(int(cmc), 5)] += qty
                    deck_color_codes.update(info.get("colors") or info.get("color_identity") or [])
                ab = " | ".join(a.replace("\n", " ") for a in (info.get("abilities") or []))[:200]
                face_txt = ""
                if info.get("linked_faces"):
                    f0 = info["linked_faces"][0]
                    fab = " | ".join(a.replace("\n", " ") for a in (f0.get("abilities") or []))[:140]
                    face_txt = f" // {f0.get('name')} [{f0.get('mana_cost') or '-'}] {f0.get('type')}: {fab}"
                deck_card_lines.append(
                    f"- {qty}x {cname} [{info.get('mana_cost') or '-'}] {info.get('type')}: {ab}{face_txt}"
                )
                continue
            deck_card_lines.append(f"- {qty}x {cname}")

        deck_colors = {_CODE_TO_COLOR_NAME.get(c, c) for c in deck_color_codes}
        owned_candidates, craft_candidates = _collect_legal_candidates(
            card_db,
            inv,
            deck_color_codes,
            {k.lower() for k in ref_main},
            legal_sets,
            banned_low,
            format_name=target_format,
        )
    finally:
        card_db.conn.close()

    curve_str = ", ".join(
        f"{f'{mv}+M' if mv == 5 else f'{mv}M'}:{curve_buckets[mv]}"
        for mv in range(0, 6)
        if curve_buckets.get(mv, 0) > 0
    ) or "-"
    role_summary_line = (
        f"Deste Yapisi: Toplam {cur_total} kart | Toprak: {lands_cnt} | Yaratik: {creatures_cnt} | "
        f"Instant/Sorcery: {spells_cnt} | Enchantment/Artifact/PW: {other_cnt} | Mana Egrisi: {curve_str}"
    )

    # Bu desteyle oynanan son maclardan gercek performans & kocluk notlarini topla
    recent_matches = db.list_matches(limit=10, deck_name=deck_name)
    wins = sum(1 for m in recent_matches if m["winner"] == "SEN")
    losses = sum(1 for m in recent_matches if m["winner"] == "RAKIP")
    match_notes: list[str] = []
    for m in recent_matches[:6]:
        full = db.get_match(m["id"])
        st = m.get("stats") or {}
        line = f"- #{m['id']} ({m['winner']}, {m['turns']} tur, mana={st.get('mana_status')})"
        if full and full.get("analysis"):
            line += f" | Deste notu: {full['analysis'].get('deck_note', '')}"
        match_notes.append(line)

    # Yeni surumde 5'ten az mac varsa ailedeki diger surumlerden de son mac notlarini ekle
    fam_name, _ = db.split_deck_family(deck_name)
    if len(recent_matches) < 5:
        other_matches = [
            m for m in db.list_matches(limit=12, deck_family=fam_name) if m.get("deck_name") != deck_name
        ][:4]
        for om in other_matches:
            full = db.get_match(om["id"])
            st = om.get("stats") or {}
            line = f"- (Onceki surum {om.get('deck_version')} #{om['id']}, {om['winner']}, {om['turns']} tur, mana={st.get('mana_status')})"
            if full and full.get("analysis"):
                line += f" | Deste notu: {full['analysis'].get('deck_note', '')}"
            match_notes.append(line)

    cross = db.get_latest_cross_insight(deck_name=deck_name)
    if not cross:
        cross = db.get_latest_cross_insight(deck_name=f"{fam_name} (Tum Surumler)")
    if cross:
        match_notes.append(f"- Coklu Mac Ana Oneri: {cross.get('one_recommendation', '')}")
        match_notes.append(f"- Coklu Mac Deste Sinyali: {cross.get('deck_signal', '')}")
        for pat in (cross.get("recurring_patterns") or [])[:3]:
            match_notes.append(f"- Tekrarlayan Kalip: {pat.get('pattern', '')} ({pat.get('evidence', '')})")

    # Kısır donguyu (flip-flop) onlemek icin onceki oneriyi ve surum A/B performansini ekle
    prev_rec = db.get_latest_deck_recommendation(deck_name)
    history_lines: list[str] = []
    evo_prompt = db.format_family_evolution_prompt(db.build_family_evolution(fam_name))
    if evo_prompt:
        history_lines.append(evo_prompt)
    else:
        fam_stats = next((f for f in db.get_summary_stats().get("families", []) if f["family"] == fam_name), None)
        if fam_stats and len(fam_stats.get("versions") or []) > 1:
            ver_parts = [f"{v['version']}: {v['wins']}G/{v['losses']}M ({v['total']} mac)" for v in fam_stats["versions"]]
            history_lines.append("Surum A/B Performansi: " + " | ".join(ver_parts))
    if prev_rec:
        prev_tiers = prev_rec.get("tiers") or []
        if prev_tiers:
            t0 = prev_tiers[0]
            p_cuts = ", ".join(f"-{c['qty']} {c['name']}" for c in (t0.get("cuts") or []))
            p_adds = ", ".join(f"+{a['qty']} {a['name']}" for a in (t0.get("adds") or []))
            if p_cuts or p_adds:
                history_lines.append(
                    f"Onceki 0WC onerisi ({prev_rec.get('deck_name')}): Cikarilan [{p_cuts}] -> Eklenen [{p_adds}]"
                )

    # Kullanicinin deste sohbeti + mac soru-cevap tercihlerini yukle
    chat_lines: list[str] = []
    for scope_lbl, scope_key, lim in (
        ("Deste Kurma Sohbeti", "deckbuilder", 8),
        ("Kocluk Sohbeti", "coaching", 4),
    ):
        for cm in db.list_deck_chat_messages(fam_name, scope_key, limit=lim):
            role_lbl = "Kullanici" if cm.get("role") == "user" else "Koc"
            txt = (cm.get("content") or "").replace("\n", " ").strip()
            if len(txt) > 320:
                txt = txt[:320] + "..."
            if txt:
                chat_lines.append(f"- [{scope_lbl} - {role_lbl}]: {txt}")
    for qa in db.list_recent_match_qa_for_family(fam_name, limit=4):
        q_txt = (qa.get("question") or "").replace("\n", " ").strip()[:200]
        a_txt = (qa.get("answer") or "").replace("\n", " ").strip()[:260]
        if q_txt:
            chat_lines.append(f"- [Mac #{qa.get('match_db_id')} Q&A - Kullanici]: {q_txt}")
        if a_txt:
            chat_lines.append(f"- [Mac #{qa.get('match_db_id')} Q&A - Koc]: {a_txt}")

    wc = inv["wildcards"]
    prompt_parts = [
        f"Hedef Format: {target_format}",
        f"Deste Adi: {deck_name} (Toplam {cur_total} kart | Renkler: {', '.join(sorted(deck_colors)) or 'Bilinmiyor'})",
        role_summary_line,
        f"Son Mac Performansi: {wins}G / {losses}M ({len(recent_matches)} mac)",
        f"Wildcard Butcesi: {wc['mythic']} Mythic, {wc['rare']} Rare, {wc['uncommon']} Uncommon, {wc['common']} Common",
        "\n=== MEVCUT DESTE LISTESI VE KART METINLERI ===",
        "\n".join(deck_card_lines),
    ]
    if changeling_cards:
        prompt_parts.append(
            f"OTOMATIK SINERJI NOTU: Destede 'Changeling' ozellikli kartlar ({', '.join(changeling_cards)}) var; "
            "bunlar Demon dahil TUM yaratik tiplerini sayar (Unholy Annex vb. tip bagimli kartlarla dogrudan kombodur, "
            "siradan mana kaynagi sanip rastgele kesme)."
        )
    if chat_lines:
        prompt_parts.append("\n=== KULLANICININ SOHBET TERCIHLERI VE YONLENDIRMESI (YUKSEK ONCELIK) ===")
        prompt_parts.append(
            "Asagidaki sohbet tercihlerini (or. istenmeyen agir kartlar, istenen oyun hizi/rol) "
            "3 kademeli oneride oncelikle uygula; ancak format yasalligi, 60 kart ve koleksiyon sinirlarini ASLA ihlal etme:"
        )
        prompt_parts.append("\n".join(chat_lines))
    if match_notes:
        prompt_parts.append("\n=== GERCEK MAC GECMISI VE KOCLUK SINYALLERI ===")
        prompt_parts.append("\n".join(match_notes))
    if history_lines:
        prompt_parts.append("\n=== ONCEKI ITERASYON HAFIZASI (KISIR DONGUYU ONLE) ===")
        prompt_parts.append("\n".join(history_lines))
    if owned_candidates:
        prompt_parts.append(f"\n=== {target_format} YASAL — KULLANICININ KOLEKSIYONUNDAKI ADAY KARTLAR (0 WILDCARD) ===")
        prompt_parts.append("\n".join(owned_candidates))
    if craft_candidates:
        prompt_parts.append(f"\n=== {target_format} YASAL — CRAFT EDILEBILIR YUKSELTME ADAYLARI (EKONOMIK / TAM META) ===")
        prompt_parts.append("\n".join(craft_candidates))

    if cur_total > 60:
        diff60 = cur_total - 60
        sixty_rule = (
            f"- KRITIK (60 KART KURALI): Mevcut deste {cur_total} kart! Her kademede TAM 60 KARTA inmek icin "
            f"cikarilan kartlarin toplam adedi (sum(cuts.qty)), eklenen kartlarin toplam adedinden (sum(adds.qty)) "
            f"TAM {diff60} FAZLA olmalidir (sum(cuts.qty) - sum(adds.qty) == {diff60})."
        )
    elif cur_total < 60:
        diff60 = 60 - cur_total
        sixty_rule = (
            f"- KRITIK (60 KART KURALI): Mevcut deste {cur_total} kart! Her kademede TAM 60 KARTA cikmak icin "
            f"eklenen kartlarin toplam adedi (sum(adds.qty)), cikarilan kartlarin toplam adedinden (sum(cuts.qty)) "
            f"TAM {diff60} FAZLA olmalidir (sum(adds.qty) - sum(cuts.qty) == {diff60})."
        )
    else:
        sixty_rule = (
            "- KRITIK (60 KART KURALI): Her kademede cikarilan toplam kart sayisi (sum(cuts.qty)) ile "
            "eklenen toplam kart sayisi (sum(adds.qty)) ESIT olsun ki deste TAM 60 kart kalsin."
        )

    prompt_parts.append(
        "\nGorev:\n"
        "Bu deste icin birbirinden NET BICIMDE AYRISAN 3 kademeli yukseltme plani hazirla:\n"
        "1. 'zero_wc' (0 Wildcard - Hemen Test): YALNIZCA 'KULLANICININ KOLEKSIYONUNDAKI ADAY KARTLAR' "
        "listesinden veya mevcut destedeki kartlarin kopya sayisini degistirerek (eldeki kopya sayisini asmadan) "
        "0 Wildcard harcayarak en iyi listeyi uret.\n"
        "2. 'budget' (Ekonomik Yukseltme): 'CRAFT EDILEBILIR YUKSELTME ADAYLARI' listesindeki 0x veya 1-2x guclu "
        "Rare/Mythic kartlardan (veya mevcut destedeki 1-3 kopyali ana tehditleri 4'e tamamlamaktan) yararlanarak "
        "az sayida (1-4) wildcard ile en yuksek etkiyi veren yukseltmeyi oner. Koleksiyon zaten cok zenginse gereksiz "
        "zayif kart craft etme, ancak gercek guc artisi saglayan craft'lari 'budget' kademesinde one cikar.\n"
        "3. 'full_meta' (Tam Hedef / Meta): 'CRAFT EDILEBILIR YUKSELTME ADAYLARI' listesindeki en guclu 0x veya 1-2x "
        "Rare/Mythic/dual toprak hedeflerini + sahip olunan adaylari birlestirerek 'budget' kademesinden daha ileri "
        "ve farkli bir hedef meta listesi sun. 3 kademe ASLA ayni listeyi tekrar etmesin!\n"
        "KRITIK KURALLAR:\n"
        "- YALNIZCA yukarida verilen iki yasal aday listesindeki kartlari veya mevcut destedeki kartlari oner. "
        "Bu listelerin disindan eski/rotasyon disi kart KESINLIKLE onerme!\n"
        "- YALNIZCA mevcut destede gercekten bulunan kartlari cikar (destede olmayan karti asla 'cuts' icine yazma).\n"
        "- Temel topraklar haric hicbir kartin toplam kopya sayisi 4'u GECEMEZ (destede zaten 4 kopya olan bir karti 'adds' icine yazma!).\n"
        "- Onceki iterasyonda cikarilan kartlari, yeni surumun performansi acikca dusmedikce geri ekleme (kisir donguye girme).\n"
        "- SURUM A/B DEGISIKLIK HAFIZASI: Onceki surumden bu surume yapilan degisikliklerden maclarda ise yarayanlari "
        "(or. WR artisi, mana screw azalmasi, yeni eklenen kartin etkinligi) KORU; performansi dusuren degisiklikleri ise gerekcesiyle geri al.\n"
        f"{sixty_rule}\n"
        "- KOMBO & SINERJI KORUMA: Mevcut destedeki yaratik/tip sinerjilerini (or. Changeling + Demon, Room iki yuzleri vb.) "
        "ve mana dengesini koru. Yaratik sayisi dusuk bir desteye sacrifice motoru isteyen agir kartlar yigma; "
        "aggro/midrange destede topragi gereksiz kesip 5-6 manalik agir kartlar doldurma.\n"
        "- Kart adlarini tam Ingilizce MTG Arena adiyla yaz."
    )

    client = coach._make_client()
    model = model_override or coach.get_strategy_model()
    parsed, _, actual_model = coach._call_json_interaction(
        client,
        model=model,
        system_instruction=(
            "Sen uzman bir Magic: The Gathering deste kurucu (deckbuilder) ve meta analistisin. "
            "Verilen deste listesi, kart metinleri, rol dagilimi, gercek mac gecmisi, koleksiyon ve wildcard butcesine gore "
            "somut, dengeli, sinerjiyi koruyan ve tam 60 karti tutturan Turkce deste yukseltme onerileri uretirsin."
        ),
        user_input="\n".join(prompt_parts),
        schema=DECK_ADVICE_SCHEMA,
        task="strategy",
    )

    # Her kademe icin gercek 60 kartlik listeyi, wildcard maliyetini ve FORMAT YASALLIGINI deterministik dogrula!
    base_name, _ = db.split_deck_family(deck_name)
    next_ver = _next_ai_version(base_name, inv)
    enriched_tiers = []
    verify_db = mdata.CardDb(Path(inv["game_dir"]))
    try:
        for t in parsed.get("tiers") or []:
            new_deck = Counter(ref_main)
            valid_cuts = []
            for cut in t.get("cuts") or []:
                cname = cut["name"].strip()
                qty = int(cut["qty"])
                matched_key = next((k for k in list(new_deck.keys()) if k.lower() == cname.lower()), None)
                if matched_key and new_deck[matched_key] > 0:
                    actual_cut = min(qty, new_deck[matched_key])
                    new_deck[matched_key] -= actual_cut
                    if new_deck[matched_key] == 0:
                        del new_deck[matched_key]
                    valid_cuts.append({**cut, "name": matched_key, "qty": actual_cut})

            valid_adds = []
            illegal_adds: list[str] = []
            for add in t.get("adds") or []:
                cname = add["name"].strip()
                qty = int(add["qty"])
                matched_key = next((k for k in list(new_deck.keys()) if k.lower() == cname.lower()), cname)
                # Temel topraklar haric max 4 kopya sinirini deterministik uygula
                if matched_key.lower() not in BASIC_LANDS:
                    room = max(0, 4 - new_deck[matched_key])
                    actual_add = min(qty, room)
                else:
                    actual_add = qty
                if actual_add <= 0:
                    continue
                new_deck[matched_key] += actual_add
                valid_adds.append({**add, "name": matched_key, "qty": actual_add})
                if not _is_card_legal_in_format(matched_key, verify_db, legal_sets, banned_low):
                    illegal_adds.append(matched_key)

            tier_suffix = {
                "zero_wc": f"AI_v{next_ver}_0WC",
                "budget": f"AI_v{next_ver}_Ekonomik",
                "full_meta": f"AI_v{next_ver}_Meta",
            }.get(t.get("tier"), f"AI_v{next_ver}")
            export_name = f"{base_name}_{tier_suffix}"
            eval_res = evaluate_deck_cost(new_deck, inv, ref_main=ref_main)
            enriched_tiers.append(
                {
                    **t,
                    "cuts": valid_cuts,
                    "adds": valid_adds,
                    **eval_res,
                    "illegal_cards": illegal_adds,
                    "format_legal": len(illegal_adds) == 0,
                    "export_name": export_name,
                    "arena_export": _format_arena_export(new_deck, export_name=export_name),
                }
            )
    finally:
        verify_db.conn.close()

    result_payload = {
        "diagnosis": parsed.get("diagnosis", ""),
        "tiers": enriched_tiers,
        "wildcards": inv["wildcards"],
        "cache_file_time": inv["cache_file_time"],
        "cache_warning": cache_warning,
        "match_record": {"wins": wins, "losses": losses, "total": len(recent_matches)},
    }

    return db.save_deck_recommendation(deck_name, target_format, actual_model, result_payload)


def apply_chat_draft_to_recommendations(
    deck_name: str,
    format_name: str,
    draft: dict[str, Any],
    model: str | None = None,
) -> dict[str, Any]:
    """Sohbette dogrulanan taslagi #ovRecsContent'te gorunecek sekilde deck_recommendations'a kaydeder."""
    if not draft or not draft.get("valid"):
        raise ValueError("Sadece dogrulanmis (valid=true) deste taslaklari kaydedilebilir.")

    inv = load_inventory()
    recent_matches = db.list_matches(limit=10, deck_name=deck_name)
    wins = sum(1 for m in recent_matches if m["winner"] == "SEN")
    losses = sum(1 for m in recent_matches if m["winner"] == "RAKIP")

    wc = draft.get("wildcard_cost") or {}
    total_wc = int(
        draft.get("total_wc")
        if draft.get("total_wc") is not None
        else sum(int(wc.get(k, 0)) for k in ("mythic", "rare", "uncommon", "common", "other"))
    )
    summary = (draft.get("reason_summary") or "").strip() or "Sohbet yönlendirmesine göre doğrulanan özel deste taslağı."
    chat_tier = {
        "tier": "zero_wc" if total_wc == 0 else "budget",
        "title": "Sohbetten Güncellenen Öneri",
        "summary": summary,
        "estimated_winrate_delta": "",
        "winrate_rationale": "",
        "cuts": draft.get("cuts") or [],
        "adds": draft.get("adds") or [],
        "total_cards": draft.get("total_cards", 60),
        "shared_with_ref": draft.get("shared_with_ref"),
        "wildcard_cost": wc,
        "affordable": bool(draft.get("affordable", total_wc == 0)),
        "missing": draft.get("missing") or [],
        "illegal_cards": [],
        "format_legal": bool(draft.get("format_legal", True)),
        "export_name": draft.get("export_name"),
        "arena_export": draft.get("arena_export"),
        "from_chat": True,
    }

    prev_rec = db.get_latest_deck_recommendation(deck_name)
    if prev_rec and prev_rec.get("deck_name") == deck_name:
        existing_tiers = [t for t in (prev_rec.get("tiers") or []) if not t.get("from_chat")]
        merged_tiers = [chat_tier, *existing_tiers]
        diagnosis = prev_rec.get("diagnosis") or summary
        cache_warning = prev_rec.get("cache_warning")
        actual_model = model or prev_rec.get("model") or "chat-harness"
    else:
        merged_tiers = [chat_tier]
        diagnosis = summary
        cache_warning = None
        actual_model = model or "chat-harness"

    payload = {
        "diagnosis": diagnosis,
        "tiers": merged_tiers,
        "wildcards": inv["wildcards"],
        "cache_file_time": inv["cache_file_time"],
        "cache_warning": cache_warning,
        "match_record": {"wins": wins, "losses": losses, "total": len(recent_matches)},
    }
    return db.save_deck_recommendation(deck_name, format_name or draft.get("format_name") or "Standard", actual_model, payload)


def annotate_recommendation_with_subdecks(rec: dict | None) -> dict | None:
    """Her oneri kademesinin `arena_export` listesini ayni ailedeki kardes alt destelerle karsilastirir.

    Birebir eslesen bir alt deste varsa `tier["existing_subdeck"]` alanini ekler (DB satirini bozmadan).
    """
    if not rec:
        return None
    rec_deck = (rec.get("deck_name") or "").strip()
    tiers = rec.get("tiers") or []
    if not rec_deck or not tiers:
        return rec

    fam, _ = db.split_deck_family(rec_deck)
    min_matches = int(db.get_setting("min_matches_for_rec", "5") or 5)

    ver_decks: dict[str, Counter[str]] = {}
    ver_stats: dict[str, dict[str, Any]] = {}
    with db.get_conn() as conn:
        match_rows = conn.execute(
            "SELECT deck_name, winner, deck_list_json FROM matches ORDER BY id ASC"
        ).fetchall()
        snap_rows = conn.execute(
            "SELECT deck_name, deck_list_json FROM deck_snapshots WHERE deck_family = ?",
            (fam,),
        ).fetchall()

    for r in match_rows:
        dn = (r["deck_name"] or "").strip()
        if not dn:
            continue
        r_fam, r_ver = db.split_deck_family(dn)
        if r_fam != fam:
            continue
        st = ver_stats.setdefault(
            dn, {"name": dn, "version": r_ver, "wins": 0, "losses": 0, "total": 0}
        )
        st["total"] += 1
        if r["winner"] == "SEN":
            st["wins"] += 1
        elif r["winner"] == "RAKIP":
            st["losses"] += 1
        try:
            dl = json.loads(r["deck_list_json"] or "[]")
            if isinstance(dl, list) and dl:
                ver_decks[dn] = Counter({_norm_card_name(c["name"]).lower(): int(c["qty"]) for c in dl if c.get("name") and int(c.get("qty") or 0) > 0})
        except Exception:
            pass

    for sr in snap_rows:
        dn = (sr["deck_name"] or "").strip()
        if not dn or dn in ver_decks:
            continue
        r_fam, r_ver = db.split_deck_family(dn)
        if r_fam != fam:
            continue
        ver_stats.setdefault(dn, {"name": dn, "version": r_ver, "wins": 0, "losses": 0, "total": 0})
        try:
            dl = json.loads(sr["deck_list_json"] or "[]")
            if isinstance(dl, list) and dl:
                ver_decks[dn] = Counter({_norm_card_name(c["name"]).lower(): int(c["qty"]) for c in dl if c.get("name") and int(c.get("qty") or 0) > 0})
        except Exception:
            pass

    out = dict(rec)
    new_tiers: list[dict[str, Any]] = []
    for t in tiers:
        tc = dict(t)
        tc.pop("existing_subdeck", None)
        exp = tc.get("arena_export") or ""
        if exp:
            parsed_main, _ = parse_arena_deck(exp)
            t_low = Counter({_norm_card_name(k).lower(): int(v) for k, v in parsed_main.items() if int(v) > 0})
            if t_low:
                matched_candidates: list[dict[str, Any]] = []
                for vn, vc in ver_decks.items():
                    if vn.lower() == rec_deck.lower():
                        continue
                    diff = sum((t_low - vc).values()) + sum((vc - t_low).values())
                    if diff == 0:
                        st = ver_stats.get(vn) or {"name": vn, "version": db.split_deck_family(vn)[1], "wins": 0, "losses": 0, "total": 0}
                        matched_candidates.append(st)
                if matched_candidates:
                    # Birden fazla eslesmede once oynanmis olani tercih et
                    matched_candidates.sort(key=lambda x: (-int(x["total"]), x["name"]))
                    best = matched_candidates[0]
                    tot = int(best["total"])
                    wins = int(best["wins"])
                    losses = int(best["losses"])
                    decided = wins + losses
                    wr = round((wins / decided) * 100) if decided > 0 else None
                    status = "not_played" if tot == 0 else ("testing" if tot < min_matches else "tested")
                    tc["existing_subdeck"] = {
                        "name": best["name"],
                        "version": best["version"],
                        "wins": wins,
                        "losses": losses,
                        "total": tot,
                        "winrate": wr,
                        "min_matches": min_matches,
                        "status": status,
                    }
        new_tiers.append(tc)
    out["tiers"] = new_tiers
    return out
