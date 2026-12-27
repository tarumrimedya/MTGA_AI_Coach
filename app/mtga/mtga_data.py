"""MTG Arena verilerini kullanicinin kendi bilgisayarindan okur. Her sey salt okunurdur.

Komutlar:
  paths                  Oyun, log ve veritabani yollarini bulur
  decks [--names]        Log'daki deck'leri ve wildcard'lari listeler
  card GRPID [...]       Kart ozelliklerini oyunun veritabanindan okur
  collection [--out F]   Koleksiyonu AetherHub onbelleginden okur
  art GRPID --out DIR    Kart cizimini oyun paketinden cikarir (UnityPy gerekir)
  scryfall GRPID         Tam kart resmi adresi ve format yasalligi

Oyun baska bir yerdeyse: --game-dir "X:\\yol\\MTGA" ya da MTGA_DIR ortam degiskeni.
"""
import argparse
import glob
import json
import os
import re
import sqlite3
import struct
import sys
import urllib.error
import urllib.request
from collections import Counter
from datetime import datetime
from pathlib import Path

LOG_DIR = Path(os.path.expandvars(r"%USERPROFILE%\AppData\LocalLow\Wizards Of The Coast\MTGA"))
COMMON_GAME_DIRS = [
    r"C:\Program Files\Wizards of the Coast\MTGA",
    r"C:\Program Files (x86)\Wizards of the Coast\MTGA",
    r"C:\Program Files (x86)\Steam\steamapps\common\MTGA",
    r"C:\Program Files\Epic Games\MagicTheGathering",
]
AETHERHUB_ID = "jjflbkenlobfdboanjlpemgjhjgagipdfpkjmdhm"
IDB_DIR = Path(
    os.path.expandvars(r"%LOCALAPPDATA%\Overwolf\CefBrowserCache\Default\IndexedDB")
) / f"overwolf-extension_{AETHERHUB_ID}_0.indexeddb.leveldb"
COLLECTION_KEY = "MTGAPlayerCollection".encode("utf-16-be")
RARITY = {1: "land", 2: "common", 3: "uncommon", 4: "rare", 5: "mythic"}
LOG_BLOCK = 32768
USER_AGENT = "mtga-deck-helper/0.2"
ALLOWED_LANGS = {"enUS", "deDE", "frFR", "itIT", "esES", "ptBR", "jaJP", "koKR", "ruRU", "zhCN", "zhTW"}


class MtgaError(RuntimeError):
    """MTGA veri okuma hatalari icin temel istisna (Uvicorn'u oldurmez)."""


class MtgaNotFoundError(MtgaError, FileNotFoundError):
    pass


class MtgaLogError(MtgaError):
    pass


class CollectionNotFoundError(MtgaError):
    pass


# --- Yollar -----------------------------------------------------------------

def log_files():
    return [p for p in (LOG_DIR / "Player.log", LOG_DIR / "Player-prev.log") if p.exists()]


def _extra_game_dirs_from_windows():
    """Windows Uninstall kayıt defteri ve Steam libraryfolders.vdf icinden ozel MTGA yollarini bulur."""
    found = []
    if sys.platform != "win32":
        return found
    try:
        import winreg

        for hive in (winreg.HKEY_LOCAL_MACHINE, winreg.HKEY_CURRENT_USER):
            for sub in (
                r"SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall",
                r"SOFTWARE\WOW6432Node\Microsoft\Windows\CurrentVersion\Uninstall",
            ):
                try:
                    with winreg.OpenKey(hive, sub) as key:
                        count = winreg.QueryInfoKey(key)[0]
                        for i in range(count):
                            try:
                                sk_name = winreg.EnumKey(key, i)
                                with winreg.OpenKey(key, sk_name) as sk:
                                    name, _ = winreg.QueryValueEx(sk, "DisplayName")
                                    if name and "mtg arena" in str(name).lower():
                                        try:
                                            loc, _ = winreg.QueryValueEx(sk, "InstallLocation")
                                            if loc:
                                                found.append(str(loc).strip('"'))
                                        except OSError:
                                            pass
                            except OSError:
                                continue
                except OSError:
                    continue
    except Exception:
        pass

    steam_roots = []
    if sys.platform == "win32":
        try:
            import winreg

            for hive, sub, val in (
                (winreg.HKEY_CURRENT_USER, r"Software\Valve\Steam", "SteamPath"),
                (winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\WOW6432Node\Valve\Steam", "InstallPath"),
                (winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\Valve\Steam", "InstallPath"),
            ):
                try:
                    with winreg.OpenKey(hive, sub) as key:
                        sval, _ = winreg.QueryValueEx(key, val)
                        if sval:
                            steam_roots.append(Path(str(sval).strip('"')))
                except OSError:
                    continue
        except Exception:
            pass

    steam_vdfs = []
    seen_vdfs = set()
    for sroot in steam_roots:
        found.append(str(sroot / "steamapps" / "common" / "MTGA"))
        vdf = sroot / "steamapps" / "libraryfolders.vdf"
        key_v = str(vdf).lower()
        if key_v not in seen_vdfs:
            seen_vdfs.add(key_v)
            steam_vdfs.append(vdf)

    for vdf in (
        Path(r"C:\Program Files (x86)\Steam\steamapps\libraryfolders.vdf"),
        Path(r"C:\Program Files\Steam\steamapps\libraryfolders.vdf"),
    ):
        key_v = str(vdf).lower()
        if key_v not in seen_vdfs:
            seen_vdfs.add(key_v)
            steam_vdfs.append(vdf)

    path_re = re.compile(r'"path"\s+"([^"]+)"', re.IGNORECASE)
    for vdf in steam_vdfs:
        if not vdf.exists():
            continue
        try:
            text = vdf.read_text(encoding="utf-8", errors="replace")
            for m in path_re.finditer(text):
                lib = m.group(1).replace("\\\\", "\\")
                found.append(str(Path(lib) / "steamapps" / "common" / "MTGA"))
        except OSError:
            continue
    return found


def find_game_dir(override=None):
    """Oyun klasorunu bulur: parametre, ortam degiskeni, log icindeki yol, yaygin yerler, Registry/Steam."""
    if override and not (Path(override) / "MTGA_Data" / "Downloads" / "Raw").is_dir():
        raise MtgaNotFoundError(f"Verilen klasorde oyun yok: {override}")
    candidates = [override, os.environ.get("MTGA_DIR")]
    pattern = re.compile(r"[A-Za-z]:[/\\][^\"'\r\n<>|*?]*?MTGA_Data")
    for log in log_files():
        try:
            with open(log, encoding="utf-8", errors="replace") as handle:
                for _, line in zip(range(3000), handle):
                    hit = pattern.search(line)
                    if hit:
                        candidates.append(hit.group(0)[: -len("MTGA_Data")])
                        break
        except OSError:
            continue
    candidates += COMMON_GAME_DIRS
    candidates += _extra_game_dirs_from_windows()
    for candidate in candidates:
        if candidate and (Path(candidate) / "MTGA_Data" / "Downloads" / "Raw").is_dir():
            return Path(candidate)
    raise MtgaNotFoundError("MTG Arena oyun klasoru bulunamadi. Ayarlar'dan klasoru sec.")


def _overwolf_roots_from_windows():
    """Windows kayit defterinden olasi ozel Overwolf kurulum/veri koklerini dondurur."""
    roots = []
    if sys.platform != "win32":
        return roots
    try:
        import winreg

        for hive, sub in (
            (winreg.HKEY_CURRENT_USER, r"Software\Overwolf"),
            (winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\WOW6432Node\Overwolf"),
            (winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\Overwolf"),
        ):
            try:
                with winreg.OpenKey(hive, sub) as key:
                    for val_name in ("InstallLocation", "DataFolder", "UserDataFolder", "CacheFolder"):
                        try:
                            v, _ = winreg.QueryValueEx(key, val_name)
                            if v:
                                roots.append(Path(str(v).strip('"')))
                        except OSError:
                            continue
            except OSError:
                continue

        for hive in (winreg.HKEY_LOCAL_MACHINE, winreg.HKEY_CURRENT_USER):
            for sub in (
                r"SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall",
                r"SOFTWARE\WOW6432Node\Microsoft\Windows\CurrentVersion\Uninstall",
            ):
                try:
                    with winreg.OpenKey(hive, sub) as key:
                        count = winreg.QueryInfoKey(key)[0]
                        for i in range(count):
                            try:
                                sk_name = winreg.EnumKey(key, i)
                                with winreg.OpenKey(key, sk_name) as sk:
                                    name, _ = winreg.QueryValueEx(sk, "DisplayName")
                                    if name and "overwolf" in str(name).lower():
                                        try:
                                            loc, _ = winreg.QueryValueEx(sk, "InstallLocation")
                                            if loc:
                                                roots.append(Path(str(loc).strip('"')))
                                        except OSError:
                                            pass
                            except OSError:
                                continue
                except OSError:
                    continue
    except Exception:
        pass
    return roots


def find_overwolf_idb_dirs(overwolf_override=None):
    """AetherHub MTGA Assistant IndexedDB leveldb klasorlerini dinamik bulur (tum CEF profilleri dahil)."""
    target_name = f"overwolf-extension_{AETHERHUB_ID}_0.indexeddb.leveldb"
    target_glob = f"overwolf-extension_{AETHERHUB_ID}_*.indexeddb.leveldb"
    candidates = []

    def _add_if_dir(p):
        try:
            pp = Path(p)
            if pp.is_dir():
                candidates.append(pp)
        except OSError:
            pass

    def _scan_root_shallow(root):
        try:
            rp = Path(root)
            if not rp.is_dir():
                return
        except OSError:
            return
        if rp.name.lower() == target_name.lower() or (
            rp.name.lower().startswith(f"overwolf-extension_{AETHERHUB_ID}_") and rp.name.lower().endswith(".leveldb")
        ):
            _add_if_dir(rp)
            return
        # Kullanici dogrudan leveldb klasorunu secmis olabilir
        try:
            if any(rp.glob("*.log")) or any(rp.glob("*.ldb")):
                if "overwolf-extension" in rp.name.lower() or rp.name.lower().endswith(".leveldb"):
                    _add_if_dir(rp)
                    return
        except OSError:
            pass
        # Sinirli derinlikli bilinen alt yollar (asla tum surucude rglob yapma)
        for rel in (
            target_name,
            Path("IndexedDB") / target_name,
            Path("Default") / "IndexedDB" / target_name,
            Path("CefBrowserCache") / "Default" / "IndexedDB" / target_name,
        ):
            _add_if_dir(rp / rel)
        for pat in (
            f"IndexedDB/{target_glob}",
            f"*/IndexedDB/{target_glob}",
            f"CefBrowserCache/*/IndexedDB/{target_glob}",
        ):
            try:
                for hit in rp.glob(pat):
                    _add_if_dir(hit)
            except OSError:
                continue

    ov = overwolf_override or os.environ.get("OVERWOLF_DIR")
    if ov:
        _scan_root_shallow(ov)

    # Varsayilan %LOCALAPPDATA%\Overwolf\CefBrowserCache\*\IndexedDB\...
    local_app = os.environ.get("LOCALAPPDATA")
    if local_app:
        _scan_root_shallow(Path(local_app) / "Overwolf")
        _add_if_dir(IDB_DIR)

    # Windows Registry Overwolf kokleri
    for root in _overwolf_roots_from_windows():
        _scan_root_shallow(root)

    # Tekillestir ve *.log iceren en guncel klasoru basa al
    unique = {}
    for p in candidates:
        try:
            key = str(p.resolve()).lower()
        except OSError:
            key = str(p).lower()
        if key not in unique:
            unique[key] = p

    def _sort_key(p):
        try:
            logs = list(p.glob("*.log"))
            if logs:
                return (1, max(f.stat().st_mtime for f in logs))
            return (0, p.stat().st_mtime)
        except OSError:
            return (0, 0.0)

    return sorted(unique.values(), key=_sort_key, reverse=True)


def inspect_mtga_status(override=None, overwolf_override=None):
    """Ilk acilis / Kurulum Rehberi icin MTGA, Detailed Logs ve AetherHub durumunu kontrol eder."""
    game_dir = None
    try:
        game_dir = str(find_game_dir(override))
    except MtgaError:
        game_dir = None

    logs = log_files()
    detailed_enabled = None
    player_log = LOG_DIR / "Player.log"
    if player_log.exists():
        try:
            with open(player_log, encoding="utf-8", errors="replace") as fh:
                for _, line in zip(range(150), fh):
                    low = line.lower()
                    if "detailed logs: enabled" in low:
                        detailed_enabled = True
                        break
                    if "detailed logs: disabled" in low:
                        detailed_enabled = False
                        break
        except OSError:
            pass

    matched_idb = find_overwolf_idb_dirs(overwolf_override)
    aetherhub_found = False
    for d in matched_idb:
        try:
            if any(d.glob("*.log")):
                aetherhub_found = True
                break
        except OSError:
            continue

    return {
        "game_dir": game_dir,
        "game_dir_found": bool(game_dir),
        "log_found": bool(logs),
        "detailed_logs_enabled": detailed_enabled,
        "aetherhub_found": aetherhub_found,
        "overwolf_idb_dir": str(matched_idb[0]) if matched_idb else None,
    }


def downloads(game_dir):
    return game_dir / "MTGA_Data" / "Downloads"


def card_db_path(game_dir):
    hits = glob.glob(str(downloads(game_dir) / "Raw" / "Raw_CardDatabase_*.mtga"))
    if not hits:
        raise MtgaNotFoundError("Raw_CardDatabase bulunamadi; oyun guncellemesi bitmemis olabilir.")
    return max(hits, key=os.path.getmtime)


def unity_version(game_dir):
    """Paket basliklarinda surum yok; UnityPy'ye oyunun surumu elle verilir."""
    version = re.compile(r"\d{4}\.\d+\.\d+[a-z]\d+")
    for log in log_files():
        with open(log, encoding="utf-8", errors="replace") as handle:
            for _, line in zip(range(300), handle):
                if "engine version" in line.lower():
                    hit = version.search(line)
                    if hit:
                        return hit.group(0)
    manager = game_dir / "MTGA_Data" / "globalgamemanagers"
    if manager.exists():
        with open(manager, "rb") as handle:
            hit = version.search(handle.read(512).decode("latin-1"))
        if hit:
            return hit.group(0)
    raise MtgaError("Unity surumu bulunamadi.")


# --- Kart veritabani --------------------------------------------------------

class CardDb:
    def __init__(self, game_dir, lang="enUS"):
        if lang not in ALLOWED_LANGS:
            raise ValueError(f"Desteklenmeyen dil kodu: {lang}")
        uri = Path(card_db_path(game_dir)).as_uri() + "?mode=ro"
        self.conn = sqlite3.connect(uri, uri=True)
        self.conn.row_factory = sqlite3.Row
        self.table = f"Localizations_{lang}"

    def text(self, loc_id):
        row = self.conn.execute(
            f"select Loc from {self.table} where LocId = ? order by Formatted limit 1", (loc_id,)
        ).fetchone()
        return row[0] if row else None

    def name(self, grp_id):
        row = self.conn.execute("select TitleId from Cards where GrpId = ?", (grp_id,)).fetchone()
        return self.text(row[0]) if row else None

    def enum(self, kind, value):
        row = self.conn.execute(
            "select LocId from Enums where Type = ? and Value = ?", (kind, value)
        ).fetchone()
        return self.text(row[0]) if row else None

    def art_id(self, grp_id):
        row = self.conn.execute("select ArtId from Cards where GrpId = ?", (grp_id,)).fetchone()
        return row[0] if row else None

    def card(self, grp_id):
        row = self.conn.execute("select * from Cards where GrpId = ?", (grp_id,)).fetchone()
        if row is None:
            return None
        name = self.text(row["TitleId"])
        abilities = []
        for part in (row["AbilityIds"] or "").split(","):
            if part:
                ability = self.conn.execute(
                    "select TextId from Abilities where Id = ?", (part.split(":")[0],)
                ).fetchone()
                if ability:
                    text = (self.text(ability[0]) or "").replace("CARDNAME", name)
                    abilities.append(re.sub(r"\{(o[^{}]+)\}", lambda m: mana_cost(m.group(1)), text))
        colors = [self.enum("CardColor", int(c)) for c in (row["Colors"] or "").split(",") if c]
        return {
            "grpId": grp_id,
            "name": name,
            "manaCost": mana_cost(row["OldSchoolManaText"]),
            "type": self.text(row["TypeTextId"]),
            "subtype": self.text(row["SubtypeTextId"]),
            "power": row["Power"],
            "toughness": row["Toughness"],
            "colors": colors,
            "rarity": RARITY.get(row["Rarity"], row["Rarity"]),
            "set": row["ExpansionCode"],
            "collectorNumber": row["CollectorNumber"],
            "artId": row["ArtId"],
            "isToken": bool(row["IsToken"]),
            "isRebalanced": bool(row["IsRebalanced"]),
            "isDigitalOnly": bool(row["IsDigitalOnly"]),
            "abilities": abilities,
        }


def mana_cost(raw):
    """Oyunun `o1oG` bicimini `{1}{G}` bicimine cevirir."""
    if not raw:
        return ""
    return "".join("{" + s.strip("()") + "}" for s in re.findall(r"o(\([^)]*\)|[^o]+)", raw))


# --- Player.log -------------------------------------------------------------

def start_hook():
    """Deck iceren son StartHook yanitini dondurur.

    Ayni oturumda birden fazla StartHook olabilir ve sonrakilerde deck listesi
    bulunmayabilir; bu yuzden `DecksInternal` iceren yanit aranir.
    """
    for log in log_files():
        lines = log.read_text(encoding="utf-8", errors="replace").split("\n")
        for index in range(len(lines) - 2, -1, -1):
            if "<== StartHook" in lines[index]:
                body = lines[index + 1]
                if "{" in body:
                    data = json.loads(body[body.index("{") :])
                    if "DecksInternal" in data:
                        return data
    raise MtgaLogError("Log'da deck yok. Detailed Logs acik mi? Oyunu acip ana menuyu bekle.")


def decks(game_dir, with_names):
    hook = start_hook()
    inventory = hook.get("InventoryInfo", {})
    db = CardDb(game_dir) if with_names else None
    try:
        result = []
        for summary in hook.get("DeckSummaries", []):
            attrs = {a["name"]: a["value"] for a in summary.get("Attributes", [])}
            deck = hook["DecksInternal"].get(summary["DeckIdInternal"], {})
            entry = {
                "name": summary["Name"],
                "format": attrs.get("Format"),
                "lastPlayed": attrs.get("LastPlayed", "").strip('"'),
            }
            for zone in ("MainDeck", "Sideboard", "CommandZone", "Companions"):
                cards = deck.get(zone, [])
                if cards:
                    entry[zone] = [
                        {
                            "grpId": c["cardId"],
                            "quantity": c["quantity"],
                            **({"name": db.name(c["cardId"])} if db else {}),
                        }
                        for c in cards
                    ]
            result.append(entry)
        wildcards = {k: v for k, v in inventory.items() if k.startswith("WildCard")}
        return {"wildcards": wildcards, "gold": inventory.get("Gold"), "gems": inventory.get("Gems"), "decks": result}
    finally:
        if db is not None:
            db.conn.close()


# --- Koleksiyon (AetherHub IndexedDB) ---------------------------------------

def read_varint(buf, pos):
    result = shift = 0
    while True:
        byte = buf[pos]
        pos += 1
        result |= (byte & 0x7F) << shift
        if not byte & 0x80:
            return result, pos
        shift += 7


def leveldb_records(data):
    """LevelDB .log dosyasindaki 32 KB bloklara bolunmus kayitlari birlestirir."""
    pending = bytearray()
    pos = 0
    while pos + 7 <= len(data):
        left = LOG_BLOCK - pos % LOG_BLOCK
        if left < 7:
            pos += left
            continue
        length, kind = struct.unpack_from("<HB", data, pos + 4)
        if kind == 0 and length == 0:
            pos += left
            continue
        chunk = data[pos + 7 : pos + 7 + length]
        pos += 7 + length
        if kind == 1:
            yield bytes(chunk)
        elif kind == 2:
            pending = bytearray(chunk)
        elif kind == 3:
            pending += chunk
        elif kind == 4:
            pending += chunk
            yield bytes(pending)
            pending = bytearray()


def batch_entries(record):
    seq, count = struct.unpack_from("<QI", record, 0)
    pos = 12
    for offset in range(count):
        kind = record[pos]
        pos += 1
        size, pos = read_varint(record, pos)
        key = record[pos : pos + size]
        pos += size
        value = b""
        if kind == 1:
            size, pos = read_varint(record, pos)
            value = record[pos : pos + size]
            pos += size
        yield seq + offset, kind, key, value


def read_v8_number(buf, pos):
    tag = buf[pos]
    pos += 1
    if tag == 0x49:
        raw, pos = read_varint(buf, pos)
        return (raw >> 1) ^ -(raw & 1), pos
    if tag == 0x55:
        return read_varint(buf, pos)
    if tag == 0x4E:
        return struct.unpack_from("<d", buf, pos)[0], pos + 8
    raise ValueError(f"Beklenmeyen V8 etiketi: {tag:#x}")


def parse_v8_sparse_array(value):
    start = value.find(b"\xff\x0f")
    if start < 0 or value[start + 2] != 0x61:
        raise ValueError("Kayit seyrek dizi degil; sikistirilmis ya da format degismis olabilir")
    _, pos = read_varint(value, start + 3)
    cards = {}
    while value[pos] != 0x40:
        key, pos = read_v8_number(value, pos)
        quantity, pos = read_v8_number(value, pos)
        cards[int(key)] = int(quantity)
    declared, _ = read_varint(value, pos + 1)
    if declared != len(cards):
        raise ValueError(f"Eksik okuma: {declared} kayit bildirilmis, {len(cards)} okundu")
    return cards


def load_collection(overwolf_override=None):
    idb_dirs = find_overwolf_idb_dirs(overwolf_override)
    logs = []
    for d in idb_dirs:
        try:
            d_logs = sorted(d.glob("*.log"))
            if d_logs:
                logs.extend(d_logs)
        except OSError:
            continue
    if not logs:
        raise CollectionNotFoundError("AetherHub MTGA Assistant verisi yok. Tam koleksiyon icin Overwolf + MTGA Assistant gerekir.")
    latest = None
    for path in logs:
        try:
            raw = path.read_bytes()
        except OSError:
            continue
        for record in leveldb_records(raw):
            if COLLECTION_KEY not in record:
                continue
            for seq, kind, key, value in batch_entries(record):
                # Ayni anahtarin dizin kayitlari kisadir; yalnizca veri kayitlari V8 basligi tasir.
                is_data = kind == 1 and (b"\xff\x0f" in value or b"\xff\x11" in value)
                if key.endswith(COLLECTION_KEY) and is_data and (latest is None or seq > latest[0]):
                    latest = (seq, value, path.stat().st_mtime)
    if latest is None:
        raise CollectionNotFoundError("Koleksiyon kaydi yok. AetherHub MTGA Assistant acikken oyunu baslatip tekrar dene.")
    return parse_v8_sparse_array(latest[1]), latest[2]


def collection(game_dir, overwolf_override=None):
    cards, written = load_collection(overwolf_override=overwolf_override)
    db = CardDb(game_dir)
    try:
        rows = []
        for grp_id, quantity in sorted(cards.items()):
            hit = db.conn.execute(
                "select TitleId, ExpansionCode, Rarity from Cards where GrpId = ?", (grp_id,)
            ).fetchone()
            rows.append(
                {
                    "grpId": grp_id,
                    "name": db.text(hit["TitleId"]) if hit else None,
                    "set": hit["ExpansionCode"] if hit else None,
                    "rarity": RARITY.get(hit["Rarity"], hit["Rarity"]) if hit else None,
                    "quantity": quantity,
                }
            )
        return {
            "source": "AetherHub IndexedDB",
            "cacheFileTime": datetime.fromtimestamp(written).isoformat(),
            "cards": rows,
        }
    finally:
        db.conn.close()


# --- Resimler ---------------------------------------------------------------

def extract_art(game_dir, grp_id, out_dir):
    """Cerceve ve metin icermeyen cizimi 512x256 PNG olarak cikarir."""
    try:
        import UnityPy
        import UnityPy.config
    except ImportError:
        sys.exit("UnityPy kurulu degil: py -m pip install UnityPy pillow")
    art_id = CardDb(game_dir).art_id(grp_id)
    if art_id is None:
        sys.exit(f"Kart bulunamadi: {grp_id}")
    hits = glob.glob(str(downloads(game_dir) / "AssetBundle" / f"{art_id:06d}_CardArt_*"))
    if not hits:
        sys.exit(f"Cizim paketi yok: ArtId {art_id}")
    UnityPy.config.FALLBACK_UNITY_VERSION = unity_version(game_dir)
    with open(hits[0], "rb") as handle:
        env = UnityPy.load(handle.read())
    os.makedirs(out_dir, exist_ok=True)
    for obj in env.objects:
        if obj.type.name == "Texture2D":
            texture = obj.read()
            if texture.m_Name.endswith("_AIF"):
                target = Path(out_dir) / f"{grp_id}.png"
                texture.image.save(target)
                return str(target)
    sys.exit(f"Pakette cizim yok: {hits[0]}")


def scryfall(grp_id):
    """Scryfall kaydini dondurur. Bulunamazsa None; toplu sorgu arena_id kabul etmez."""
    request = urllib.request.Request(
        f"https://api.scryfall.com/cards/arena/{grp_id}",
        headers={"User-Agent": USER_AGENT, "Accept": "application/json"},
    )
    try:
        with urllib.request.urlopen(request) as response:
            data = json.load(response)
    except urllib.error.HTTPError as error:
        if error.code == 404:
            return None
        raise
    faces = data.get("card_faces") or []
    images = data.get("image_uris") or (faces[0].get("image_uris") if faces else {}) or {}
    return {
        "name": data.get("name"),
        "image": images.get("normal"),
        "legalities": data.get("legalities"),
    }


# --- Komut satiri -----------------------------------------------------------

def emit(value, out=None):
    text = json.dumps(value, ensure_ascii=False, indent=1)
    if out:
        Path(out).write_text(text, encoding="utf-8")
    else:
        print(text)


def main():
    sys.stdout.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--game-dir")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("paths")
    p_decks = sub.add_parser("decks")
    p_decks.add_argument("--names", action="store_true")
    p_decks.add_argument("--out")
    p_card = sub.add_parser("card")
    p_card.add_argument("grp_ids", type=int, nargs="+")
    p_card.add_argument("--lang", default="enUS")
    p_collection = sub.add_parser("collection")
    p_collection.add_argument("--out")
    p_art = sub.add_parser("art")
    p_art.add_argument("grp_id", type=int)
    p_art.add_argument("--out", required=True)
    p_scryfall = sub.add_parser("scryfall")
    p_scryfall.add_argument("grp_id", type=int)
    args = parser.parse_args()

    if args.command == "scryfall":
        emit(scryfall(args.grp_id))
        return
    game_dir = find_game_dir(args.game_dir)
    if args.command == "paths":
        emit(
            {
                "gameDir": str(game_dir),
                "logs": [str(p) for p in log_files()],
                "cardDb": card_db_path(game_dir),
                "unityVersion": unity_version(game_dir),
                "aetherHubCache": IDB_DIR.is_dir(),
            }
        )
    elif args.command == "decks":
        emit(decks(game_dir, args.names), args.out)
    elif args.command == "card":
        db = CardDb(game_dir, args.lang)
        emit([db.card(g) for g in args.grp_ids])
    elif args.command == "collection":
        data = collection(game_dir)
        emit(data, args.out)
        if args.out:
            rows = data["cards"]
            print(f"{len(rows)} baski, {sum(r['quantity'] for r in rows)} kart -> {args.out}")
            print("Nadirlik:", dict(Counter(r["rarity"] for r in rows)))
    elif args.command == "art":
        print(extract_art(game_dir, args.grp_id, args.out))


if __name__ == "__main__":
    main()
