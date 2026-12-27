"""MTG Arena maclarini ve format kurallarini oyunun kendi log'undan cozer.

Komutlar:
  games                     Log'daki oyunlari listeler
  match [--index N]         Bir oyunu tur tur cozer (varsayilan: son oyun)
                            --json ile yapisal cikti, --out ile dosyaya yazma
  formats [AD ...]          Format sinirlarini, setleri ve yasakli kartlari gosterir

Log'u degistirmez. Oyuncu adlarini okumaz ve yazmaz. Kart adlari icin mtga-data
skill'indeki mtga_data.py dosyasini kullanir.
"""
import argparse
import json
import sys
from collections import Counter
from datetime import datetime
from pathlib import Path

from app.mtga import mtga_data as data

PHASES = {"Phase_Main1": "Ana-1", "Phase_Main2": "Ana-2"}
STEPS = {
    "Step_Upkeep": "Upkeep",
    "Step_Draw": "Cekme",
    "Step_BeginCombat": "Savas basi",
    "Step_DeclareAttack": "Saldiri",
    "Step_DeclareBlock": "Blok",
    "Step_FirstStrikeDamage": "Ilk vurus",
    "Step_CombatDamage": "Savas hasari",
    "Step_EndCombat": "Savas sonu",
    "Step_End": "Tur sonu",
    "Step_Cleanup": "Temizlik",
}
ZONE_TEXT = {
    "CastSpell": "{p} OYNADI: {c}",
    "PlayLand": "{p} toprak oynadi: {c}",
    "Draw": "{p} kart cekti: {c}",
    "Resolve": "cozuldu: {c}",
    "Countered": "KARSILIK VERILDI: {c}",
    "Destroy": "yok edildi: {c}",
    "SBA_Damage": "hasarla oldu: {c}",
    "SBA_ZeroToughness": "dayanikliligi 0, oldu: {c}",
    "Discard": "{p} atti: {c}",
    "Return": "geri dondu: {c}",
    "Put": "kondu: {c}",
    "Warp": "Warp: {c}",
    "Sacrifice": "kurban edildi: {c}",
    "Surveil": "surveil ile mezarliga gitti: {c}",
    "SBA_LegendRule": "legend kurali ile mezarliga gitti: {c}",
    "SBA_UnattachedAura": "bagli oldugu kart gidince mezarliga gitti: {c}",
    "Exile": "surgun edildi: {c}",
    "Mill": "mill ile mezarliga gitti: {c}",
}
# 1-5 Enums tablosundaki Color ile aynidir. 12 tabloda yok; yalnizca {C} ureten topraklarda goruldu.
MANA_COLORS = {1: "W", 2: "U", 3: "B", 4: "R", 5: "G", 12: "C"}
END_REASONS = {"Concede": "pes etti", "Timeout": "sure doldu"}
SINGLETON, NO_COPY_LIMIT = 1, 2
HIDDEN = "gizli kart"


def detail(annotation, key, default=None):
    for item in annotation.get("details", []):
        if item.get("key") == key:
            values = item.get("valueInt32") or item.get("valueString") or []
            return values[0] if values else default
    return default


class Game:
    """Tek bir oyunun durumlarini sirayla isleyip olay listesi uretir."""

    def __init__(self, match_id, game_number, seat, db):
        self.match_id, self.game_number, self.seat, self.db = match_id, game_number, seat, db
        self.objects, self.alias, self.zones = {}, {}, {}
        self.turn, self.events, self.stack_events = {}, [], {}
        self.life, self.final_life, self.teams = {}, {}, {}
        self.seen_attack, self.seen_block = set(), set()
        self.opening_hand, self.hands = None, {}
        self.results, self.first_ts, self.last_ts = None, None, None
        self.format, self.states, self.gaps, self.last_state_id = None, 0, 0, None
        self.match_type, self.ended = None, False
        self.starter, self.deck_changes = None, None
        self.summarized = []  # oyunun log'a ozet olarak yazdigi durumlarin annotation sayilari

    def who(self, seat):
        return "SEN" if seat == self.seat else "RAKIP"

    def obj(self, instance):
        seen = set()
        while instance not in self.objects and instance in self.alias and instance not in seen:
            seen.add(instance)
            instance = self.alias[instance]
        return self.objects.get(instance, {})

    def is_player(self, instance):
        return instance in self.life

    def name(self, instance):
        if self.is_player(instance):
            return self.who(instance)
        item = self.obj(instance)
        if item.get("type") in ("GameObjectType_Ability", "GameObjectType_TriggerHolder"):
            return (self.db.name(item.get("objectSourceGrpId")) or "kaynak") + " yetenegi"
        grp_id = item.get("grpId")
        return (self.db.name(grp_id) or f"grp{grp_id}") if grp_id else HIDDEN

    def is_mana_ability(self, instance):
        row = self.db.conn.execute(
            "select Category, SubCategory from Abilities where Id = ?", (self.obj(instance).get("grpId"),)
        ).fetchone()
        return bool(row) and tuple(row) == (1, 1)  # 1/1: aktive edilen mana yetenegi

    def ability_text(self, instance):
        item = self.obj(instance)
        row = self.db.conn.execute("select TextId from Abilities where Id = ?", (item.get("grpId"),)).fetchone()
        text = (self.db.text(row[0]) if row else "") or ""
        return text.replace("CARDNAME", self.db.name(item.get("objectSourceGrpId")) or "")

    def add(self, ts, kind, text, **extra):
        phase = STEPS.get(self.turn.get("step"), PHASES.get(self.turn.get("phase"), "-"))
        event = {
            "turn": self.turn.get("turnNumber"),
            "activePlayer": self.who(self.turn["activePlayer"]) if self.turn.get("activePlayer") else None,
            "phase": phase,
            "seconds": (ts - self.first_ts) // 1000,
            "kind": kind,
            "text": text,
            "targets": [],
            "manaPaid": [],
            **extra,
        }
        self.events.append(event)
        return event

    def hand(self):
        for zone in self.zones.values():
            if zone.get("type") == "ZoneType_Hand" and zone.get("ownerSeatId") == self.seat:
                return [self.name(i) for i in zone.get("objectInstanceIds", [])]
        return None

    def feed(self, state, ts):
        self.states += 1
        self.first_ts = self.first_ts or ts
        self.last_ts = ts
        previous = state.get("prevGameStateId")
        # Full durum masanin tamamini yeniden gonderir; onceki numaraya baglanmamasi kayip degildir.
        full = state.get("type") == "GameStateType_Full"
        if not full and previous is not None and self.last_state_id is not None and previous != self.last_state_id:
            self.gaps += 1
        self.last_state_id = state.get("gameStateId")

        info = state.get("gameInfo", {})
        self.format = info.get("superFormat", self.format)
        self.results = info.get("results", self.results)
        self.match_type = info.get("matchWinCondition", self.match_type)
        turn = state.get("turnInfo") or {}
        if turn.get("turnNumber"):
            self.turn = turn
            if self.starter is None and turn["turnNumber"] == 1 and turn.get("activePlayer"):
                self.starter = self.who(turn["activePlayer"])
        for zone in state.get("zones", []):
            self.zones.setdefault(zone["zoneId"], {}).update(zone)
        for item in state.get("gameObjects", []):
            self.objects.setdefault(item["instanceId"], {}).update(item)
        for player in state.get("players", []):
            seat = player["systemSeatNumber"]
            self.life.setdefault(seat, player.get("startingLifeTotal", 20))
            # Protobuf varsayilan 0 degerini JSON'dan atlar; lifeTotal yoksa can 0'dir.
            self.final_life[seat] = player.get("lifeTotal", 0)
            self.teams[player.get("teamId")] = seat

        annotations = sorted(state.get("annotations", []), key=lambda a: a.get("id", 0))
        for item in annotations:
            if "AnnotationType_ObjectIdChanged" in item.get("type", []):
                self.alias[detail(item, "new_id")] = detail(item, "orig_id")
        finished = {
            i
            for item in annotations
            if "AnnotationType_AbilityInstanceDeleted" in item.get("type", [])
            for i in item.get("affectedIds", [])
        }
        # Ayni anda vuran kaynaklar tek can degisimi uretir; kaynak olarak hepsi gerekir.
        self.damage_sources = {}
        for item in annotations:
            if "AnnotationType_DamageDealt" in item.get("type", []):
                for target in item.get("affectedIds", []):
                    self.damage_sources.setdefault(target, []).append(self.name(item.get("affectorId")))
        for item in annotations:
            self.annotation(item, ts, finished)
        for item in annotations:  # odeme, buyunun olayi olustuktan sonra baglanir
            if "AnnotationType_ManaPaid" in item.get("type", []):
                self.mana(item, ts)
        self.targets(state)
        self.combat(state, ts)
        if self.game_result() and not self.ended:
            self.ended = True
            self.add(ts, "GameOver", self.ending(), player=self.winner(), reason=self.reason())

        hand = self.hand()
        if hand is not None:
            if self.opening_hand is None and self.turn.get("turnNumber") == 1:
                self.opening_hand = hand
            if self.turn.get("turnNumber"):
                self.hands[self.turn["turnNumber"]] = hand

    def annotation(self, item, ts, finished):
        kinds = item.get("type", [])
        source = item.get("affectorId")
        if "AnnotationType_ZoneTransfer" in kinds:
            category = detail(item, "category")
            for instance in item.get("affectedIds", []):
                card = self.obj(instance)
                seat = card.get("controllerSeatId") or card.get("ownerSeatId")
                text = ZONE_TEXT.get(category, str(category) + ": {c}").format(p=self.who(seat), c=self.name(instance))
                if category in ("Destroy", "Countered") and source:
                    text += f"  (sebep: {self.name(source)})"
                event = self.add(ts, category, text, card=self.name(instance), player=self.who(seat))
                if category == "CastSpell":
                    self.stack_events[instance] = event
        elif "AnnotationType_AbilityInstanceCreated" in kinds:
            for instance in item.get("affectedIds", []):
                if instance in finished:  # mana yetenekleri ayni durumda baslayip biter
                    continue
                if self.is_mana_ability(instance):  # elle acilan mana yetenegi ayni durumda bitmeyebilir
                    continue
                seat = self.obj(instance).get("controllerSeatId")
                source_name = self.name(source)
                ability = self.ability_text(instance)
                text = f"{self.who(seat)} yetenek: {source_name} -> '{ability[:80]}'"
                self.stack_events[instance] = self.add(ts, "Ability", text, card=source_name, player=self.who(seat))
        elif "AnnotationType_TokenCreated" in kinds:
            for instance in item.get("affectedIds", []):
                seat = self.obj(instance).get("controllerSeatId")
                text = f"{self.who(seat)} token aldi: {self.name(instance)}  (kaynak: {self.name(source)})"
                self.add(ts, "Token", text, card=self.name(instance), player=self.who(seat))
        elif "AnnotationType_CounterAdded" in kinds:
            amount = detail(item, "transaction_amount", 1)
            counter = self.db.enum("CounterType", detail(item, "counter_type")) or "counter"
            for instance in item.get("affectedIds", []):
                text = f"{self.name(instance)}: {amount} adet {counter} counter  (kaynak: {self.name(source)})"
                self.add(ts, "Counter", text, card=self.name(instance), amount=amount, counter=counter)
        elif "AnnotationType_DamageDealt" in kinds:
            amount = detail(item, "damage")
            for instance in item.get("affectedIds", []):
                text = f"HASAR {amount}: {self.name(source)} -> {self.name(instance)}"
                self.add(ts, "Damage", text, amount=amount, card=self.name(source), target=self.name(instance))
        elif "AnnotationType_ModifiedLife" in kinds:
            change = detail(item, "life")
            single = self.name(source) if self.obj(source) or self.is_player(source) else None
            for seat in item.get("affectedIds", []):
                self.life[seat] = self.life.get(seat, 20) + change
                text = f"can {change:+d}: {self.who(seat)} = {self.life[seat]}"
                cause = ", ".join(self.damage_sources.get(seat, [])) or single
                if cause:
                    text += f"  (kaynak: {cause})"
                self.add(ts, "Life", text, amount=change, player=self.who(seat), life=self.life[seat], cause=cause)

    def mana(self, item, ts):
        code = detail(item, "color")
        paid = {"source": self.name(item.get("affectorId")), "color": MANA_COLORS.get(code, f"?{code}")}
        for instance in item.get("affectedIds", []):
            event = self.stack_events.get(instance)
            if event is not None:
                event["manaPaid"].append(paid)
            else:
                text = f"mana harcandi: {{{paid['color']}}} {paid['source']} -> {self.name(instance)}"
                self.add(ts, "Mana", text, card=self.name(instance), manaPaid=[paid])

    def targets(self, state):
        for item in state.get("persistentAnnotations", []):
            if "AnnotationType_TargetSpec" in item.get("type", []):
                event = self.stack_events.get(item.get("affectorId"))
                if event is not None:
                    for target in (self.name(i) for i in item.get("affectedIds", [])):
                        if target not in event["targets"]:
                            event["targets"].append(target)

    def combat(self, state, ts):
        for item in state.get("gameObjects", []):
            key = (self.turn.get("turnNumber"), item["instanceId"])
            seat = self.who(item.get("controllerSeatId"))
            card = self.name(item["instanceId"])
            if item.get("attackState") == "AttackState_Attacking" and key not in self.seen_attack:
                self.seen_attack.add(key)
                stats = f"{item.get('power', {}).get('value')}/{item.get('toughness', {}).get('value')}"
                target = self.name(item.get("attackInfo", {}).get("targetId"))
                text = f"{seat} SALDIRDI: {card} ({stats}) -> {target}"
                self.add(ts, "Attack", text, card=card, player=seat, target=target)
            if item.get("blockState") == "BlockState_Blocking" and key not in self.seen_block:
                self.seen_block.add(key)
                blocked = [self.name(i) for i in item.get("blockInfo", {}).get("attackerIds", [])]
                self.add(ts, "Block", f"{seat} BLOK: {card} -> {blocked}", card=card, player=seat, target=blocked)

    def game_result(self):
        """results maçtaki tüm oyunların sonucunu sırayla taşır; sonraki oyunun ilk durumunda
        öncekinin sonucu da vardır. Bu oyunun sonucu, oyun numarasına denk gelen kayıttır."""
        games = [r for r in self.results or [] if r.get("scope") == "MatchScope_Game"]
        return games[self.game_number - 1] if self.game_number and len(games) >= self.game_number else None

    def match_winner(self):
        for result in self.results or []:
            if result.get("scope") == "MatchScope_Match":
                seat = self.teams.get(result.get("winningTeamId"))
                return self.who(seat) if seat else None
        return None

    def winner(self):
        result = self.game_result()
        seat = self.teams.get(result.get("winningTeamId")) if result else None
        return self.who(seat) if seat else None

    def reason(self):
        result = self.game_result()
        return result.get("reason", "").removeprefix("ResultReason_") if result else None

    def ending(self):
        """Pes etmede sonuc alani kaybedeni soylemez; kazanmayan taraf kaybedendir."""
        winner, reason = self.winner(), self.reason()
        if winner is None:
            return f"OYUN BITTI: kazanan yok ({reason})"
        loser = "RAKIP" if winner == "SEN" else "SEN"
        if reason == "Game":
            return f"OYUN BITTI: {winner} kazandi"
        return f"OYUN BITTI: {loser} {END_REASONS.get(reason, reason)}, {winner} kazandi"

    def summary(self):
        return {
            "matchId": self.match_id,
            "game": self.game_number,
            "format": self.format,
            "matchType": (self.match_type or "").removeprefix("MatchWinCondition_") or None,
            "start": datetime.fromtimestamp(self.first_ts / 1000).isoformat(timespec="seconds"),
            "seconds": (self.last_ts - self.first_ts) // 1000,
            "turns": self.turn.get("turnNumber"),
            "winner": self.winner(),
            "endReason": self.reason(),
            "matchWinner": self.match_winner(),
            "startingPlayer": self.starter,
            "deckChanges": self.deck_changes,
            "finalLife": {self.who(s): v for s, v in self.final_life.items()},
            "stateGaps": self.gaps,
            "summarizedStates": len(self.summarized),
            "lostAnnotations": sum(self.summarized),
            "lifeMatchesGame": self.life == self.final_life,
        }


def read_games(paths, db):
    """Log'daki durumlari matchId ve oyun numarasina gore oyunlara boler."""
    games, seat, current, summarized = [], None, None, False
    offered, changes = None, None
    for path in paths:
        lines = path.read_text(encoding="utf-8", errors="replace").split("\n")
        for index, line in enumerate(lines):
            # 50'den fazla nesne veya annotation iceren durumu oyun JSON yerine ozet olarak yazar.
            if line.startswith("[Message summarized"):
                summarized = True
            elif summarized and line.startswith(":: Annotation Count"):
                lost = int(line.rsplit("=", 1)[1])
                if current is not None:
                    current.summarized.append(lost)
                    if lost and current.last_ts:
                        text = f"UYARI: oyun bu durumu log'a yazmadi, {lost} olay eksik"
                        current.add(current.last_ts, "Lost", text, amount=lost)
            elif summarized and not line.startswith(":"):
                summarized = False
            # Oyunlar arasi deck: sunucu mevcut deck'i sorar, istemci yenisini gonderir (cok satirli JSON).
            if '"ClientMessageType_SubmitDeckResp"' in line and offered is not None:
                sent = read_block(lines, index).get("payload", {}).get("submitDeckResp", {}).get("deck", {})
                changes = deck_diff(offered, sent, db)
            if "greToClientEvent" not in line or "{" not in line:
                continue
            event = json.loads(line[line.index("{") :])
            ts = int(event["timestamp"])
            for message in event["greToClientEvent"]["greToClientMessages"]:
                if message.get("type") == "GREMessageType_ConnectResp":
                    seat = message["systemSeatIds"][0]
                if "submitDeckReq" in message:
                    offered = message["submitDeckReq"].get("deck", {})
                state = message.get("gameStateMessage")
                if not state:
                    continue
                info = state.get("gameInfo", {})
                key = (info.get("matchID"), info.get("gameNumber"))
                if key[0] and (current is None or key != (current.match_id, current.game_number)):
                    current = Game(key[0], key[1], seat, db)
                    current.deck_changes, offered, changes = changes, None, None
                    games.append(current)
                if current is not None:
                    current.feed(state, ts)
    return games


def read_block(lines, index):
    """Istemcinin cok satirli JSON mesajini, index satirini iceren bloktan okur."""
    start = index
    while start > 0 and not lines[start].startswith("{"):
        start -= 1
    for end in range(index + 1, min(len(lines), start + 5000)):
        if lines[end].startswith("}"):
            try:
                return json.loads("\n".join(lines[start : end + 1]))
            except json.JSONDecodeError:
                continue
    return {}


def deck_diff(old, new, db):
    """Iki deck arasindaki farki kart adiyla verir. Sideboard alani bossa log'da hic yazilmaz."""
    result = {}
    for part in ("deckCards", "sideboardCards"):
        before, after = Counter(old.get(part, [])), Counter(new.get(part, []))
        result[part] = {
            "in": {db.name(k) or str(k): v for k, v in (after - before).items()},
            "out": {db.name(k) or str(k): v for k, v in (before - after).items()},
        }
    return result


def render(game):
    summary = game.summary()
    lines = [
        f"Format: {summary['format']} | Oyun {summary['game']} | {summary['start']} | "
        f"{summary['turns']} tur | Kazanan: {summary['winner']} ({summary['endReason']}) | "
        f"Son canlar: {summary['finalLife']}",
        f"Baslayan: {summary['startingPlayer']} | Mac kazanani: {summary['matchWinner'] or '-'}",
        f"Acilis eli: {', '.join(game.opening_hand or [])}",
    ]
    current, previous, repeats = object(), None, 1

    def flush():
        if previous is not None:
            lines.append(previous + (f"  (x{repeats})" if repeats > 1 else ""))

    for event in game.events:
        targets = f"  HEDEF: {', '.join(event['targets'])}" if event["targets"] else ""
        minutes, seconds = divmod(event["seconds"], 60)
        mana = ", ".join(f"{{{m['color']}}} {m['source']}" for m in event["manaPaid"])
        mana = f"  MANA: {mana}" if mana and event["kind"] != "Mana" else ""
        line = f"{minutes:02d}:{seconds:02d} [{event['phase']:<12}] {event['text']}{targets}{mana}"
        if line == previous and event["turn"] == current:
            repeats += 1
            continue
        flush()
        previous, repeats = line, 1
        if event["turn"] != current:
            if isinstance(current, int) and current in game.hands:
                lines.append(f"      El: {', '.join(game.hands[current])}")
            current = event["turn"]
            lines.append(f"\n=== TUR {current} ({event['activePlayer']}) ===")
    flush()
    return "\n".join(lines)


def read_formats():
    for path in data.log_files():
        lines = path.read_text(encoding="utf-8", errors="replace").split("\n")
        for index, line in enumerate(lines[:-1]):
            if "<== GetFormats" in line and "{" in lines[index + 1]:
                body = lines[index + 1]
                return json.loads(body[body.index("{") :])["Formats"]
    raise data.MtgaLogError("Log'da GetFormats yok. Oyunu acip ana menuyu bekle.")


def describe_format(item, db):
    main, side, commander = (item.get(k) or {} for k in ("mainDeckQuota", "sideBoardQuota", "commandZoneQuota"))
    limit = {SINGLETON: 1, NO_COPY_LIMIT: None}.get(item.get("CardCountRestrictionInternal"), 4)
    quotas = item.get("individualCardQuotas") or {}
    return {
        "name": item["name"],
        "mainDeck": {"min": main.get("min"), "max": main.get("max")},
        "sideboardMax": side.get("max"),
        "commander": commander.get("max", 0),
        "copyLimit": limit,
        "rebalancedCards": bool(item.get("useRebalancedCards")),
        "sets": item.get("legalSets", []),
        "banned": sorted(db.text(i) or str(i) for i in item.get("bannedTitleIds", [])),
        "suspended": sorted(db.text(i) or str(i) for i in item.get("suspendedTitleIds", [])),
        "cardQuotas": {db.text(int(k)) or k: v for k, v in quotas.items()},
    }


def emit(text, out):
    if out:
        Path(out).write_text(text, encoding="utf-8")
        print(f"Yazildi: {out}")
    else:
        print(text)


def main():
    sys.stdout.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--game-dir")
    parser.add_argument("--log", help="Player.log yerine baska bir log dosyasi")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("games")
    p_match = sub.add_parser("match")
    p_match.add_argument("--index", type=int, default=-1)
    p_match.add_argument("--json", action="store_true")
    p_match.add_argument("--out")
    p_formats = sub.add_parser("formats")
    p_formats.add_argument("names", nargs="*", default=["Standard", "Historic", "Explorer", "Timeless", "Brawl", "HistoricBrawl"])
    p_formats.add_argument("--out")
    args = parser.parse_args()

    db = data.CardDb(data.find_game_dir(args.game_dir))
    if args.command == "formats":
        formats = {item["name"]: item for item in read_formats()}
        missing = [n for n in args.names if n not in formats]
        if missing:
            sys.exit(f"Format yok: {missing}")
        emit(json.dumps([describe_format(formats[n], db) for n in args.names], ensure_ascii=False, indent=1), args.out)
        return

    paths = [Path(args.log)] if args.log else list(reversed(data.log_files()))
    games = read_games(paths, db)
    if not games:
        sys.exit("Log'da oyun yok. Log en fazla iki oturumu saklar.")
    if args.command == "games":
        for index, game in enumerate(games):
            print(index, json.dumps(game.summary(), ensure_ascii=False))
        return
    if not -len(games) <= args.index < len(games):
        sys.exit(f"Gecersiz oyun numarasi; {len(games)} oyun var.")
    game = games[args.index]
    if args.json:
        result = {**game.summary(), "openingHand": game.opening_hand, "handsByTurn": game.hands, "events": game.events}
        emit(json.dumps(result, ensure_ascii=False, indent=1), args.out)
    else:
        emit(render(game), args.out)
    hidden = Counter(e["kind"] for e in game.events if e.get("card") == HIDDEN)
    if hidden:
        print(f"Gizli kalan olaylar: {dict(hidden)}", file=sys.stderr)


if __name__ == "__main__":
    main()
