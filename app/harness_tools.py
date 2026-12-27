"""MTG Arena Agentic Harness araclari: salt-okunur CardIndex, format onbellegi ve 5 dogrulanmis tool."""
from __future__ import annotations

import json
import os
import re
import sqlite3
import tempfile
import threading
from collections import Counter
from pathlib import Path
from typing import Any

from app import db, deck_advisor, paths
from app.mtga import mtga_data as mdata
from app.mtga import mtga_game as mgame

FORMATS_CACHE_PATH = paths.FORMATS_CACHE_PATH
SEED_FORMATS_PATH = paths.SEED_FORMATS_PATH

EVERGREEN_BASICS = {
    "swamp",
    "forest",
    "plains",
    "island",
    "mountain",
}

BASIC_LANDS = EVERGREEN_BASICS | {
    "wastes",
    "snow-covered swamp",
    "snow-covered forest",
    "snow-covered plains",
    "snow-covered island",
    "snow-covered mountain",
    "snow-covered wastes",
}

COLOR_ID_MAP = {"1": "W", "2": "U", "3": "B", "4": "R", "5": "G"}
RARITY_MAP = {1: "land", 2: "common", 3: "uncommon", 4: "rare", 5: "mythic"}
RARITY_RANK = {"mythic": 4, "rare": 3, "uncommon": 2, "common": 1, "land": 0, "unknown": 0}
PAPER_FORMATS = {
    "standard",
    "traditionalstandard",
    "explorer",
    "traditionalexplorer",
    "pioneer",
    "traditionalpioneer",
}

_TAG_RE = re.compile(r"\{(o[^{}]+)\}")
_WS_RE = re.compile(r"\s+")

_index_lock = threading.Lock()
_cached_index: dict[str, Any] = {"key": None, "index": None}
_formats_lock = threading.Lock()
_formats_cache: dict[str, Any] = {"mtimes": None, "data": None}


def _norm_name(raw: str | None) -> str:
    if not raw:
        return ""
    s = raw.replace("///", "//")
    s = _WS_RE.sub(" ", s).strip()
    return s


def _parse_color_codes(raw: str | None) -> list[str]:
    if not raw:
        return []
    out: list[str] = []
    for part in str(raw).split(","):
        ch = COLOR_ID_MAP.get(part.strip())
        if ch and ch not in out:
            out.append(ch)
    return out


def _clean_ability_text(raw_text: str | None, card_name: str) -> str:
    if not raw_text:
        return ""
    txt = raw_text.replace("CARDNAME", card_name)
    txt = _TAG_RE.sub(lambda m: mdata.mana_cost(m.group(1)), txt)
    txt = _WS_RE.sub(" ", txt).strip()
    return txt


def _load_formats_dict(game_dir: Path) -> dict[str, dict[str, Any]] | None:
    try:
        log_mtimes = tuple((str(p), p.stat().st_mtime) for p in mdata.log_files())
    except Exception:
        log_mtimes = ()

    with _formats_lock:
        if _formats_cache["data"] is not None and _formats_cache["mtimes"] == log_mtimes:
            return _formats_cache["data"]

        formats_dict: dict[str, dict[str, Any]] | None = None
        try:
            raw_formats = mgame.read_formats()
            cdb = mdata.CardDb(game_dir)
            try:
                described: dict[str, dict[str, Any]] = {}
                for item in raw_formats:
                    desc = mgame.describe_format(item, cdb)
                    described[desc["name"].lower()] = desc
                formats_dict = described
                FORMATS_CACHE_PATH.parent.mkdir(parents=True, exist_ok=True)
                fd, tmp_path = tempfile.mkstemp(dir=str(FORMATS_CACHE_PATH.parent), suffix=".tmp")
                try:
                    with os.fdopen(fd, "w", encoding="utf-8") as fh:
                        json.dump(described, fh, ensure_ascii=False, indent=1)
                    os.replace(tmp_path, FORMATS_CACHE_PATH)
                except Exception:
                    try:
                        os.unlink(tmp_path)
                    except OSError:
                        pass
            finally:
                cdb.conn.close()
        except (mdata.MtgaError, SystemExit, Exception):
            for fallback_file in (FORMATS_CACHE_PATH, SEED_FORMATS_PATH):
                if fallback_file.exists():
                    try:
                        loaded = json.loads(fallback_file.read_text(encoding="utf-8"))
                        if isinstance(loaded, dict):
                            formats_dict = loaded
                            break
                    except Exception:
                        continue

        if formats_dict is not None:
            _formats_cache["mtimes"] = log_mtimes
            _formats_cache["data"] = formats_dict
        return formats_dict


def get_format_rules_cached(format_name: str, game_dir: Path | None = None) -> dict[str, Any]:
    """Hedef formatin set/yasak/kopya kurallarini dondurur; GetFormats yoksa disk onbellegini kullanir."""
    target = (format_name or "Standard").strip()
    target_low = target.lower()
    if game_dir is None:
        game_dir = deck_advisor._get_game_dir()

    formats_dict = _load_formats_dict(game_dir)

    if formats_dict and target_low in formats_dict:
        d = formats_dict[target_low]
        main_deck = d.get("mainDeck") or {}
        card_quotas: dict[str, int] = {}
        for k, v in (d.get("cardQuotas") or {}).items():
            kn = _norm_name(str(k)).lower()
            if isinstance(v, dict) and v.get("max") is not None:
                card_quotas[kn] = int(v["max"])
            elif isinstance(v, (int, float)):
                card_quotas[kn] = int(v)
        return {
            "name": d.get("name") or target,
            "sets": set(d.get("sets") or []),
            "banned": {_norm_name(str(x)).lower() for x in (d.get("banned") or [])},
            "suspended": {_norm_name(str(x)).lower() for x in (d.get("suspended") or [])},
            "card_quotas": card_quotas,
            "copy_limit": d.get("copyLimit"),
            "main_deck_min": main_deck.get("min") or 60,
            "main_deck_max": main_deck.get("max"),
            "rebalanced": bool(d.get("rebalancedCards")),
            "legality_unknown": False,
        }

    return {
        "name": target,
        "sets": None,
        "banned": set(),
        "suspended": set(),
        "card_quotas": {},
        "copy_limit": 4,
        "main_deck_min": 60,
        "main_deck_max": None,
        "rebalanced": False,
        "legality_unknown": True,
    }


class CardIndex:
    """Raw_CardDatabase_*.mtga uzerinden salt-okunur, bellek-ici hizli kart dizini."""

    def __init__(self, db_path: str):
        self.db_path = db_path
        self.by_name: dict[str, dict[str, Any]] = {}
        self.primary_cards: list[dict[str, Any]] = []
        self._load(db_path)

    def _load(self, db_path: str) -> None:
        uri = Path(db_path).as_uri() + "?mode=ro"
        conn = sqlite3.connect(uri, uri=True)
        try:
            # Query 1: LocId -> Loc (Formatted=0 once)
            locs: dict[int, str] = {}
            for loc_id, loc in conn.execute(
                "SELECT LocId, Loc FROM Localizations_enUS ORDER BY LocId ASC, Formatted ASC"
            ):
                if loc_id not in locs and loc is not None:
                    locs[loc_id] = loc

            # Query 2: Ability Id -> TextId
            abilities_map: dict[int, int] = {}
            for ab_id, text_id in conn.execute("SELECT Id, TextId FROM Abilities"):
                if text_id is not None:
                    abilities_map[ab_id] = text_id

            # Query 3: Tum token-disi kartlar (tek sorguda)
            rows = conn.execute(
                """
                SELECT GrpId, TitleId, TypeTextId, SubtypeTextId, Power, Toughness,
                       Colors, ColorIdentity, Rarity, ExpansionCode, OldSchoolManaText,
                       Order_CMCWithXLast, AbilityIds, LinkedFaceGrpIds,
                       AlternateDeckLimit, IsToken, IsDigitalOnly, IsPrimaryCard
                FROM Cards
                WHERE IsToken = 0
                """
            ).fetchall()
        finally:
            conn.close()

        raw_by_grp: dict[int, dict[str, Any]] = {}
        name_agg: dict[str, dict[str, Any]] = {}

        for r in rows:
            (
                grp_id,
                title_id,
                type_text_id,
                subtype_text_id,
                power,
                toughness,
                colors_raw,
                color_id_raw,
                rarity_num,
                exp_code,
                mana_raw,
                cmc_raw,
                ability_ids_raw,
                linked_raw,
                alt_limit,
                _is_token,
                is_digital,
                is_primary,
            ) = r

            name = _norm_name(locs.get(title_id))
            if not name:
                continue
            low = name.lower()

            type_line = _norm_name(locs.get(type_text_id))
            subtype_line = _norm_name(locs.get(subtype_text_id))
            full_type = f"{type_line} — {subtype_line}" if subtype_line else type_line

            abilities: list[str] = []
            for part in str(ability_ids_raw or "").split(","):
                part = part.strip()
                if not part:
                    continue
                ab_id_str = part.split(":", 1)[0]
                if not ab_id_str.isdigit():
                    continue
                tid = abilities_map.get(int(ab_id_str))
                if tid is None:
                    continue
                txt = _clean_ability_text(locs.get(tid), name)
                if txt:
                    abilities.append(txt)

            color_id = _parse_color_codes(color_id_raw)
            if not color_id:
                color_id = _parse_color_codes(colors_raw)

            cmc = (int(cmc_raw) % 1000) if cmc_raw is not None else None
            linked_ids: list[int] = []
            for part in str(linked_raw or "").split(","):
                part = part.strip()
                if part.isdigit():
                    linked_ids.append(int(part))

            entry = {
                "grp_id": grp_id,
                "name": name,
                "name_low": low,
                "mana_cost": mdata.mana_cost(mana_raw),
                "cmc": cmc,
                "type": full_type,
                "type_base": type_line,
                "subtype": subtype_line,
                "power": power,
                "toughness": toughness,
                "colors": _parse_color_codes(colors_raw),
                "color_identity": color_id,
                "rarity": RARITY_MAP.get(rarity_num, "unknown"),
                "rarity_num": rarity_num or 0,
                "set": exp_code or "",
                "abilities": abilities,
                "linked_ids": linked_ids,
                "alternate_deck_limit": int(alt_limit or 0),
                "is_digital_only": bool(is_digital),
                "is_primary": bool(is_primary),
            }
            raw_by_grp[grp_id] = entry

            # Ayni kartin primary baskilarindan set birlesimi ve dijital-only durumunu derle
            # (IsPrimaryCard=0 bonus-sheet/spellbook satirlari Standard yasalligini kirletmesin!)
            agg = name_agg.get(low)
            if agg is None:
                agg = {
                    "primary_sets": set(),
                    "all_sets": set(),
                    "primary_has_paper": False,
                    "any_has_paper": False,
                    "alt_limit": 0,
                    "best": entry,
                }
                name_agg[low] = agg
            if entry["set"]:
                agg["all_sets"].add(entry["set"])
                if entry["is_primary"]:
                    agg["primary_sets"].add(entry["set"])
            if not entry["is_digital_only"]:
                agg["any_has_paper"] = True
                if entry["is_primary"]:
                    agg["primary_has_paper"] = True
            if entry["alternate_deck_limit"] > agg["alt_limit"]:
                agg["alt_limit"] = entry["alternate_deck_limit"]

            cur = agg["best"]
            # Tercih sirasi: IsPrimaryCard -> paper baski -> en yuksek GrpId (en guncel metin/baski)
            cand_score = (int(entry["is_primary"]), int(not entry["is_digital_only"]), entry["grp_id"])
            cur_score = (int(cur["is_primary"]), int(not cur["is_digital_only"]), cur["grp_id"])
            if cand_score > cur_score:
                agg["best"] = entry

        # Linked face bilgilerini birlestir ve kanonik primary kayitlari olustur
        for low, agg in name_agg.items():
            best = agg["best"]
            linked_faces: list[dict[str, Any]] = []
            combined_identity = list(best["color_identity"])
            search_text_parts = [best["name"], best["type"], " ".join(best["abilities"])]

            seen_face_names: set[str] = {low}
            for lid in best["linked_ids"]:
                face = raw_by_grp.get(lid)
                if not face or face["name_low"] in seen_face_names:
                    continue
                seen_face_names.add(face["name_low"])
                linked_faces.append(
                    {
                        "name": face["name"],
                        "mana_cost": face["mana_cost"],
                        "type": face["type"],
                        "power": face["power"],
                        "toughness": face["toughness"],
                        "abilities": face["abilities"],
                    }
                )
                for col in face["color_identity"]:
                    if col not in combined_identity:
                        combined_identity.append(col)
                search_text_parts.append(face["name"])
                search_text_parts.append(face["type"])
                search_text_parts.append(" ".join(face["abilities"]))

            eff_sets = agg["primary_sets"] if agg["primary_sets"] else agg["all_sets"]
            eff_has_paper = agg["primary_has_paper"] if agg["primary_sets"] else agg["any_has_paper"]

            canonical = {
                "grp_id": best["grp_id"],
                "name": best["name"],
                "name_low": low,
                "mana_cost": best["mana_cost"],
                "cmc": best["cmc"],
                "type": best["type"],
                "power": best["power"],
                "toughness": best["toughness"],
                "colors": best["colors"],
                "color_identity": combined_identity,
                "rarity": best["rarity"],
                "sets": eff_sets,
                "is_digital_only": not eff_has_paper,
                "alternate_deck_limit": agg["alt_limit"],
                "is_primary": best["is_primary"],
                "abilities": best["abilities"],
                "linked_faces": linked_faces,
                "_search_text": " ".join(search_text_parts).lower(),
                "_search_type": (best["type"] + " " + " ".join(f["type"] for f in linked_faces)).lower(),
            }

            if canonical["is_primary"]:
                self.primary_cards.append(canonical)
                self.by_name[low] = canonical
            elif low not in self.by_name:
                self.by_name[low] = canonical

        # Split/DFC/Adventure on yuz ve bagli yuz isimlerini birincil karta yonlendir
        for card in self.primary_cards:
            if " // " in card["name_low"]:
                front = card["name_low"].split(" // ", 1)[0].strip()
                if front and front not in self.by_name:
                    self.by_name[front] = card
            for face in card["linked_faces"]:
                f_low = face["name"].lower()
                # Eger bagli yuz birincil kart degilse (or. Locthwain Scorn -> Virtue of Persistence) yonlendir
                existing = self.by_name.get(f_low)
                if existing is None or not existing.get("is_primary"):
                    self.by_name[f_low] = card

    def lookup(self, name: str) -> dict[str, Any] | None:
        key = _norm_name(name).lower()
        if not key:
            return None
        hit = self.by_name.get(key)
        if hit:
            return hit
        if " // " in key:
            front = key.split(" // ", 1)[0].strip()
            hit = self.by_name.get(front)
            if hit:
                return hit
        # Yalnizca cok yakinsa front-face eslesmesi dene (split kartlar icin)
        for cname, cobj in self.by_name.items():
            if cname.startswith(key + " // "):
                return cobj
        return None

    def is_legal(self, card: dict[str, Any] | None, name: str, format_rules: dict[str, Any]) -> tuple[bool, str]:
        low = _norm_name(name).lower()
        if low in EVERGREEN_BASICS:
            return True, "Temel toprak (her formatta yasal)"
        if format_rules.get("legality_unknown"):
            return True, "Format kural onbellegi bulunamadi (legality_unknown)"

        banned = format_rules.get("banned") or set()
        suspended = format_rules.get("suspended") or set()
        check_names = {low}
        if " // " in low:
            check_names.add(low.split(" // ", 1)[0].strip())
        if card:
            check_names.add(card["name_low"])
            if " // " in card["name_low"]:
                check_names.add(card["name_low"].split(" // ", 1)[0].strip())
            for f in card.get("linked_faces") or []:
                check_names.add(f["name"].lower())

        if check_names & banned:
            return False, f"{format_rules['name']} formatinda yasakli (banned)"
        if check_names & suspended:
            return False, f"{format_rules['name']} formatinda askiya alinmis (suspended)"

        if not card:
            return False, "Yerel MTGA kart veritabaninda bulunamadi"

        fmt_low = (format_rules.get("name") or "").lower()
        if fmt_low in PAPER_FORMATS and card.get("is_digital_only"):
            return False, f"{format_rules['name']} formatinda dijital-ozel (Alchemy) kartlar yasal degil"

        legal_sets = format_rules.get("sets")
        if legal_sets is not None:
            if not (card["sets"] & legal_sets):
                sample_sets = ", ".join(sorted(card["sets"])[:4]) or "-"
                return False, f"{format_rules['name']} yasal setlerinde yok (kart setleri: {sample_sets})"
        return True, f"{format_rules['name']} yasal"

    def serialize_public(
        self,
        card: dict[str, Any],
        owned_qty: int | None = None,
        format_rules: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        out: dict[str, Any] = {
            "name": card["name"],
            "mana_cost": card["mana_cost"],
            "cmc": card["cmc"],
            "type": card["type"],
            "power": card["power"],
            "toughness": card["toughness"],
            "colors": card["colors"],
            "color_identity": card["color_identity"],
            "rarity": card["rarity"],
            "sets": sorted(card["sets"])[:6],
            "is_digital_only": card["is_digital_only"],
            "alternate_deck_limit": card["alternate_deck_limit"],
            "abilities": card["abilities"],
        }
        if card["linked_faces"]:
            out["linked_faces"] = card["linked_faces"]
        if owned_qty is not None:
            out["owned_qty"] = owned_qty
        if format_rules is not None:
            legal, reason = self.is_legal(card, card["name"], format_rules)
            out["legal"] = legal
            out["legality_note"] = reason
            if format_rules.get("legality_unknown"):
                out["legality_unknown"] = True
        return out


def get_card_index(game_dir: Path | None = None) -> CardIndex:
    if game_dir is None:
        game_dir = deck_advisor._get_game_dir()
    db_file = mdata.card_db_path(game_dir)
    mtime = Path(db_file).stat().st_mtime
    cache_key = (db_file, mtime)
    with _index_lock:
        if _cached_index["key"] != cache_key or _cached_index["index"] is None:
            _cached_index["index"] = CardIndex(db_file)
            _cached_index["key"] = cache_key
        return _cached_index["index"]


# --- 5 Agentic Tool Implementasyonu -----------------------------------------

def _tool_list_deck_matches(
    ctx: dict[str, Any],
    limit: int = 15,
    version_name: str | None = None,
    result_filter: str | None = None,
) -> dict[str, Any]:
    lim = max(1, min(int(limit or 15), 30))
    rows = db.list_matches(limit=100, deck_family=ctx["deck_family"])
    if version_name:
        vn_low = version_name.strip().lower()
        rows = [
            r
            for r in rows
            if vn_low in {(r.get("deck_name") or "").lower(), (r.get("deck_version") or "").lower()}
        ]

    rf = (result_filter or "").strip().upper()
    if rf in ("WIN", "SEN", "GALIBIYET", "G"):
        rows = [r for r in rows if r.get("winner") == "SEN"]
    elif rf in ("LOSS", "RAKIP", "MAGLUBIYET", "M"):
        rows = [r for r in rows if r.get("winner") == "RAKIP"]

    items = []
    for r in rows[:lim]:
        st = r.get("stats") or {}
        items.append(
            {
                "match_db_id": r["id"],
                "date": (r.get("start_time") or "").replace("T", " ")[:16],
                "deck_name": r.get("deck_name"),
                "deck_version": r.get("deck_version"),
                "winner": r.get("winner"),
                "end_reason": r.get("end_reason"),
                "turns": r.get("turns"),
                "life_me": r.get("final_life_me"),
                "life_opp": r.get("final_life_opp"),
                "mana_status": st.get("mana_status"),
                "has_analysis": r.get("has_analysis"),
            }
        )
    return {
        "deck_family": ctx["deck_family"],
        "returned": len(items),
        "matches": items,
    }


def _tool_get_match_turn_details(
    ctx: dict[str, Any],
    match_db_id: int,
    turn_from: int = 1,
    turn_to: int = 99,
) -> dict[str, Any]:
    m = db.get_match(int(match_db_id))
    if not m:
        return {"error": f"match_db_id={match_db_id} bulunamadi."}

    t_from = max(1, int(turn_from or 1))
    t_to = max(t_from, int(turn_to or 99))

    events_out = []
    for ev in m.get("events") or []:
        t = ev.get("turn") or 0
        if not (t_from <= t <= t_to):
            continue
        if ev.get("kind") in ("Resolve", "Mana"):
            continue
        entry = {
            "turn": t,
            "active": ev.get("activePlayer"),
            "phase": ev.get("phase"),
            "kind": ev.get("kind"),
            "text": ev.get("text"),
        }
        if ev.get("targets"):
            entry["targets"] = ev["targets"]
        events_out.append(entry)

    # Uzun maclarda baglami sisirme
    truncated = False
    if len(events_out) > 120:
        events_out = events_out[:120]
        truncated = True

    hands = {}
    for tk, cards in (m.get("hands_by_turn") or {}).items():
        if str(tk).isdigit() and t_from <= int(tk) <= t_to:
            hands[tk] = cards

    revealed = [
        r for r in (m.get("revealed_opp_hands") or []) if t_from <= int(r.get("turn") or 0) <= t_to
    ]

    analysis_brief = None
    if m.get("analysis"):
        a = m["analysis"]
        analysis_brief = {
            "verdict": a.get("verdict"),
            "single_takeaway": a.get("single_takeaway"),
            "deck_note": a.get("deck_note"),
            "critical_moments": a.get("critical_moments") or [],
        }

    return {
        "match_db_id": m["id"],
        "date": (m.get("start_time") or "").replace("T", " ")[:16],
        "deck_name": m.get("deck_name"),
        "winner": m.get("winner"),
        "end_reason": m.get("end_reason"),
        "starting_player": m.get("starting_player"),
        "turns": m.get("turns"),
        "final_life": {"me": m.get("final_life_me"), "opp": m.get("final_life_opp")},
        "mana_stats": m.get("stats") or {},
        "opening_hand": m.get("opening_hand") or [],
        "analysis": analysis_brief,
        "turn_range": [t_from, t_to],
        "revealed_opp_hands": revealed,
        "hands_by_turn": hands,
        "events": events_out,
        "events_truncated": truncated,
    }


def _tool_lookup_card(ctx: dict[str, Any], name: str) -> dict[str, Any]:
    inv = ctx["inv"]
    index = get_card_index(Path(inv["game_dir"]))
    fmt_rules = get_format_rules_cached(ctx["format_name"], Path(inv["game_dir"]))

    card = index.lookup(name)
    if not card:
        return {"found": False, "query": name, "error": f"'{name}' karti yerel veritabaninda bulunamadi."}

    owned = deck_advisor._lookup_owned(card["name"], inv["owned"])
    data = index.serialize_public(card, owned_qty=owned, format_rules=fmt_rules)
    data["found"] = True
    return data


def _tool_search_collection_cards(
    ctx: dict[str, Any],
    colors: list[str] | None = None,
    type_query: str | None = None,
    text_query: str | None = None,
    min_cmc: int | None = None,
    max_cmc: int | None = None,
    rarity: str | None = None,
    owned_only: bool = False,
    format_name: str | None = None,
    limit: int = 20,
) -> dict[str, Any]:
    inv = ctx["inv"]
    index = get_card_index(Path(inv["game_dir"]))
    target_fmt = (format_name or ctx["format_name"] or "Standard").strip()
    fmt_rules = get_format_rules_cached(target_fmt, Path(inv["game_dir"]))
    fmt_low = target_fmt.lower()
    cap = max(1, min(int(limit or 20), 25))

    allowed_colors: set[str] | None = None
    if colors:
        parsed_c: set[str] = set()
        for c in colors:
            up = str(c).strip().upper()
            map_word = {"WHITE": "W", "BLUE": "U", "BLACK": "B", "RED": "R", "GREEN": "G"}
            up = map_word.get(up, up)
            if up in ("W", "U", "B", "R", "G"):
                parsed_c.add(up)
        if parsed_c:
            allowed_colors = parsed_c

    tq = (type_query or "").strip().lower()
    xq = (text_query or "").strip().lower()
    rq = (rarity or "").strip().lower()
    if rq == "all":
        rq = ""

    matches: list[tuple[tuple, dict[str, Any]]] = []
    for card in index.primary_cards:
        if card["name_low"] in BASIC_LANDS:
            continue
        if fmt_low in PAPER_FORMATS and card["is_digital_only"]:
            continue
        legal, _ = index.is_legal(card, card["name"], fmt_rules)
        if not legal:
            continue
        if allowed_colors is not None:
            cid = set(card["color_identity"])
            if cid and not cid.issubset(allowed_colors):
                continue
        if tq and tq not in card["_search_type"]:
            continue
        if xq and xq not in card["_search_text"]:
            continue
        cmc = card["cmc"]
        if min_cmc is not None and (cmc is None or cmc < int(min_cmc)):
            continue
        if max_cmc is not None and (cmc is None or cmc > int(max_cmc)):
            continue
        if rq and card["rarity"] != rq:
            continue

        owned_qty = deck_advisor._lookup_owned(card["name"], inv["owned"])
        if owned_only and owned_qty <= 0:
            continue

        # Sahip olunan kartlar ve yuksek nadirlik once gelsin
        score = (1 if owned_qty > 0 else 0, min(owned_qty, 4), RARITY_RANK.get(card["rarity"], 0), card["grp_id"])
        pub = index.serialize_public(card, owned_qty=owned_qty, format_rules=fmt_rules)
        # Token tasarrufu: yetenek metnini kisa tut
        pub["abilities"] = [a[:200] for a in pub["abilities"][:4]]
        pub.pop("linked_faces", None)
        matches.append((score, pub))

    matches.sort(key=lambda pair: pair[0], reverse=True)
    picked = [pair[1] for pair in matches[:cap]]
    return {
        "format": fmt_rules["name"],
        "legality_unknown": fmt_rules["legality_unknown"],
        "total_matched": len(matches),
        "returned": len(picked),
        "cards": picked,
    }


def _normalize_swap_items(items: list[dict[str, Any]] | None) -> list[dict[str, Any]]:
    out = []
    for it in items or []:
        if not isinstance(it, dict):
            continue
        nm = _norm_name(it.get("name"))
        raw_qty = it.get("qty")
        if raw_qty is None:
            raw_qty = it.get("quantity", 0)
        try:
            qty = int(raw_qty)
        except (TypeError, ValueError):
            qty = 0
        if nm and qty > 0:
            out.append({"name": nm, "qty": qty, "reason": str(it.get("reason") or "").strip()})
    return out


def _tool_propose_deck_swap(
    ctx: dict[str, Any],
    cuts: list[dict[str, Any]],
    adds: list[dict[str, Any]],
    reason_summary: str = "",
    strict_zero_wc: bool = False,
) -> dict[str, Any]:
    inv = ctx["inv"]
    ref_main: Counter[str] = Counter(ctx["ref_main"])
    index = get_card_index(Path(inv["game_dir"]))
    fmt_rules = get_format_rules_cached(ctx["format_name"], Path(inv["game_dir"]))

    cuts_n = _normalize_swap_items(cuts)
    adds_n = _normalize_swap_items(adds)

    if not ref_main:
        return {
            "valid": False,
            "errors": [f"'{ctx['concrete_deck']}' icin mevcut deste listesi bulunamadi."],
        }

    errors: list[str] = []
    new_deck = Counter(ref_main)
    resolved_cuts: list[dict[str, Any]] = []
    resolved_adds: list[dict[str, Any]] = []

    # Cikarilacaklari dogrula (front-face, linked-face ve /// -> // normalizasyonu dahil)
    for c in cuts_n:
        c_low = _norm_name(c["name"]).lower()
        c_card = index.lookup(c["name"])
        cand_lows = {c_low}
        if " // " in c_low:
            cand_lows.add(c_low.split(" // ", 1)[0].strip())
        if c_card:
            cand_lows.add(c_card["name_low"])
            if " // " in c_card["name_low"]:
                cand_lows.add(c_card["name_low"].split(" // ", 1)[0].strip())
        matched_key = next(
            (
                k
                for k in list(new_deck.keys())
                if _norm_name(k).lower() in cand_lows
                or _norm_name(k).split("//", 1)[0].strip().lower() in cand_lows
            ),
            None,
        )
        if not matched_key or new_deck[matched_key] < c["qty"]:
            have_in_deck = new_deck[matched_key] if matched_key else 0
            errors.append(
                f"Cikarilamadi: '{c['name']}' x{c['qty']} (destede mevcut: {have_in_deck})."
            )
            continue
        new_deck[matched_key] -= c["qty"]
        if new_deck[matched_key] <= 0:
            del new_deck[matched_key]
        resolved_cuts.append({"name": matched_key, "qty": c["qty"], "reason": c["reason"]})

    # Eklenecekleri dogrula (varlik, format yasalligi, kopya limiti, cardQuotas/Restricted)
    card_quotas = fmt_rules.get("card_quotas") or {}
    for a in adds_n:
        card = index.lookup(a["name"])
        canonical_name = card["name"] if card else _norm_name(a["name"])
        canon_low = canonical_name.lower()
        existing_key = next(
            (k for k in list(new_deck.keys()) if _norm_name(k).lower() == canon_low),
            None,
        )
        target_key = existing_key or canonical_name

        legal, legal_note = index.is_legal(card, target_key, fmt_rules)
        if not legal:
            errors.append(f"Format disi / gecersiz ekleme: '{a['name']}' — {legal_note}.")

        new_deck[target_key] += a["qty"]
        low = _norm_name(target_key).lower()
        quota_keys = {low}
        if " // " in low:
            quota_keys.add(low.split(" // ", 1)[0].strip())
        if card:
            quota_keys.add(card["name_low"])
            for f in card.get("linked_faces") or []:
                quota_keys.add(f["name"].lower())
        quota_cap = next((card_quotas[qk] for qk in quota_keys if qk in card_quotas), None)

        if quota_cap is not None:
            max_copies = int(quota_cap)
        elif low in EVERGREEN_BASICS:
            max_copies = 250
        elif card and card.get("alternate_deck_limit", 0) > 0:
            max_copies = int(card["alternate_deck_limit"])
        elif fmt_rules.get("copy_limit") is None:
            max_copies = 250
        else:
            max_copies = int(fmt_rules.get("copy_limit") or 4)

        if new_deck[target_key] > max_copies:
            errors.append(
                f"Kopya siniri asildi: '{target_key}' toplam {new_deck[target_key]} oldu (max {max_copies})."
            )

        resolved_adds.append({"name": target_key, "qty": a["qty"], "reason": a["reason"]})

    norm_new = Counter({_norm_name(k).lower(): v for k, v in new_deck.items() if v > 0})
    norm_ref = Counter({_norm_name(k).lower(): v for k, v in ref_main.items() if v > 0})
    if not errors and norm_new == norm_ref:
        errors.append("Degisiklik yok: cikarilan ve eklenen kartlar mevcut desteyle ayni.")

    min_deck = int(fmt_rules.get("main_deck_min") or 60)
    total_cards = sum(new_deck.values())
    if total_cards != min_deck:
        errors.append(
            f"Deste boyutu {total_cards} kart oldu; {fmt_rules['name']} icin tam {min_deck} kart olmali "
            f"(cikarilan={sum(x['qty'] for x in cuts_n)}, eklenen={sum(x['qty'] for x in adds_n)})."
        )

    eval_res = deck_advisor.evaluate_deck_cost(new_deck, inv, ref_main=ref_main)
    wc = eval_res["wildcard_cost"]
    total_wc = wc["mythic"] + wc["rare"] + wc["uncommon"] + wc["common"] + wc["other"]

    if strict_zero_wc and total_wc > 0:
        miss_str = ", ".join(
            f"{m['name']} ({m['missing']} eksik, elde {m['owned']}/{m['required']})"
            for m in eval_res["missing"][:6]
        )
        errors.append(f"0 Wildcard kisiti ihlal edildi (eksik: {miss_str}).")

    if errors:
        return {
            "valid": False,
            "errors": errors,
            "total_cards": total_cards,
            "wildcard_cost": wc,
            "affordable": eval_res["affordable"],
            "missing": eval_res["missing"],
            "format_name": fmt_rules["name"],
            "legality_unknown": fmt_rules["legality_unknown"],
        }

    base_name, _ = db.split_deck_family(ctx["concrete_deck"])
    next_ver = deck_advisor._next_ai_version(base_name, inv)
    suffix = "0WC" if total_wc == 0 else "Sohbet"
    export_name = f"{base_name}_AI_v{next_ver}_{suffix}"
    arena_export = deck_advisor._format_arena_export(new_deck, export_name=export_name)

    draft = {
        "valid": True,
        "export_name": export_name,
        "base_deck": ctx["concrete_deck"],
        "format_name": fmt_rules["name"],
        "format_legal": not fmt_rules["legality_unknown"],
        "legality_unknown": fmt_rules["legality_unknown"],
        "reason_summary": (reason_summary or "").strip(),
        "cuts": resolved_cuts,
        "adds": resolved_adds,
        "total_cards": total_cards,
        "shared_with_ref": eval_res["shared_with_ref"],
        "wildcard_cost": wc,
        "total_wc": total_wc,
        "affordable": eval_res["affordable"],
        "missing": eval_res["missing"],
        "arena_export": arena_export,
    }
    ctx["latest_valid_draft"] = draft
    return draft


# --- Tool Bildirimleri (google-genai Interactions API FunctionParam) --------

TOOL_DECLARATIONS: list[dict[str, Any]] = [
    {
        "type": "function",
        "name": "list_deck_matches",
        "description": "Bu deste ailesine ait mac gecmisini listeler (tarih, surum, sonuc, tur sayisi, mana durumu).",
        "parameters": {
            "type": "object",
            "properties": {
                "limit": {"type": "integer", "description": "Getirilecek maksimum mac sayisi (1-30)."},
                "version_name": {"type": "string", "description": "Opsiyonel: yalnizca belirli bir surum adi."},
                "result_filter": {
                    "type": "string",
                    "description": "Opsiyonel: 'WIN' (galibiyet) veya 'LOSS' (maglubiyet).",
                },
            },
        },
    },
    {
        "type": "function",
        "name": "get_match_turn_details",
        "description": (
            "Tek bir macin tur tur olaylarini, elini, gorulen rakip ellerini ve onceki AI analizini getirir. "
            "ID olarak list_deck_matches veya ozetteki '#ID' degerini (match_db_id) ver."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "match_db_id": {"type": "integer", "description": "SQLite mac ID (#28 -> 28)."},
                "turn_from": {"type": "integer", "description": "Baslangic tur numarasi (varsayilan 1)."},
                "turn_to": {"type": "integer", "description": "Bitis tur numarasi (varsayilan 99)."},
            },
            "required": ["match_db_id"],
        },
    },
    {
        "type": "function",
        "name": "lookup_card",
        "description": (
            "Bir kartin tam MTGA kurallar metnini, mana maliyetini, guc/dayanikliligini, bagli yuzlerini "
            "(Adventure/DFC/Split), format yasalligini ve kullanicinin koleksiyonundaki adetini doner."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "name": {"type": "string", "description": "Tam Ingilizce kart adi (or. 'Go for the Throat')."},
            },
            "required": ["name"],
        },
    },
    {
        "type": "function",
        "name": "search_collection_cards",
        "description": (
            "Yerel MTGA veritabaninda hedef formatta YASAL aday kartlari arar (renk kimligi, tip, metin, "
            "mana degeri, nadirlik ve koleksiyonda bulunma filtresi). Kart onermeden once mutlaka kullan."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "colors": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Renk kimligi kisiti (or. ['B'] veya ['W', 'U']). Renksiz kartlar otomatik dahil edilir.",
                },
                "type_query": {"type": "string", "description": "Tip aramasi (or. 'Instant', 'Creature', 'Aura', 'Land')."},
                "text_query": {"type": "string", "description": "Kart metninde aranacak kelime (or. 'destroy', 'exile', 'lifelink', 'draw')."},
                "min_cmc": {"type": "integer", "description": "Minimum mana degeri."},
                "max_cmc": {"type": "integer", "description": "Maksimum mana degeri."},
                "rarity": {"type": "string", "description": "'common', 'uncommon', 'rare', 'mythic'."},
                "owned_only": {"type": "boolean", "description": "True ise yalnizca kullanicinin koleksiyonunda olan kartlari doner."},
                "format_name": {"type": "string", "description": "Opsiyonel format gecersiz kilma (varsayilan destenin formati)."},
                "limit": {"type": "integer", "description": "Maksimum sonuc (1-25)."},
            },
        },
    },
    {
        "type": "function",
        "name": "propose_deck_swap",
        "description": (
            "Aktif deste uzerinde bir cikarma/ekleme taslagini atomik olarak dogrular (60 kart, kopya limiti, "
            "format yasalligi, wildcard maliyeti) ve gecerliyse Arena Import listesi olusturur. "
            "Kullaniciya somut deste degisikligi onermeden once MUTLAKA bu araci cagir."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "cuts": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "name": {"type": "string"},
                            "qty": {"type": "integer"},
                            "reason": {"type": "string", "description": "Kisa Turkce cikarma sebebi (kartin altinda gosterilir)."},
                        },
                        "required": ["name", "qty"],
                    },
                    "description": "Mevcut desteden cikarilacak kartlar. Her kart icin kisa Turkce 'reason' ekle.",
                },
                "adds": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "name": {"type": "string"},
                            "qty": {"type": "integer"},
                            "reason": {"type": "string", "description": "Kisa Turkce ekleme sebebi (kartin altinda gosterilir)."},
                        },
                        "required": ["name", "qty"],
                    },
                    "description": "Desteye eklenecek yasal kartlar. Her kart icin kisa Turkce 'reason' ekle.",
                },
                "reason_summary": {"type": "string", "description": "Bu degisikligin amacini ozetleyen 1-2 cumle."},
                "strict_zero_wc": {
                    "type": "boolean",
                    "description": "True ise yalnizca 0 Wildcard harcayan degisikliklere izin verilir.",
                },
            },
            "required": ["cuts", "adds"],
        },
    },
]


def execute_tool(name: str, args: dict[str, Any] | None, ctx: dict[str, Any]) -> dict[str, Any]:
    """Modelin cagirdigi araci guvenli sekilde calistirir."""
    safe_args = dict(args or {})
    try:
        if name == "list_deck_matches":
            return _tool_list_deck_matches(ctx, **safe_args)
        if name == "get_match_turn_details":
            return _tool_get_match_turn_details(ctx, **safe_args)
        if name == "lookup_card":
            return _tool_lookup_card(ctx, **safe_args)
        if name == "search_collection_cards":
            return _tool_search_collection_cards(ctx, **safe_args)
        if name == "propose_deck_swap":
            if "cuts" not in safe_args and "removals" in safe_args:
                safe_args["cuts"] = safe_args.pop("removals")
            if "adds" not in safe_args and "additions" in safe_args:
                safe_args["adds"] = safe_args.pop("additions")
            return _tool_propose_deck_swap(ctx, **safe_args)
        return {"error": f"Bilinmeyen arac: {name}"}
    except TypeError as exc:
        return {"error": f"Arac arguman hatasi ({name}): {exc}"}
    except Exception as exc:
        return {"error": f"Arac calisma hatasi ({name}): {exc}"}


def summarize_tool_result(name: str, result: dict[str, Any]) -> str:
    """UI'da gosterilecek kisa Turkce tool rozeti ozeti."""
    if result.get("error"):
        return f"Hata: {str(result['error'])[:80]}"
    if name == "list_deck_matches":
        return f"{result.get('returned', 0)} maç listelendi"
    if name == "get_match_turn_details":
        tr = result.get("turn_range") or [1, 99]
        return f"Maç #{result.get('match_db_id')} (Tur {tr[0]}-{tr[1]})"
    if name == "lookup_card":
        if not result.get("found"):
            return "Kart bulunamadı"
        leg = "yasal" if result.get("legal") else "format dışı"
        return f"{result.get('name')} (elde {result.get('owned_qty', 0)}x, {leg})"
    if name == "search_collection_cards":
        return f"{result.get('returned', 0)}/{result.get('total_matched', 0)} kart bulundu"
    if name == "propose_deck_swap":
        if not result.get("valid"):
            return f"Geçersiz taslak ({len(result.get('errors') or [])} hata)"
        wc = result.get("total_wc", 0)
        return f"Doğrulandı: {result.get('total_cards')} kart, {wc} WC"
    return "Tamamlandı"
