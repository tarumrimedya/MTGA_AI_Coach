"""MTG Arena Player.log / Player-prev.log okuyucu ve zenginlestirici."""
import json
import os
import sys
from collections import Counter
from pathlib import Path

from app import db
from app.mtga import mtga_data as mdata
from app.mtga import mtga_game as mgame


def _extract_extras_from_logs(paths: list[Path], card_db: mdata.CardDb) -> tuple[dict, dict]:
    """Loglardan mac basina deste bilgisini ve gorulen rakip ellerini cikarir.

    Donus:
      decks_by_match: {match_id: {"name": str, "cards": [{"name": str, "qty": int}]}}
      revealed_by_game: {(match_id, game_number): [{"turn": int, "cards": [str]}]}
    """
    decks_by_match: dict[str, dict] = {}
    revealed_by_game: dict[tuple[str, int], list[dict]] = {}

    last_deck: dict | None = None

    for path in paths:
        if not path.exists():
            continue
        seat = None
        cur_key: tuple[str, int] | None = None
        cur_turn = 0
        zones: dict[int, dict] = {}
        objs: dict[int, dict] = {}

        with open(path, encoding="utf-8", errors="replace") as handle:
            for line in handle:
                # 1) Deste bilgisini yakala (CourseDeck iceren satirlar)
                if '"CourseDeck"' in line and "{" in line:
                    try:
                        payload = json.loads(line[line.index("{") :])
                        summary = payload.get("CourseDeckSummary") or {}
                        deck = payload.get("CourseDeck") or {}
                        main = deck.get("MainDeck") or []
                        if main:
                            counts: Counter[str] = Counter()
                            for entry in main:
                                nm = card_db.name(entry.get("cardId")) or f"grp{entry.get('cardId')}"
                                counts[nm] += int(entry.get("quantity", 1))
                            last_deck = {
                                "name": summary.get("Name") or "Isimsiz Deste",
                                "cards": [{"name": k, "qty": v} for k, v in counts.items()],
                            }
                    except Exception:
                        pass

                # 2) greToClientEvent icinden gorulen rakip ellerini yakala
                if "greToClientEvent" not in line or "{" not in line:
                    continue
                try:
                    event = json.loads(line[line.index("{") :])
                except Exception:
                    continue

                for msg in event.get("greToClientEvent", {}).get("greToClientMessages", []):
                    mtype = msg.get("type")
                    if mtype == "GREMessageType_ConnectResp":
                        seats = msg.get("systemSeatIds") or []
                        if seats:
                            seat = seats[0]
                    elif mtype == "GREMessageType_GameStateMessage":
                        gsm = msg.get("gameStateMessage") or {}
                        gi = gsm.get("gameInfo") or {}
                        mid, gnum = gi.get("matchID"), gi.get("gameNumber")
                        if mid and (cur_key is None or (mid, gnum) != cur_key):
                            cur_key = (mid, gnum)
                            cur_turn = 0
                            zones, objs = {}, {}
                            if last_deck and mid not in decks_by_match:
                                decks_by_match[mid] = last_deck
                        if gsm.get("turnInfo", {}).get("turnNumber"):
                            cur_turn = gsm["turnInfo"]["turnNumber"]
                        for z in gsm.get("zones") or []:
                            zones[z["zoneId"]] = z
                        for o in gsm.get("gameObjects") or []:
                            objs[o["instanceId"]] = o
                    elif mtype == "GREMessageType_SelectNReq" and cur_key and seat is not None:
                        sel = msg.get("selectNReq") or {}
                        ids = sel.get("ids") or []
                        opp_cards: list[str] = []
                        for iid in ids:
                            o = objs.get(iid) or {}
                            grp = o.get("grpId")
                            zt = (zones.get(o.get("zoneId")) or {}).get("type")
                            own = o.get("ownerSeatId")
                            if grp and zt == "ZoneType_Hand" and own and own != seat:
                                opp_cards.append(card_db.name(grp) or f"grp{grp}")
                        if opp_cards:
                            bucket = revealed_by_game.setdefault(cur_key, [])
                            # Ayni turda birebir ayni listeyi tekrarlama
                            if not bucket or bucket[-1]["turn"] != cur_turn or bucket[-1]["cards"] != opp_cards:
                                bucket.append({"turn": cur_turn, "cards": opp_cards})

    return decks_by_match, revealed_by_game


def _lookup_cards_by_name(card_db: mdata.CardDb, names: set[str]) -> dict[str, dict]:
    """Verilen kart adlari icin yerel MTGA veritabanindan ozet metinleri ceker."""
    result: dict[str, dict] = {}
    for name in sorted(names):
        if not name or name == mgame.HIDDEN or name.startswith("grp"):
            continue
        row = card_db.conn.execute(
            f"""
            SELECT c.GrpId FROM Cards c
            JOIN {card_db.table} l ON c.TitleId = l.LocId
            WHERE l.Loc = ?
            ORDER BY c.IsPrimaryCard DESC, c.IsToken ASC
            LIMIT 1
            """,
            (name,),
        ).fetchone()
        if not row:
            continue
        info = card_db.card(row["GrpId"])
        if info:
            result[name] = {
                "manaCost": info.get("manaCost") or "",
                "type": info.get("type") or "",
                "subtype": info.get("subtype") or "",
                "power": info.get("power") or "",
                "toughness": info.get("toughness") or "",
                "abilities": info.get("abilities") or [],
            }
    return result


def _is_land(card_name: str, card_texts: dict[str, dict]) -> bool:
    info = card_texts.get(card_name)
    if not info:
        return False
    return "Land" in (info.get("type") or "")


def _compute_stats(game: mgame.Game, card_texts: dict[str, dict]) -> dict:
    opening = game.opening_hand or []
    opening_lands = sum(1 for c in opening if _is_land(c, card_texts))
    opening_spells = len(opening) - opening_lands

    drawn_cards = [
        e.get("card")
        for e in game.events
        if e.get("kind") == "Draw" and e.get("player") == "SEN" and e.get("card") and e.get("card") != mgame.HIDDEN
    ]
    drawn_lands = sum(1 for c in drawn_cards if _is_land(c, card_texts))
    drawn_spells = len(drawn_cards) - drawn_lands
    lands_played = sum(
        1 for e in game.events if e.get("kind") == "PlayLand" and e.get("player") == "SEN"
    )
    spells_cast_me = sum(
        1 for e in game.events if e.get("kind") == "CastSpell" and e.get("player") == "SEN"
    )
    spells_cast_opp = sum(
        1 for e in game.events if e.get("kind") == "CastSpell" and e.get("player") == "RAKIP"
    )

    total_seen = len(opening) + len(drawn_cards)
    total_lands = opening_lands + drawn_lands
    my_turns = ((game.turn.get("turnNumber") or 0) + (1 if game.starter == "SEN" else 0)) // 2

    mana_status = "balanced"
    mana_note = "Dengeli mana dagilimi"
    if my_turns >= 4 and lands_played <= 3 and drawn_lands == 0:
        mana_status = "screw"
        mana_note = f"{my_turns} turda {lands_played} toprakta takili kalindi (cekilen toprak: 0)"
    elif my_turns >= 5 and lands_played <= 3:
        mana_status = "screw"
        mana_note = f"{my_turns} turda yalnizca {lands_played} toprak oynanabildi"
    elif total_seen >= 11 and drawn_lands >= 4 and (total_lands / max(total_seen, 1)) >= 0.50:
        mana_status = "flood"
        mana_note = f"Gorulen {total_seen} kartin {total_lands}'i toprak (cekilen {len(drawn_cards)} kartin {drawn_lands}'i)"

    return {
        "opening_lands": opening_lands,
        "opening_spells": opening_spells,
        "drawn_lands": drawn_lands,
        "drawn_spells": drawn_spells,
        "total_draws": len(drawn_cards),
        "total_seen": total_seen,
        "total_lands": total_lands,
        "lands_played": lands_played,
        "spells_cast_me": spells_cast_me,
        "spells_cast_opp": spells_cast_opp,
        "my_turns": my_turns,
        "mana_status": mana_status,
        "mana_note": mana_note,
    }


_scanned_archives: dict[str, tuple[int, float]] = {}


def _all_log_paths(game_dir: Path, max_utc_logs: int = 12) -> list[Path]:
    """MTGA_Data/Logs/Logs altindaki son UTC_Log arsivleri + Player-prev.log + Player.log."""
    paths: list[Path] = []
    utc_dir = game_dir / "MTGA_Data" / "Logs" / "Logs"
    if utc_dir.is_dir():
        utc_files = sorted(utc_dir.glob("UTC_Log*.log"), key=lambda p: p.stat().st_mtime)
        paths.extend(utc_files[-max_utc_logs:])
    # Player-prev.log once, Player.log en sonda
    paths.extend(list(reversed(mdata.log_files())))
    return [p for p in paths if p.exists()]


def get_log_mtime() -> float:
    mtimes = [p.stat().st_mtime for p in mdata.log_files() if p.exists()]
    try:
        override = os.environ.get("MTGA_DIR") or db.get_setting("mtga_dir")
        gd = mdata.find_game_dir(override)
        utc_dir = gd / "MTGA_Data" / "Logs" / "Logs"
        if utc_dir.is_dir():
            for p in utc_dir.glob("UTC_Log*.log"):
                mtimes.append(p.stat().st_mtime)
    except (mdata.MtgaError, SystemExit, OSError):
        pass
    return max(mtimes) if mtimes else 0.0


def sync_logs(game_dir_override: str | None = None, force: bool = False) -> dict:
    """UTC_Log arsivlerini + Player-prev.log + Player.log dosyalarini okuyup maclari SQLite'a yazar."""
    override = game_dir_override or os.environ.get("MTGA_DIR") or db.get_setting("mtga_dir")
    try:
        game_dir = mdata.find_game_dir(override)
    except (mdata.MtgaError, SystemExit) as exc:
        return {"ok": False, "error": str(exc), "imported": 0, "updated": 0, "total_in_logs": 0}

    all_paths = _all_log_paths(game_dir)
    if not all_paths:
        return {"ok": False, "error": "Player.log bulunamadi.", "imported": 0, "updated": 0, "total_in_logs": 0}

    # Degismemis eski UTC_Log dosyalarini her 5 saniyede tekrar parse etme
    paths_to_scan: list[Path] = []
    for p in all_paths:
        st = p.stat()
        sig = (st.st_size, st.st_mtime)
        if force or p.name == "Player.log" or _scanned_archives.get(str(p)) != sig:
            paths_to_scan.append(p)

    if not paths_to_scan:
        return {"ok": True, "imported": 0, "updated": 0, "total_in_logs": 0, "game_dir": str(game_dir)}

    try:
        card_db = mdata.CardDb(game_dir)
    except (mdata.MtgaError, SystemExit, Exception) as exc:
        return {"ok": False, "error": str(exc), "imported": 0, "updated": 0, "total_in_logs": 0}
    try:
        games = mgame.read_games(paths_to_scan, card_db)
        decks_by_match, revealed_by_game = _extract_extras_from_logs(paths_to_scan, card_db)

        for p in paths_to_scan:
            if p.name != "Player.log":
                st = p.stat()
                _scanned_archives[str(p)] = (st.st_size, st.st_mtime)

        imported = 0
        updated = 0

        for game in games:
            summary = game.summary()
            # Sadece matchId'si olan ve en az 1 turu/olayi olan oyunlari kaydet
            if not summary.get("matchId") or (not summary.get("turns") and not game.events):
                continue

            deck_info = decks_by_match.get(game.match_id) or {}
            game_num = summary.get("game") or 1
            revealed = (
                revealed_by_game.get((game.match_id, game.game_number))
                or revealed_by_game.get((game.match_id, game_num))
                or []
            )

            # Oyunda gecen tum benzersiz kart adlarini topla
            card_names: set[str] = set(game.opening_hand or [])
            for e in game.events:
                if e.get("card"):
                    card_names.add(e["card"])
                for t in e.get("targets") or []:
                    if t not in ("SEN", "RAKIP"):
                        card_names.add(t)
            for rev in revealed:
                card_names.update(rev["cards"])
            for c in deck_info.get("cards") or []:
                card_names.add(c["name"])

            card_texts = _lookup_cards_by_name(card_db, card_names)
            stats = _compute_stats(game, card_texts)
            final_life = summary.get("finalLife") or {}

            record = {
                "match_id": summary["matchId"],
                "game_number": game_num,
                "start_time": summary["start"],
                "seconds": summary.get("seconds") or 0,
                "turns": summary.get("turns") or 0,
                "format": summary["format"],
                "match_type": summary["matchType"],
                "winner": summary["winner"],
                "end_reason": summary["endReason"],
                "match_winner": summary["matchWinner"],
                "starting_player": summary["startingPlayer"],
                "final_life_me": final_life.get("SEN"),
                "final_life_opp": final_life.get("RAKIP"),
                "deck_name": deck_info.get("name"),
                "deck_list": deck_info.get("cards") or [],
                "opening_hand": game.opening_hand or [],
                "hands_by_turn": {str(k): v for k, v in (game.hands or {}).items()},
                "revealed_opp_hands": revealed,
                "events": game.events,
                "card_texts": card_texts,
                "stats": stats,
                "state_gaps": summary["stateGaps"],
                "lost_annotations": summary["lostAnnotations"],
                "life_matches_game": summary["lifeMatchesGame"],
            }

            _, is_new = db.upsert_match(record)
            if is_new:
                imported += 1
            else:
                updated += 1

        return {
            "ok": True,
            "imported": imported,
            "updated": updated,
            "total_in_logs": len(games),
            "game_dir": str(game_dir),
        }
    finally:
        card_db.conn.close()
