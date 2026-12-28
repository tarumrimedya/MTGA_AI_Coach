"""Yerel SQLite veritabani: mac gecmisi, AI kocluk analizleri ve ayarlar."""
import contextlib
import json
import re
import sqlite3
import time
from collections import Counter
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from app import paths

ROOT_DIR = paths.BUNDLE_DIR
DATA_DIR = paths.APP_DATA_DIR
DB_PATH = paths.DB_PATH

_DECK_SUFFIX_RE = re.compile(
    r"(?:[\s_-]+(?:AI(?:_[A-Za-z0-9]+)*|v\d+(?:[_-]?r\d+)?|r\d+))+$",
    re.IGNORECASE,
)


def split_deck_family(deck_name: str | None) -> tuple[str, str]:
    """Deste adini (ana_deste_ailesi, surum_etiketi) olarak ayirir."""
    raw = (deck_name or "").strip()
    if not raw or raw == "Bilinmeyen Deste":
        return "Bilinmeyen Deste", "Orijinal"
    m = _DECK_SUFFIX_RE.search(raw)
    if not m:
        return raw, "Orijinal"
    base = raw[: m.start()].strip(" _-")
    suffix = m.group(0).strip(" _-")
    if not base:
        return raw, "Orijinal"
    return base, suffix


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


@contextlib.contextmanager
def get_conn():
    paths.ensure_data_dir()
    conn = sqlite3.connect(paths.DB_PATH, timeout=15.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys=ON")
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def init_db() -> None:
    with get_conn() as conn:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS matches (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                match_id TEXT NOT NULL,
                game_number INTEGER NOT NULL,
                start_time TEXT,
                seconds INTEGER DEFAULT 0,
                turns INTEGER DEFAULT 0,
                format TEXT,
                match_type TEXT,
                winner TEXT,
                end_reason TEXT,
                match_winner TEXT,
                starting_player TEXT,
                final_life_me INTEGER,
                final_life_opp INTEGER,
                deck_name TEXT,
                deck_list_json TEXT,
                opening_hand_json TEXT,
                hands_by_turn_json TEXT,
                revealed_opp_hands_json TEXT,
                events_json TEXT,
                card_texts_json TEXT,
                stats_json TEXT,
                state_gaps INTEGER DEFAULT 0,
                lost_annotations INTEGER DEFAULT 0,
                life_matches_game INTEGER DEFAULT 1,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                UNIQUE(match_id, game_number)
            );

            CREATE TABLE IF NOT EXISTS analyses (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                match_db_id INTEGER NOT NULL UNIQUE,
                model TEXT NOT NULL,
                interaction_id TEXT,
                analysis_json TEXT NOT NULL,
                created_at TEXT NOT NULL,
                FOREIGN KEY(match_db_id) REFERENCES matches(id) ON DELETE CASCADE
            );

            CREATE TABLE IF NOT EXISTS match_qa (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                match_db_id INTEGER NOT NULL,
                question TEXT NOT NULL,
                answer TEXT NOT NULL,
                model TEXT NOT NULL,
                interaction_id TEXT,
                created_at TEXT NOT NULL,
                FOREIGN KEY(match_db_id) REFERENCES matches(id) ON DELETE CASCADE
            );

            CREATE TABLE IF NOT EXISTS cross_insights (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                deck_name TEXT,
                match_ids_json TEXT NOT NULL,
                model TEXT NOT NULL,
                insight_json TEXT NOT NULL,
                created_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS deck_recommendations (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                deck_name TEXT NOT NULL,
                format_name TEXT,
                model TEXT NOT NULL,
                recommendation_json TEXT NOT NULL,
                created_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS settings (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS deck_chat_messages (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                deck_family TEXT NOT NULL,
                concrete_deck TEXT,
                scope TEXT NOT NULL,
                role TEXT NOT NULL,
                content TEXT NOT NULL,
                tool_trace_json TEXT,
                deck_draft_json TEXT,
                model TEXT,
                interaction_id TEXT,
                created_at TEXT NOT NULL
            );

            CREATE INDEX IF NOT EXISTS idx_deck_chat_family_scope
                ON deck_chat_messages (deck_family, scope, id);

            CREATE TABLE IF NOT EXISTS deck_snapshots (
                deck_name TEXT PRIMARY KEY,
                deck_family TEXT NOT NULL,
                deck_version TEXT NOT NULL,
                format_name TEXT,
                tile_grp_id INTEGER,
                tile_card_name TEXT,
                deck_list_json TEXT NOT NULL,
                in_arena INTEGER DEFAULT 1,
                updated_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS api_usage (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                model TEXT NOT NULL,
                kind TEXT NOT NULL,
                status TEXT NOT NULL,
                pt_day TEXT NOT NULL,
                created_at_ts REAL NOT NULL,
                created_at TEXT NOT NULL
            );

            CREATE INDEX IF NOT EXISTS idx_api_usage_day ON api_usage(pt_day, model);
            CREATE INDEX IF NOT EXISTS idx_api_usage_ts ON api_usage(created_at_ts);
            """
        )
        cols = {row["name"] for row in conn.execute("PRAGMA table_info(cross_insights)").fetchall()}
        if "deck_name" not in cols:
            conn.execute("ALTER TABLE cross_insights ADD COLUMN deck_name TEXT")


def get_setting(key: str, default: str | None = None) -> str | None:
    with get_conn() as conn:
        row = conn.execute("SELECT value FROM settings WHERE key = ?", (key,)).fetchone()
        return row["value"] if row else default


def set_setting(key: str, value: str) -> None:
    now = utc_now()
    with get_conn() as conn:
        conn.execute(
            """
            INSERT INTO settings (key, value, updated_at)
            VALUES (?, ?, ?)
            ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at
            """,
            (key, value, now),
        )


def upsert_match(record: dict) -> tuple[int, bool]:
    """Maci kaydeder veya gunceller. (row_id, is_new) doner."""
    now = utc_now()
    with get_conn() as conn:
        game_number = record.get("game_number") or 1
        existing = conn.execute(
            "SELECT id, turns, winner FROM matches WHERE match_id = ? AND game_number = ?",
            (record["match_id"], game_number),
        ).fetchone()

        seconds = record.get("seconds") or 0
        turns = record.get("turns") or 0
        state_gaps = record.get("state_gaps") or 0
        lost_annotations = record.get("lost_annotations") or 0

        params = (
            record["match_id"],
            game_number,
            record.get("start_time"),
            seconds,
            turns,
            record.get("format"),
            record.get("match_type"),
            record.get("winner"),
            record.get("end_reason"),
            record.get("match_winner"),
            record.get("starting_player"),
            record.get("final_life_me"),
            record.get("final_life_opp"),
            record.get("deck_name"),
            json.dumps(record.get("deck_list") or [], ensure_ascii=False),
            json.dumps(record.get("opening_hand") or [], ensure_ascii=False),
            json.dumps(record.get("hands_by_turn") or {}, ensure_ascii=False),
            json.dumps(record.get("revealed_opp_hands") or [], ensure_ascii=False),
            json.dumps(record.get("events") or [], ensure_ascii=False),
            json.dumps(record.get("card_texts") or {}, ensure_ascii=False),
            json.dumps(record.get("stats") or {}, ensure_ascii=False),
            state_gaps,
            lost_annotations,
            1 if record.get("life_matches_game", True) else 0,
            now,
            now,
        )

        if existing is None:
            cur = conn.execute(
                """
                INSERT INTO matches (
                    match_id, game_number, start_time, seconds, turns, format, match_type,
                    winner, end_reason, match_winner, starting_player,
                    final_life_me, final_life_opp, deck_name, deck_list_json,
                    opening_hand_json, hands_by_turn_json, revealed_opp_hands_json,
                    events_json, card_texts_json, stats_json,
                    state_gaps, lost_annotations, life_matches_game, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                params,
            )
            return int(cur.lastrowid), True

        # Eger mac hala devam ederken kaydedildiyse veya daha fazla tur eklendiyse guncelle
        if (turns >= (existing["turns"] or 0)) or (
            not existing["winner"] and record.get("winner")
        ):
            conn.execute(
                """
                UPDATE matches SET
                    start_time = ?, seconds = ?, turns = ?, format = ?, match_type = ?,
                    winner = ?, end_reason = ?, match_winner = ?, starting_player = ?,
                    final_life_me = ?, final_life_opp = ?, deck_name = COALESCE(?, deck_name),
                    deck_list_json = CASE WHEN ? != '[]' THEN ? ELSE deck_list_json END,
                    opening_hand_json = ?, hands_by_turn_json = ?, revealed_opp_hands_json = ?,
                    events_json = ?, card_texts_json = ?, stats_json = ?,
                    state_gaps = ?, lost_annotations = ?, life_matches_game = ?, updated_at = ?
                WHERE id = ?
                """,
                (
                    record.get("start_time"),
                    seconds,
                    turns,
                    record.get("format"),
                    record.get("match_type"),
                    record.get("winner"),
                    record.get("end_reason"),
                    record.get("match_winner"),
                    record.get("starting_player"),
                    record.get("final_life_me"),
                    record.get("final_life_opp"),
                    record.get("deck_name"),
                    json.dumps(record.get("deck_list") or [], ensure_ascii=False),
                    json.dumps(record.get("deck_list") or [], ensure_ascii=False),
                    json.dumps(record.get("opening_hand") or [], ensure_ascii=False),
                    json.dumps(record.get("hands_by_turn") or {}, ensure_ascii=False),
                    json.dumps(record.get("revealed_opp_hands") or [], ensure_ascii=False),
                    json.dumps(record.get("events") or [], ensure_ascii=False),
                    json.dumps(record.get("card_texts") or {}, ensure_ascii=False),
                    json.dumps(record.get("stats") or {}, ensure_ascii=False),
                    state_gaps,
                    lost_annotations,
                    1 if record.get("life_matches_game", True) else 0,
                    now,
                    existing["id"],
                ),
            )
        return int(existing["id"]), False


def list_matches(
    limit: int = 100, deck_name: str | None = None, deck_family: str | None = None
) -> list[dict]:
    where = ""
    params: list = []
    if deck_name is not None:
        if deck_name == "Bilinmeyen Deste":
            where = "WHERE m.deck_name IS NULL OR m.deck_name = ''"
        else:
            where = "WHERE m.deck_name = ?"
            params.append(deck_name)
    fetch_limit = 500 if deck_family else limit
    params.append(fetch_limit)
    with get_conn() as conn:
        rows = conn.execute(
            f"""
            SELECT m.id, m.match_id, m.game_number, m.start_time, m.seconds, m.turns,
                   m.format, m.match_type, m.winner, m.end_reason, m.starting_player,
                   m.final_life_me, m.final_life_opp, m.deck_name, m.stats_json,
                   m.state_gaps, m.lost_annotations, m.life_matches_game,
                   CASE WHEN a.id IS NOT NULL THEN 1 ELSE 0 END AS has_analysis,
                   a.analysis_json AS analysis_json
            FROM matches m
            LEFT JOIN analyses a ON a.match_db_id = m.id
            {where}
            ORDER BY COALESCE(m.start_time, m.created_at) DESC, m.id DESC
            LIMIT ?
            """,
            params,
        ).fetchall()
    result = []
    for r in rows:
        item = dict(r)
        raw_an = item.pop("analysis_json", None)
        verdict = ""
        takeaway = ""
        if raw_an:
            try:
                parsed_an = json.loads(raw_an)
                verdict = str(parsed_an.get("verdict") or "")[:240]
                takeaway = str(parsed_an.get("single_takeaway") or "")[:180]
            except Exception:
                pass
        family, version = split_deck_family(item.get("deck_name"))
        if deck_family and family != deck_family:
            continue
        item["deck_family"] = family
        item["deck_version"] = version
        item["stats"] = json.loads(item.pop("stats_json") or "{}")
        item["has_analysis"] = bool(item["has_analysis"])
        item["analysis_verdict"] = verdict
        item["analysis_takeaway"] = takeaway
        item["life_matches_game"] = bool(item["life_matches_game"])
        result.append(item)
        if len(result) >= limit:
            break
    return result


def get_match(match_db_id: int) -> dict | None:
    with get_conn() as conn:
        row = conn.execute("SELECT * FROM matches WHERE id = ?", (match_db_id,)).fetchone()
        if not row:
            return None
        analysis_row = conn.execute(
            "SELECT model, interaction_id, analysis_json, created_at FROM analyses WHERE match_db_id = ?",
            (match_db_id,),
        ).fetchone()
        qa_rows = conn.execute(
            "SELECT id, question, answer, model, created_at FROM match_qa WHERE match_db_id = ? ORDER BY id ASC",
            (match_db_id,),
        ).fetchall()

    item = dict(row)
    for col, key in (
        ("deck_list_json", "deck_list"),
        ("opening_hand_json", "opening_hand"),
        ("hands_by_turn_json", "hands_by_turn"),
        ("revealed_opp_hands_json", "revealed_opp_hands"),
        ("events_json", "events"),
        ("card_texts_json", "card_texts"),
        ("stats_json", "stats"),
    ):
        item[key] = json.loads(item.pop(col) or ("{}" if "hands_by_turn" in col or "card_texts" in col or "stats" in col else "[]"))
    item["life_matches_game"] = bool(item["life_matches_game"])
    item["analysis"] = (
        {
            "model": analysis_row["model"],
            "interaction_id": analysis_row["interaction_id"],
            "created_at": analysis_row["created_at"],
            **json.loads(analysis_row["analysis_json"]),
        }
        if analysis_row
        else None
    )
    item["qa"] = [dict(q) for q in qa_rows]
    return item


def save_analysis(match_db_id: int, model: str, interaction_id: str | None, analysis: dict) -> dict:
    now = utc_now()
    payload = json.dumps(analysis, ensure_ascii=False)
    with get_conn() as conn:
        conn.execute(
            """
            INSERT INTO analyses (match_db_id, model, interaction_id, analysis_json, created_at)
            VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(match_db_id) DO UPDATE SET
                model = excluded.model,
                interaction_id = excluded.interaction_id,
                analysis_json = excluded.analysis_json,
                created_at = excluded.created_at
            """,
            (match_db_id, model, interaction_id, payload, now),
        )
    return {"model": model, "interaction_id": interaction_id, "created_at": now, **analysis}


def save_qa(match_db_id: int, question: str, answer: str, model: str, interaction_id: str | None) -> dict:
    now = utc_now()
    with get_conn() as conn:
        cur = conn.execute(
            """
            INSERT INTO match_qa (match_db_id, question, answer, model, interaction_id, created_at)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (match_db_id, question, answer, model, interaction_id, now),
        )
    return {
        "id": int(cur.lastrowid),
        "question": question,
        "answer": answer,
        "model": model,
        "created_at": now,
    }


def save_cross_insight(
    match_ids: list[int], model: str, insight: dict, deck_name: str | None = None
) -> dict:
    now = utc_now()
    with get_conn() as conn:
        cur = conn.execute(
            """
            INSERT INTO cross_insights (deck_name, match_ids_json, model, insight_json, created_at)
            VALUES (?, ?, ?, ?, ?)
            """,
            (deck_name, json.dumps(match_ids), model, json.dumps(insight, ensure_ascii=False), now),
        )
    return {
        "id": int(cur.lastrowid),
        "deck_name": deck_name,
        "match_ids": match_ids,
        "model": model,
        "created_at": now,
        **insight,
    }


def get_latest_cross_insight(deck_name: str | None = None) -> dict | None:
    with get_conn() as conn:
        if deck_name is None:
            row = conn.execute(
                "SELECT id, deck_name, match_ids_json, model, insight_json, created_at "
                "FROM cross_insights WHERE deck_name IS NULL ORDER BY id DESC LIMIT 1"
            ).fetchone()
            if not row:
                row = conn.execute(
                    "SELECT id, deck_name, match_ids_json, model, insight_json, created_at "
                    "FROM cross_insights ORDER BY id DESC LIMIT 1"
                ).fetchone()
        else:
            row = conn.execute(
                "SELECT id, deck_name, match_ids_json, model, insight_json, created_at "
                "FROM cross_insights WHERE deck_name = ? ORDER BY id DESC LIMIT 1",
                (deck_name,),
            ).fetchone()
            # Ayni deste ailesinin onceki surum/tum surum ozetine dus (or. 'MG (Tum Surumler)' -> 'MG')
            if not row:
                cleaned = deck_name.replace(" (Tum Surumler)", "").strip()
                target_fam, _ = split_deck_family(cleaned)
                all_rows = conn.execute(
                    "SELECT id, deck_name, match_ids_json, model, insight_json, created_at "
                    "FROM cross_insights WHERE deck_name IS NOT NULL ORDER BY id DESC LIMIT 50"
                ).fetchall()
                for cand in all_rows:
                    c_clean = (cand["deck_name"] or "").replace(" (Tum Surumler)", "").strip()
                    c_fam, _ = split_deck_family(c_clean)
                    if c_fam == target_fam:
                        row = cand
                        break
    if not row:
        return None
    return {
        "id": row["id"],
        "deck_name": row["deck_name"],
        "match_ids": json.loads(row["match_ids_json"]),
        "model": row["model"],
        "created_at": row["created_at"],
        **json.loads(row["insight_json"]),
    }


def save_deck_recommendation(
    deck_name: str, format_name: str | None, model: str, recommendation: dict
) -> dict:
    now = utc_now()
    with get_conn() as conn:
        cur = conn.execute(
            """
            INSERT INTO deck_recommendations (deck_name, format_name, model, recommendation_json, created_at)
            VALUES (?, ?, ?, ?, ?)
            """,
            (deck_name, format_name, model, json.dumps(recommendation, ensure_ascii=False), now),
        )
    return {
        "id": int(cur.lastrowid),
        "deck_name": deck_name,
        "format_name": format_name,
        "model": model,
        "created_at": now,
        **recommendation,
    }


def get_latest_deck_recommendation(deck_name: str, strict: bool = False) -> dict | None:
    with get_conn() as conn:
        row = conn.execute(
            "SELECT id, deck_name, format_name, model, recommendation_json, created_at "
            "FROM deck_recommendations WHERE deck_name = ? ORDER BY id DESC LIMIT 1",
            (deck_name,),
        ).fetchone()
        if not row and not strict:
            target_fam, _ = split_deck_family(deck_name)
            all_rows = conn.execute(
                "SELECT id, deck_name, format_name, model, recommendation_json, created_at "
                "FROM deck_recommendations ORDER BY id DESC LIMIT 50"
            ).fetchall()
            for cand in all_rows:
                c_fam, _ = split_deck_family(cand["deck_name"])
                if c_fam == target_fam:
                    row = cand
                    break
    if not row:
        return None
    return {
        "id": row["id"],
        "deck_name": row["deck_name"],
        "format_name": row["format_name"],
        "model": row["model"],
        "created_at": row["created_at"],
        **json.loads(row["recommendation_json"]),
    }


def list_deck_versions_with_rec_status(deck_family: str | None) -> list[dict]:
    """Ayni deste ailesindeki tum surumleri (Orijinal once) ve her birinin kendi onerisi olup olmadigini dondurur."""
    fam = (deck_family or "").strip()
    if not fam:
        return []
    with get_conn() as conn:
        match_rows = conn.execute(
            "SELECT deck_name, winner, start_time FROM matches ORDER BY start_time ASC, id ASC"
        ).fetchall()
        snap_rows = conn.execute(
            "SELECT deck_name, deck_version FROM deck_snapshots WHERE deck_family = ?",
            (fam,),
        ).fetchall()
        rec_rows = conn.execute(
            "SELECT deck_name, MAX(created_at) AS rec_created_at FROM deck_recommendations GROUP BY deck_name"
        ).fetchall()

    rec_map = {r["deck_name"]: r["rec_created_at"] for r in rec_rows if r["deck_name"]}
    entries: dict[str, dict] = {}
    order_seen: list[str] = []

    for r in match_rows:
        dn = (r["deck_name"] or "").strip()
        if not dn:
            continue
        r_fam, r_ver = split_deck_family(dn)
        if r_fam != fam:
            continue
        if dn not in entries:
            entries[dn] = {
                "name": dn,
                "version": r_ver,
                "is_base": r_ver == "Orijinal",
                "wins": 0,
                "losses": 0,
                "total": 0,
            }
            order_seen.append(dn)
        entries[dn]["total"] += 1
        if r["winner"] == "SEN":
            entries[dn]["wins"] += 1
        elif r["winner"] == "RAKIP":
            entries[dn]["losses"] += 1

    for sr in snap_rows:
        dn = (sr["deck_name"] or "").strip()
        if not dn or dn in entries:
            continue
        r_fam, r_ver = split_deck_family(dn)
        if r_fam != fam:
            continue
        entries[dn] = {
            "name": dn,
            "version": r_ver,
            "is_base": r_ver == "Orijinal",
            "wins": 0,
            "losses": 0,
            "total": 0,
        }
        order_seen.append(dn)

    if not entries:
        return []

    base_name = next((dn for dn in order_seen if entries[dn]["is_base"]), order_seen[0])
    ordered = [base_name] + [dn for dn in order_seen if dn != base_name]
    out: list[dict] = []
    for dn in ordered:
        e = entries[dn]
        decided = e["wins"] + e["losses"]
        wr = round((e["wins"] / decided) * 100) if decided > 0 else None
        out.append(
            {
                "name": dn,
                "version": e["version"],
                "is_base": dn == base_name,
                "wins": e["wins"],
                "losses": e["losses"],
                "total": e["total"],
                "winrate": wr,
                "has_rec": dn in rec_map,
                "rec_created_at": rec_map.get(dn),
            }
        )
    return out


def get_summary_stats() -> dict:
    with get_conn() as conn:
        rows = conn.execute("SELECT winner, deck_name, turns, stats_json FROM matches").fetchall()
        snap_rows = conn.execute(
            "SELECT deck_name, deck_family, deck_version, tile_grp_id, tile_card_name FROM deck_snapshots"
        ).fetchall()
    tile_by_fam: dict[str, dict] = {}
    for sr in snap_rows:
        if not sr["tile_card_name"]:
            continue
        fam_k = sr["deck_family"]
        cur = tile_by_fam.get(fam_k)
        is_orig = sr["deck_version"] == "Orijinal"
        if cur is None or (is_orig and not cur.get("_is_orig")):
            tile_by_fam[fam_k] = {
                "tile_grp_id": sr["tile_grp_id"],
                "tile_card_name": sr["tile_card_name"],
                "_is_orig": is_orig,
            }
    total = len(rows)
    wins = sum(1 for r in rows if r["winner"] == "SEN")
    losses = sum(1 for r in rows if r["winner"] == "RAKIP")
    floods = 0
    screws = 0
    decks: dict[str, dict] = {}
    families: dict[str, dict] = {}
    for r in rows:
        st = json.loads(r["stats_json"] or "{}")
        if st.get("mana_status") == "flood":
            floods += 1
        elif st.get("mana_status") == "screw":
            screws += 1
        dn = r["deck_name"] or "Bilinmeyen Deste"
        fam, ver = split_deck_family(dn)
        entry = decks.setdefault(
            dn, {"name": dn, "family": fam, "version": ver, "wins": 0, "losses": 0, "total": 0}
        )
        entry["total"] += 1
        if r["winner"] == "SEN":
            entry["wins"] += 1
        elif r["winner"] == "RAKIP":
            entry["losses"] += 1

        f_entry = families.setdefault(
            fam, {"family": fam, "wins": 0, "losses": 0, "total": 0, "versions": {}}
        )
        f_entry["total"] += 1
        if r["winner"] == "SEN":
            f_entry["wins"] += 1
        elif r["winner"] == "RAKIP":
            f_entry["losses"] += 1
        v_entry = f_entry["versions"].setdefault(
            dn, {"name": dn, "version": ver, "wins": 0, "losses": 0, "total": 0}
        )
        v_entry["total"] += 1
        if r["winner"] == "SEN":
            v_entry["wins"] += 1
        elif r["winner"] == "RAKIP":
            v_entry["losses"] += 1

    fam_list = []
    for f in families.values():
        tinfo = tile_by_fam.get(f["family"]) or {}
        f_copy = {
            **f,
            "tile_grp_id": tinfo.get("tile_grp_id"),
            "tile_card_name": tinfo.get("tile_card_name"),
            "versions": list(f["versions"].values()),
        }
        fam_list.append(f_copy)

    return {
        "total": total,
        "wins": wins,
        "losses": losses,
        "winrate": round((wins / total) * 100, 1) if total else 0.0,
        "floods": floods,
        "screws": screws,
        "decks": sorted(decks.values(), key=lambda x: x["total"], reverse=True),
        "families": sorted(fam_list, key=lambda x: x["total"], reverse=True),
    }


def list_deck_chat_messages(deck_family: str, scope: str, limit: int = 50) -> list[dict]:
    """Deste ailesi ve sekme kapsami icin sohbet gecmisini kronolojik (eskiden yeniye) dondurur."""
    lim = max(1, min(int(limit or 50), 200))
    with get_conn() as conn:
        rows = conn.execute(
            """
            SELECT id, deck_family, concrete_deck, scope, role, content,
                   tool_trace_json, deck_draft_json, model, interaction_id, created_at
            FROM deck_chat_messages
            WHERE deck_family = ? AND scope = ?
            ORDER BY id DESC
            LIMIT ?
            """,
            (deck_family, scope, lim),
        ).fetchall()
    out = []
    for r in reversed(rows):
        out.append(
            {
                "id": r["id"],
                "deck_family": r["deck_family"],
                "concrete_deck": r["concrete_deck"],
                "scope": r["scope"],
                "role": r["role"],
                "content": r["content"],
                "tool_trace": json.loads(r["tool_trace_json"] or "[]"),
                "deck_draft": json.loads(r["deck_draft_json"]) if r["deck_draft_json"] else None,
                "model": r["model"],
                "interaction_id": r["interaction_id"],
                "created_at": r["created_at"],
            }
        )
    return out


def save_deck_chat_turn(
    deck_family: str,
    concrete_deck: str | None,
    scope: str,
    user_message: str,
    assistant_content: str,
    tool_trace: list[dict] | None = None,
    deck_draft: dict | None = None,
    model: str | None = None,
    interaction_id: str | None = None,
) -> dict:
    """Kullanici mesaji ve asistan yanitini tek atomik SQLite transaction icinde kaydeder."""
    now = utc_now()
    trace_json = json.dumps(tool_trace or [], ensure_ascii=False)
    draft_json = json.dumps(deck_draft, ensure_ascii=False) if deck_draft else None
    with get_conn() as conn:
        cur_u = conn.execute(
            """
            INSERT INTO deck_chat_messages (
                deck_family, concrete_deck, scope, role, content,
                tool_trace_json, deck_draft_json, model, interaction_id, created_at
            ) VALUES (?, ?, ?, 'user', ?, NULL, NULL, NULL, NULL, ?)
            """,
            (deck_family, concrete_deck, scope, user_message, now),
        )
        cur_a = conn.execute(
            """
            INSERT INTO deck_chat_messages (
                deck_family, concrete_deck, scope, role, content,
                tool_trace_json, deck_draft_json, model, interaction_id, created_at
            ) VALUES (?, ?, ?, 'assistant', ?, ?, ?, ?, ?, ?)
            """,
            (deck_family, concrete_deck, scope, assistant_content, trace_json, draft_json, model, interaction_id, now),
        )
    return {
        "user_message": {
            "id": int(cur_u.lastrowid),
            "deck_family": deck_family,
            "concrete_deck": concrete_deck,
            "scope": scope,
            "role": "user",
            "content": user_message,
            "tool_trace": [],
            "deck_draft": None,
            "model": None,
            "interaction_id": None,
            "created_at": now,
        },
        "assistant_message": {
            "id": int(cur_a.lastrowid),
            "deck_family": deck_family,
            "concrete_deck": concrete_deck,
            "scope": scope,
            "role": "assistant",
            "content": assistant_content,
            "tool_trace": tool_trace or [],
            "deck_draft": deck_draft,
            "model": model,
            "interaction_id": interaction_id,
            "created_at": now,
        },
    }


def clear_deck_chat(deck_family: str, scope: str) -> int:
    with get_conn() as conn:
        cur = conn.execute(
            "DELETE FROM deck_chat_messages WHERE deck_family = ? AND scope = ?",
            (deck_family, scope),
        )
        return int(cur.rowcount or 0)


def list_recent_match_qa_for_family(deck_family: str, limit: int = 6) -> list[dict]:
    """Deste ailesine ait son tekli mac soru-cevap kayitlarini kronolojik dondurur."""
    lim = max(1, min(int(limit or 6), 30))
    with get_conn() as conn:
        rows = conn.execute(
            """
            SELECT q.id, q.match_db_id, m.deck_name, q.question, q.answer, q.created_at
            FROM match_qa q
            JOIN matches m ON m.id = q.match_db_id
            ORDER BY q.id DESC
            LIMIT 80
            """
        ).fetchall()
    picked = []
    for r in rows:
        fam, _ = split_deck_family(r["deck_name"])
        if fam != deck_family:
            continue
        picked.append(
            {
                "match_db_id": r["match_db_id"],
                "deck_name": r["deck_name"],
                "question": r["question"],
                "answer": r["answer"],
                "created_at": r["created_at"],
            }
        )
        if len(picked) >= lim:
            break
    picked.reverse()
    return picked


def upsert_deck_snapshots(snapshots: list[dict]) -> None:
    """MTGA log'daki aktif desteleri kalici arsivler; silinenleri in_arena=0 olarak isaretler."""
    if not snapshots:
        return
    now = utc_now()
    live_names: list[str] = []
    with get_conn() as conn:
        for s in snapshots:
            dn = (s.get("deck_name") or "").strip()
            if not dn:
                continue
            live_names.append(dn)
            fam, ver = split_deck_family(dn)
            conn.execute(
                """
                INSERT INTO deck_snapshots (
                    deck_name, deck_family, deck_version, format_name,
                    tile_grp_id, tile_card_name, deck_list_json, in_arena, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, 1, ?)
                ON CONFLICT(deck_name) DO UPDATE SET
                    deck_family = excluded.deck_family,
                    deck_version = excluded.deck_version,
                    format_name = COALESCE(excluded.format_name, deck_snapshots.format_name),
                    tile_grp_id = COALESCE(excluded.tile_grp_id, deck_snapshots.tile_grp_id),
                    tile_card_name = COALESCE(excluded.tile_card_name, deck_snapshots.tile_card_name),
                    deck_list_json = CASE WHEN excluded.deck_list_json != '[]' THEN excluded.deck_list_json ELSE deck_snapshots.deck_list_json END,
                    in_arena = 1,
                    updated_at = excluded.updated_at
                """,
                (
                    dn,
                    fam,
                    ver,
                    s.get("format_name"),
                    s.get("tile_grp_id"),
                    s.get("tile_card_name"),
                    json.dumps(s.get("deck_list") or [], ensure_ascii=False),
                    now,
                ),
            )
        if live_names:
            placeholders = ",".join("?" for _ in live_names)
            conn.execute(
                f"UPDATE deck_snapshots SET in_arena = 0 WHERE deck_name NOT IN ({placeholders})",
                live_names,
            )


def list_deck_snapshots(deck_family: str | None = None) -> list[dict]:
    """Kalici deste arsivini (opsiyonel olarak deste ailesine gore) dondurur."""
    with get_conn() as conn:
        if deck_family:
            rows = conn.execute(
                "SELECT * FROM deck_snapshots WHERE deck_family = ? ORDER BY deck_name ASC",
                (deck_family,),
            ).fetchall()
        else:
            rows = conn.execute("SELECT * FROM deck_snapshots ORDER BY deck_name ASC").fetchall()
    out = []
    for r in rows:
        item = dict(r)
        item["deck_list"] = json.loads(item.pop("deck_list_json") or "[]")
        item["in_arena"] = bool(item["in_arena"])
        out.append(item)
    return out


_PLACEHOLDER_CARD_NAMES = {"", "gizli kart", "bilinmeyen kart", "unknown"}


def get_known_cards_for_family(deck_family: str | None = None) -> list[str]:
    """Deste ailesine (veya son maclara) ait tum benzersiz kart adlarini dondurur."""
    names: set[str] = set()

    def _add(raw: object) -> None:
        if not isinstance(raw, str):
            return
        name = raw.strip()
        if len(name) < 3 or name.lower() in _PLACEHOLDER_CARD_NAMES:
            return
        names.add(name)

    with get_conn() as conn:
        if deck_family:
            m_rows = conn.execute(
                "SELECT deck_name, deck_list_json, card_texts_json FROM matches ORDER BY id DESC"
            ).fetchall()
            s_rows = conn.execute(
                "SELECT deck_name, deck_list_json FROM deck_snapshots WHERE deck_family = ?",
                (deck_family,),
            ).fetchall()
        else:
            m_rows = conn.execute(
                "SELECT deck_name, deck_list_json, card_texts_json FROM matches ORDER BY id DESC LIMIT 30"
            ).fetchall()
            s_rows = []

    for r in m_rows:
        if deck_family and split_deck_family(r["deck_name"])[0] != deck_family:
            continue
        try:
            for item in json.loads(r["deck_list_json"] or "[]"):
                if isinstance(item, dict):
                    _add(item.get("name"))
        except Exception:
            pass
        try:
            ct = json.loads(r["card_texts_json"] or "{}")
            if isinstance(ct, dict):
                for k in ct.keys():
                    _add(k)
        except Exception:
            pass

    for r in s_rows:
        try:
            for item in json.loads(r["deck_list_json"] or "[]"):
                if isinstance(item, dict):
                    _add(item.get("name"))
        except Exception:
            pass

    return sorted(names)


def get_pt_day_info() -> dict:
    """Google Gemini gunluk kotasi icin Pasifik Saat Dilimi (PT) gununu ve sifirlanma suresini dondurur."""
    try:
        tz = ZoneInfo("America/Los_Angeles")
    except Exception:
        tz = timezone(timedelta(hours=-8))
    now_pt = datetime.now(tz)
    next_midnight = (now_pt + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
    reset_sec = max(60, int((next_midnight - now_pt).total_seconds()))
    hours = reset_sec // 3600
    mins = (reset_sec % 3600) // 60
    reset_text = f"{hours} sa {mins} dk" if hours > 0 else f"{mins} dk"
    return {
        "pt_day": now_pt.strftime("%Y-%m-%d"),
        "reset_in_seconds": reset_sec,
        "reset_in_text": reset_text,
    }


def record_api_call(model: str, status: str, kind: str = "coach") -> None:
    """Gemini API cagri sonucunu yerel api_usage tablosuna kaydeder."""
    try:
        pt_day = get_pt_day_info()["pt_day"]
        with get_conn() as conn:
            conn.execute(
                """
                INSERT INTO api_usage (model, kind, status, pt_day, created_at_ts, created_at)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (model, kind, status, pt_day, time.time(), utc_now()),
            )
    except Exception:
        pass


def get_api_usage_counts(pt_day: str, rpm_window_sec: float = 60.0) -> dict[str, dict]:
    """Belirli PT gunu ve son 60 sn penceresi icin model bazli cagri ozetlerini dondurur."""
    cutoff = time.time() - rpm_window_sec
    with get_conn() as conn:
        day_rows = conn.execute(
            """
            SELECT model,
                   SUM(CASE WHEN status = 'ok' THEN 1 ELSE 0 END) AS ok_today,
                   SUM(CASE WHEN status = '429_rpd' THEN 1 ELSE 0 END) AS rpd_429_today,
                   SUM(CASE WHEN status = '429_rpm' THEN 1 ELSE 0 END) AS rpm_429_today,
                   SUM(CASE WHEN status = '503' THEN 1 ELSE 0 END) AS busy_503_today,
                   SUM(CASE WHEN status = 'timeout' THEN 1 ELSE 0 END) AS timeout_today,
                   COUNT(*) AS total_today
            FROM api_usage
            WHERE pt_day = ?
            GROUP BY model
            """,
            (pt_day,),
        ).fetchall()
        err_rows = conn.execute(
            """
            SELECT u.model, u.status, u.created_at_ts
            FROM api_usage u
            INNER JOIN (
                SELECT model, MAX(created_at_ts) AS max_ts
                FROM api_usage
                WHERE status != 'ok' AND pt_day = ?
                GROUP BY model
            ) latest ON u.model = latest.model AND u.created_at_ts = latest.max_ts
            """,
            (pt_day,),
        ).fetchall()
        rpm_rows = conn.execute(
            """
            SELECT model, COUNT(*) AS rpm_used
            FROM api_usage
            WHERE created_at_ts >= ? AND status IN ('ok', '429_rpm', '429_rpd')
            GROUP BY model
            """,
            (cutoff,),
        ).fetchall()

    out: dict[str, dict] = {}
    for r in day_rows:
        out[r["model"]] = {
            "ok_today": int(r["ok_today"] or 0),
            "rpd_429_today": int(r["rpd_429_today"] or 0),
            "rpm_429_today": int(r["rpm_429_today"] or 0),
            "busy_503_today": int(r["busy_503_today"] or 0),
            "timeout_today": int(r["timeout_today"] or 0),
            "total_today": int(r["total_today"] or 0),
            "last_error_ts": 0.0,
            "last_error_status": "",
            "rpm_used": 0,
        }
    for er in err_rows:
        item = out.setdefault(
            er["model"],
            {
                "ok_today": 0,
                "rpd_429_today": 0,
                "rpm_429_today": 0,
                "busy_503_today": 0,
                "timeout_today": 0,
                "total_today": 0,
                "last_error_ts": 0.0,
                "last_error_status": "",
                "rpm_used": 0,
            },
        )
        item["last_error_ts"] = float(er["created_at_ts"] or 0.0)
        item["last_error_status"] = str(er["status"] or "")
    for rr in rpm_rows:
        if rr["model"] in out:
            out[rr["model"]]["rpm_used"] = int(rr["rpm_used"] or 0)
    return out


def _norm_card_key(name: str | None) -> str:
    return re.sub(r"\s+", " ", (name or "").replace("///", "//")).strip().lower()


def _card_matches_name(candidate: str | None, target_low: str) -> bool:
    cand_low = _norm_card_key(candidate)
    if not cand_low or not target_low:
        return False
    if cand_low == target_low:
        return True
    t_front = target_low.split("//", 1)[0].strip()
    c_front = cand_low.split("//", 1)[0].strip()
    return bool(t_front and c_front and t_front == c_front)


def _deck_list_to_counter(deck_list: list[dict]) -> tuple[Counter[str], dict[str, str]]:
    qty_map: Counter[str] = Counter()
    display_map: dict[str, str] = {}
    for entry in deck_list or []:
        if not isinstance(entry, dict):
            continue
        nm = (entry.get("name") or "").strip()
        qty = int(entry.get("qty") or 0)
        if not nm or qty <= 0:
            continue
        k = _norm_card_key(nm)
        qty_map[k] += qty
        display_map.setdefault(k, nm)
    return qty_map, display_map


def build_family_evolution(deck_family: str | None) -> dict[str, Any] | None:
    """Ayni deste ailesindeki 2+ oynanmis surum icin deterministik A/B kart farki,
    WR/mana/tur kiyaslamasi ve eklenen kartlarin gercek mac ici kullanim istatistiklerini uretir.
    """
    fam = (deck_family or "").strip()
    if not fam:
        return None

    with get_conn() as conn:
        match_rows = conn.execute(
            """
            SELECT id, start_time, deck_name, winner, turns, stats_json,
                   deck_list_json, opening_hand_json, hands_by_turn_json, events_json
            FROM matches
            ORDER BY start_time ASC, id ASC
            """
        ).fetchall()
        snap_rows = conn.execute(
            "SELECT deck_name, deck_list_json FROM deck_snapshots WHERE deck_family = ?",
            (fam,),
        ).fetchall()

    snap_lists: dict[str, list[dict]] = {}
    for sr in snap_rows:
        dn = (sr["deck_name"] or "").strip()
        if not dn:
            continue
        try:
            dl = json.loads(sr["deck_list_json"] or "[]")
            if isinstance(dl, list) and dl:
                snap_lists[dn] = dl
        except Exception:
            continue

    by_deck: dict[str, dict[str, Any]] = {}
    order_seen: list[str] = []
    for r in match_rows:
        dn = (r["deck_name"] or "").strip()
        if not dn:
            continue
        r_fam, r_ver = split_deck_family(dn)
        if r_fam != fam:
            continue
        if dn not in by_deck:
            by_deck[dn] = {
                "name": dn,
                "version": r_ver,
                "matches": [],
                "deck_list": [],
            }
            order_seen.append(dn)
        by_deck[dn]["matches"].append(r)
        try:
            dl = json.loads(r["deck_list_json"] or "[]")
            if isinstance(dl, list) and dl:
                by_deck[dn]["deck_list"] = dl
        except Exception:
            pass

    if len(by_deck) < 2:
        return None

    for dn, item in by_deck.items():
        if not item["deck_list"] and dn in snap_lists:
            item["deck_list"] = snap_lists[dn]

    # Ana surum secimi: 'Orijinal' olan, yoksa ilk oynanan surum
    base_name = next(
        (dn for dn in order_seen if by_deck[dn]["version"] == "Orijinal"),
        order_seen[0],
    )
    ordered_names = [base_name] + [dn for dn in order_seen if dn != base_name]
    base_qty, base_disp = _deck_list_to_counter(by_deck[base_name]["deck_list"])

    versions_out: list[dict[str, Any]] = []
    base_wr: int | None = None

    for dn in ordered_names:
        item = by_deck[dn]
        m_list = item["matches"]
        wins = sum(1 for r in m_list if r["winner"] == "SEN")
        losses = sum(1 for r in m_list if r["winner"] == "RAKIP")
        decided = wins + losses
        total = len(m_list)
        wr = round((wins / decided) * 100) if decided > 0 else None
        turns_vals = [int(r["turns"]) for r in m_list if r["turns"]]
        avg_turns = round(sum(turns_vals) / len(turns_vals), 1) if turns_vals else 0.0
        floods = screws = balanced = 0
        for r in m_list:
            st = json.loads(r["stats_json"] or "{}")
            ms = st.get("mana_status")
            if ms == "flood":
                floods += 1
            elif ms == "screw":
                screws += 1
            elif ms == "balanced":
                balanced += 1

        if total < 3:
            confidence = "erken"
        elif total < 5:
            confidence = "orta"
        else:
            confidence = "guclu"

        cur_qty, cur_disp = _deck_list_to_counter(item["deck_list"])
        is_base = dn == base_name
        if is_base:
            base_wr = wr

        removed: list[dict[str, Any]] = []
        added: list[dict[str, Any]] = []
        added_card_usage: list[dict[str, Any]] = []
        wr_delta: int | None = None

        if not is_base:
            if wr is not None and base_wr is not None:
                wr_delta = wr - base_wr
            if base_qty and cur_qty:
                all_keys = sorted(set(base_qty.keys()) | set(cur_qty.keys()))
                for k in all_keys:
                    bq = base_qty.get(k, 0)
                    nq = cur_qty.get(k, 0)
                    if bq == nq:
                        continue
                    disp = cur_disp.get(k) or base_disp.get(k) or k
                    if bq > nq:
                        removed.append({"name": disp, "qty": bq - nq, "base_qty": bq, "new_qty": nq})
                    else:
                        added.append({"name": disp, "qty": nq - bq, "base_qty": bq, "new_qty": nq})

            # Eklenen kartlarin bu surumdeki gercek mac ici kullanimini deterministik olc
            if added:
                parsed_matches: list[dict[str, Any]] = []
                for r in m_list:
                    try:
                        oh = json.loads(r["opening_hand_json"] or "[]")
                    except Exception:
                        oh = []
                    try:
                        hbt = json.loads(r["hands_by_turn_json"] or "{}")
                    except Exception:
                        hbt = {}
                    try:
                        evs = json.loads(r["events_json"] or "[]")
                    except Exception:
                        evs = []
                    parsed_matches.append(
                        {"id": r["id"], "winner": r["winner"], "oh": oh, "hbt": hbt, "evs": evs}
                    )

                for add_item in added:
                    cname = add_item["name"]
                    t_low = _norm_card_key(cname)
                    seen_matches = 0
                    cast_count = 0
                    wins_when_seen = 0
                    total_when_seen = 0
                    sample_turns: list[str] = []

                    for pm in parsed_matches:
                        saw = any(_card_matches_name(x, t_low) for x in (pm["oh"] or []))
                        if not saw and isinstance(pm["hbt"], dict):
                            for cards_t in pm["hbt"].values():
                                if any(_card_matches_name(x, t_low) for x in (cards_t or [])):
                                    saw = True
                                    break
                        cast_turns_here: list[int] = []
                        prev_cast_key: tuple | None = None
                        for ev in pm["evs"] or []:
                            if not isinstance(ev, dict):
                                continue
                            if ev.get("player") != "SEN":
                                continue
                            if _card_matches_name(ev.get("card"), t_low):
                                saw = True
                                ev_kind = ev.get("kind")
                                if ev_kind in ("CastSpell", "Cast", "Play", "PlayLand"):
                                    t_num = ev.get("turn")
                                    cast_key = (t_num, ev.get("phase"), _norm_card_key(ev.get("card")))
                                    if ev_kind == "CastSpell" and cast_key == prev_cast_key:
                                        continue
                                    prev_cast_key = cast_key
                                    cast_count += 1
                                    if isinstance(t_num, int):
                                        cast_turns_here.append(t_num)
                        if saw:
                            seen_matches += 1
                            if pm["winner"] in ("SEN", "RAKIP"):
                                total_when_seen += 1
                                if pm["winner"] == "SEN":
                                    wins_when_seen += 1
                        for t_num in cast_turns_here:
                            if len(sample_turns) >= 4:
                                break
                            tag = f"#{pm['id']} T{t_num}"
                            if tag not in sample_turns:
                                sample_turns.append(tag)

                    added_card_usage.append(
                        {
                            "name": cname,
                            "qty_added": add_item["qty"],
                            "seen_matches": seen_matches,
                            "total_matches": total,
                            "cast_count": cast_count,
                            "wins_when_seen": wins_when_seen,
                            "total_when_seen": total_when_seen,
                            "sample_turns": sample_turns,
                        }
                    )

        versions_out.append(
            {
                "name": dn,
                "version": item["version"],
                "is_base": is_base,
                "total": total,
                "wins": wins,
                "losses": losses,
                "winrate": wr,
                "wr_delta": wr_delta,
                "avg_turns": avg_turns,
                "floods": floods,
                "screws": screws,
                "balanced": balanced,
                "total_cards": sum(cur_qty.values()),
                "confidence": confidence,
                "removed": removed,
                "added": added,
                "added_card_usage": added_card_usage,
            }
        )

    return {
        "deck_family": fam,
        "base_name": base_name,
        "versions": versions_out,
    }


def format_family_evolution_prompt(evo: dict[str, Any] | None) -> str:
    """build_family_evolution ciktisini AI prompt'lari icin kompakt metne cevirir."""
    if not evo or len(evo.get("versions") or []) < 2:
        return ""
    lines = [f"=== SURUM EVRIMI VE DEGISIKLIK ETKISI (A/B) — {evo['deck_family']} ==="]
    for v in evo["versions"]:
        role = "ANA" if v["is_base"] else "ALT"
        wr_str = f"%{v['winrate']}" if v["winrate"] is not None else "-"
        delta_str = ""
        if v.get("wr_delta") is not None:
            d = v["wr_delta"]
            delta_str = f" ({'+' if d >= 0 else ''}{d}% ana surume gore)"
        lines.append(
            f"- [{role}] {v['name']} ({v['version']}): {v['wins']}G/{v['losses']}M ({wr_str}){delta_str} | "
            f"{v['total']} mac [guven:{v['confidence']}] | {v['total_cards']} kart | "
            f"Ort.{v['avg_turns']} tur | Flood:{v['floods']} / Screw:{v['screws']}"
        )
        if not v["is_base"]:
            cuts_s = ", ".join(f"-{c['qty']} {c['name']}" for c in (v.get("removed") or [])) or "yok"
            adds_s = ", ".join(f"+{a['qty']} {a['name']}" for a in (v.get("added") or [])) or "yok"
            lines.append(f"    Kart Farki: Cikarilan [{cuts_s}] -> Eklenen [{adds_s}]")
            for u in v.get("added_card_usage") or []:
                st_str = f" (ornek: {', '.join(u['sample_turns'])})" if u.get("sample_turns") else ""
                wr_seen = (
                    f", gorulunce {u['wins_when_seen']}G/{u['total_when_seen'] - u['wins_when_seen']}M"
                    if u.get("total_when_seen")
                    else ""
                )
                lines.append(
                    f"    Kullanim: {u['name']} (+{u['qty_added']}): {u['seen_matches']}/{u['total_matches']} macta goruldu, "
                    f"{u['cast_count']}x oynandi{wr_seen}{st_str}"
                )
    return "\n".join(lines)
