"""Gemini API tabanli MTG Arena kocluk motoru (Interactions API)."""
import concurrent.futures
import json
import os
import re
import time
from typing import Any

from google import genai
from google.genai import types

from app import db, security

DEFAULT_MODEL = "gemini-3.5-flash-lite"
DEFAULT_MATCH_MODEL = "gemini-3.5-flash-lite"
DEFAULT_STRATEGY_MODEL = "gemini-3.5-flash-lite"
AVAILABLE_MODELS = [
    {"id": "gemini-3.5-flash-lite", "label": "Gemini 3.5 Flash-Lite (Önerilen Free API — Kesintisiz, Stratejide High Düşünme)"},
    {"id": "gemini-4-helium", "label": "Gemini 4 Helium (Yeni Genel Amaçlı — Hızlı & Dengeli)"},
    {"id": "gemini-3.8-flash", "label": "Gemini 3.8 Flash (Yüksek Kalite Flash)"},
    {"id": "gemini-4-hydrogen", "label": "Gemini 4 Hydrogen (Önceki Genel Amaçlı)"},
    {"id": "gemini-4-neon", "label": "Gemini 4 Neon (En Yüksek Zeka + Hız — Dar Free Kota)"},
]

SYSTEM_INSTRUCTION = (
    "Sen uzman bir Magic: The Gathering (MTG Arena) kocu ve analistisin. "
    "Gorevin, kullanicinin gercek Player.log verisinden cikarilmis mac kaydini inceleyip "
    "somut, durust, net ve uygulanabilir Turkce geri bildirim vermektir.\n"
    "Kurallar:\n"
    "1. Sadece verilen mac verisine ve kart metinlerine dayan. Rakibin gizli kartlarini asla tahmin etme.\n"
    "2. Kart yeteneklerini (Warp, Blight, Instant zamanlamasi, mana degeri 0 olan creature land'ler vb.) "
    "asagida verilen 'Kart Referansi' bolumundeki gercek metinlere gore degerlendir.\n"
    "3. Sans faktorunu (mana flood / mana screw / rakip topdeck) oyuncunun kontrolundeki karar hatalarindan net ayir.\n"
    "4. Kisa, vurucu ve somut yaz; tur numaralarini ve kart adlarini acikca belirt.\n"
    "5. Pes edilen (Concede) oyunlarda son canlar pozitif kalabilir; bunu normal hasar gibi yorumlama.\n"
    "6. MTG Blok & Tapped Kurali (KRITIK): Bir yaratik kendi turunda saldirdiysa ve uzerinde acikca Vigilance "
    "yoksa (kendi kart metninde veya uzerindeki Aura/efektlerde), rakibin hemen sonraki turunda YATIK (tapped) "
    "durumdadir ve ASLA blok yapamaz. Bir yaratikla blok onermeden once bir onceki tur saldirip saldirmadigini "
    "mutlaka kontrol et. Ayrica yalnizca Flying veya Reach sahibi yaratiklar ucan yaratiklari bloklayabilir; "
    "'can't block' ozelligi olan yaratiklar blok yapamaz.\n"
    "7. Coklu mac ozetlerinde maclara keyfi 'Mac 1, Mac 2' gibi numaralar yerine baslikta verilen tarih/saat "
    "veya '#ID' etiketiyle (or. 'YYYY-AA-GG SS:DD (#ID)') atifta bulun. "
    "Asla metinde gecmeyen bir tarih veya mac #ID uydurma; yalnizca baslikta verilen gercek tarih ve #ID'yi kullan.\n"
    "8. Kart Metni, Hedef, Zamanlama ve Kazanan Hamle Dogrulamasi (KRITIK): Bir kartin hedefleyemeyecegi bir seyi "
    "hedeflemesini ASLA onerme ('each opponent' yaratik vuramaz, 'mana value 2 or less' 3+ MV hedefleyemez, "
    "'destroy target permanent' stack'teki buyuyu counter'layamaz, 'Sorcery' rakip turunda oynanamaz). "
    "Alt tipleri ve ozel anahtar kelimeleri (Changeling = Demon dahil tum yaratik tipleri, iki yuzlu/Room kartlarin "
    "her iki yuzu vb.) mutlaka 'Kart Referansi' metninden kontrol et. Oyunu o tur veya hemen ardindan kazandiran "
    "(lethal hasar / rakip pes) hamleyi asla hata diye elestirme."
)

MATCH_ANALYSIS_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "verdict": {
            "type": "string",
            "description": "Macin neden kazanildigini veya kaybedildigini ozetleyen 1-2 cumlelik net hüküm.",
        },
        "main_reasons": {
            "type": "array",
            "description": "En onemli 2 ila 4 sebep (sans/mana ve oynanis dengeli sekilde).",
            "items": {
                "type": "object",
                "properties": {
                    "title": {"type": "string"},
                    "detail": {"type": "string"},
                    "impact": {"type": "string", "enum": ["yuksek", "orta", "dusuk"]},
                },
                "required": ["title", "detail", "impact"],
            },
        },
        "critical_moments": {
            "type": "array",
            "description": "Oyuncunun farkli karar verebilecegi en kritik 1 ila 3 tur/an.",
            "items": {
                "type": "object",
                "properties": {
                    "turn": {"type": "integer"},
                    "what_happened": {"type": "string"},
                    "better_play": {"type": "string"},
                },
                "required": ["turn", "what_happened", "better_play"],
            },
        },
        "single_takeaway": {
            "type": "string",
            "description": "Bir sonraki maca tasinacak tek, net ve akilda kalici aliskanlik onerisi.",
        },
        "deck_note": {
            "type": "string",
            "description": "Bu maca dayanarak deste egrisi, toprak sayisi veya eksik cevaplar hakkinda kisa bir gozlem.",
        },
    },
    "required": ["verdict", "main_reasons", "critical_moments", "single_takeaway", "deck_note"],
}

CROSS_INSIGHT_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "one_recommendation": {
            "type": "string",
            "description": "Incelenen tum maclari birlestiren TEK, net ve en yuksek etkili kocluk onerisi.",
        },
        "why_it_matters": {
            "type": "string",
            "description": "Bu tek onerinin incelenen maclarda somut olarak nasil fark yaratacagi (2-3 cumle).",
        },
        "recurring_patterns": {
            "type": "array",
            "description": "Birden fazla macta tekrarlayan 2-3 kalip (karar veya mana/deste).",
            "items": {
                "type": "object",
                "properties": {
                    "pattern": {"type": "string"},
                    "evidence": {"type": "string"},
                },
                "required": ["pattern", "evidence"],
            },
        },
        "deck_signal": {
            "type": "string",
            "description": "Bu maclardan cikan deste/kart degisikligi sinyali (2-3 cumle).",
        },
        "version_evaluation": {
            "type": ["object", "null"],
            "description": "Ailede 2+ surum varsa yapilan kart degisikliklerinin gercek etkisinin A/B degerlendirmesi; tek surumde null.",
            "properties": {
                "headline": {"type": "string"},
                "verdict": {"type": "string", "enum": ["koru", "test_devam", "geri_al", "karma"]},
                "confidence": {"type": "string", "enum": ["erken", "orta", "guclu"]},
                "worked": {"type": "array", "items": {"type": "string"}},
                "concerns": {"type": "array", "items": {"type": "string"}},
                "next_step": {"type": "string"},
            },
            "required": ["headline", "verdict", "confidence", "worked", "concerns", "next_step"],
        },
    },
    "required": ["one_recommendation", "why_it_matters", "recurring_patterns", "deck_signal"],
}


def get_api_key() -> str | None:
    raw = db.get_setting("gemini_api_key")
    if raw:
        plain, needs_migration = security.unprotect_secret(raw)
        if plain:
            if needs_migration:
                try:
                    db.set_setting("gemini_api_key", security.protect_secret(plain))
                except Exception:
                    pass
            return plain
    env_key = (os.environ.get("GEMINI_API_KEY") or "").strip()
    return env_key or None


def _normalize_model_id(raw: str) -> str:
    m = raw.strip()
    if m == "gemini-4-argon":
        return "gemini-4-helium"
    return m


def get_model() -> str:
    return _normalize_model_id(db.get_setting("gemini_model") or os.environ.get("GEMINI_MODEL") or DEFAULT_MODEL)


def get_match_model() -> str:
    return _normalize_model_id(
        db.get_setting("gemini_match_model")
        or os.environ.get("GEMINI_MATCH_MODEL")
        or DEFAULT_MATCH_MODEL
    )


def get_strategy_model() -> str:
    return _normalize_model_id(
        db.get_setting("gemini_strategy_model")
        or db.get_setting("gemini_model")
        or os.environ.get("GEMINI_STRATEGY_MODEL")
        or DEFAULT_STRATEGY_MODEL
    )


def _make_client() -> genai.Client:
    api_key = get_api_key()
    if not api_key:
        raise ValueError(
            "Gemini API anahtari ayarlanmamis. Sag ustteki Ayarlar menusunden veya .env dosyasindan GEMINI_API_KEY gir."
        )
    return genai.Client(
        api_key=api_key,
        http_options=types.HttpOptions(
            retry_options=types.HttpRetryOptions(attempts=1)
        ),
    )


def _generation_config(model: str, task: str = "match") -> dict[str, Any]:
    """Model ve gorev turune gore thinking_level ayarlar.

    - Gemini 3.5 / 3.1 Flash-Lite: match/qa/chat -> 'low', strategy (ozet + kart onerisi) -> 'high'.
    - Gemini 3.6 / 3.7 / 3.8 Flash: match/qa/chat -> 'low', strategy -> 'medium'.
    - Gemini 4 modelleri ve gemini-helium: hiz/kalite dengesi icin 'low'.
    """
    if model.startswith(("gemini-3.5-flash-lite", "gemini-3.1-flash-lite")):
        return {"thinking_level": "high" if task == "strategy" else "low"}
    if model.startswith(("gemini-3.6-flash", "gemini-3.7-flash", "gemini-3.8-flash")):
        return {"thinking_level": "medium" if task == "strategy" else "low"}
    if model.startswith("gemini-4-") or model == "gemini-helium":
        return {"thinking_level": "low"}
    return {}


def _format_match_prompt(match: dict) -> str:
    stats = match.get("stats") or {}
    lines = [
        "=== MAC OZETI ===",
        f"Tarih: {match.get('start_time')} | Format: {match.get('format')} | Sure: {match.get('seconds')} sn",
        f"Kazanan: {match.get('winner')} ({match.get('end_reason')}) | Baslayan: {match.get('starting_player')} | Toplam Tur: {match.get('turns')}",
        f"Son Canlar: SEN={match.get('final_life_me')} / RAKIP={match.get('final_life_opp')}",
        f"Deste: {match.get('deck_name') or 'Bilinmiyor'}",
        f"Mana Istatistigi: Acilis topragi={stats.get('opening_lands')}, Cekilen toprak={stats.get('drawn_lands')}/{stats.get('total_draws')}, Oynanan toprak={stats.get('lands_played')}, Durum={stats.get('mana_status')} ({stats.get('mana_note')})",
        f"Acilis Eli: {', '.join(match.get('opening_hand') or [])}",
    ]

    if match.get("state_gaps") or match.get("lost_annotations"):
        lines.append(
            f"Log Uyarisi: state_gaps={match.get('state_gaps')}, lost_annotations={match.get('lost_annotations')}"
        )

    deck_list = match.get("deck_list") or []
    if deck_list:
        lines.append("\n=== KULLANILAN DESTE ===")
        lines.append(", ".join(f"{c['qty']}x {c['name']}" for c in deck_list))

    revealed = match.get("revealed_opp_hands") or []
    if revealed:
        lines.append("\n=== GORULEN RAKIP ELLERI (Bat / Duress vb.) ===")
        for r in revealed:
            lines.append(f"Tur {r['turn']}: {', '.join(r['cards'])}")

    # Sadece macta gercekten gorulen/oynanan kartlarin metinlerini ekle
    seen_in_play: set[str] = set(match.get("opening_hand") or [])
    for e in match.get("events") or []:
        if e.get("card"):
            seen_in_play.add(e["card"])
    for r in revealed:
        seen_in_play.update(r.get("cards") or [])

    card_texts = match.get("card_texts") or {}
    ref_lines = []
    for cname in sorted(seen_in_play):
        info = card_texts.get(cname)
        if not info:
            continue
        ctype = info.get("type") or ""
        abilities = " | ".join(a.replace("\n", " ") for a in (info.get("abilities") or []))
        if "Basic Land" in ctype:
            continue
        pt = f" ({info['power']}/{info['toughness']})" if info.get("power") or info.get("toughness") else ""
        ref_lines.append(f"- {cname} [{info.get('manaCost', '')}] {ctype}{pt}: {abilities}")

    if ref_lines:
        lines.append("\n=== KART REFERANSI (Yerel MTGA Veritabani) ===")
        lines.extend(ref_lines)

    lines.append("\n=== TUR TUR MAC AKISI ===")
    hands = match.get("hands_by_turn") or {}
    cur_turn = None
    prev_line: str | None = None
    repeat_count = 1
    turn_abilities: dict[str, int] = {}
    turn_counters: dict[str, int] = {}
    turn_last_life: dict[str, str] = {}

    def _flush_prev():
        nonlocal prev_line, repeat_count
        if prev_line is not None:
            lines.append(prev_line + (f" (x{repeat_count})" if repeat_count > 1 else ""))
        prev_line = None
        repeat_count = 1

    def _flush_turn_footer(t_num):
        _flush_prev()
        if turn_abilities:
            ab_str = ", ".join(f"{k} x{v}" if v > 1 else k for k, v in list(turn_abilities.items())[:8])
            lines.append(f"  [Yetenekler]: {ab_str}")
            turn_abilities.clear()
        if turn_counters:
            ct_str = ", ".join(f"{k} (x{v})" if v > 1 else k for k, v in list(turn_counters.items())[:8])
            lines.append(f"  [Sayaclar]: {ct_str}")
            turn_counters.clear()
        if turn_last_life:
            lines.append("  [Tur Sonu Can]: " + " | ".join(turn_last_life.values()))
            turn_last_life.clear()
        if t_num is not None and str(t_num) in hands:
            lines.append(f"  [Tur {t_num} Sonu El]: {', '.join(hands[str(t_num)])}")

    for ev in match.get("events") or []:
        kind = ev.get("kind")
        if kind in ("Resolve", "Mana"):
            continue
        if kind == "Draw" and ev.get("player") == "RAKIP" and ev.get("phase") == "Cekme":
            continue
        t = ev.get("turn")
        if t != cur_turn:
            if cur_turn is not None:
                _flush_turn_footer(cur_turn)
            cur_turn = t
            lines.append(f"\n--- TUR {t} ({ev.get('activePlayer')}) ---")

        # Hedefsiz tetiklenen yetenekleri ve sayaclari tur bazinda ozetle (prompt sismez)
        if kind == "Ability" and not ev.get("targets"):
            card = ev.get("card") or (ev.get("text") or "").split(" -> ", 1)[0]
            key = f"{ev.get('player', '')} {card}".strip()
            turn_abilities[key] = turn_abilities.get(key, 0) + 1
            continue
        if kind == "Counter":
            key = (ev.get("text") or "").split("  (", 1)[0].strip()
            turn_counters[key] = turn_counters.get(key, 0) + 1
            continue
        if kind == "Life":
            p = ev.get("player") or "?"
            txt_l = (ev.get("text") or "").split("  (", 1)[0].strip()
            turn_last_life[p] = txt_l
            continue

        text = ev.get("text") or ""
        if kind == "Ability" and " -> " in text:
            text = text.split(" -> ", 1)[0]
        targets = f" | HEDEF: {', '.join(ev['targets'])}" if ev.get("targets") else ""
        mana_list = ev.get("manaPaid") or []
        mana = (
            " | MANA: " + ", ".join(f"{{{m['color']}}} {m['source']}" for m in mana_list)
            if mana_list and kind != "Mana"
            else ""
        )
        cur_line = f"  [{ev.get('phase')}] {text}{targets}{mana}"
        if cur_line == prev_line:
            repeat_count += 1
        else:
            _flush_prev()
            prev_line = cur_line

    if cur_turn is not None:
        _flush_turn_footer(cur_turn)

    return "\n".join(lines)


FALLBACK_MODEL = "gemini-3.5-flash-lite"
FREE_TIER_LIMITS: dict[str, dict[str, Any]] = {
    "gemini-3.5-flash-lite": {"rpd": 1000, "rpm": 15, "label": "Gemini 3.5 Flash-Lite"},
    "gemini-4-helium": {"rpd": 20, "rpm": 5, "label": "Gemini 4 Helium"},
    "gemini-3.8-flash": {"rpd": 20, "rpm": 5, "label": "Gemini 3.8 Flash"},
    "gemini-4-hydrogen": {"rpd": 20, "rpm": 5, "label": "Gemini 4 Hydrogen"},
    "gemini-4-neon": {"rpd": 20, "rpm": 5, "label": "Gemini 4 Neon"},
}
_UNHEALTHY_UNTIL: dict[str, float] = {}
_EXECUTOR = concurrent.futures.ThreadPoolExecutor(max_workers=4)


def classify_api_error(exc: Exception) -> str:
    msg = security.scrub_secrets(str(exc))
    low = msg.lower()
    is_429 = "429" in msg or "resource_exhausted" in low or "rate limit" in low or "quota" in low
    if is_429:
        if "per day" in low or "daily" in low or "rpd" in low:
            return "429_rpd"
        return "429_rpm"
    if "503" in msg or "service unavailable" in low or "overloaded" in low:
        return "503"
    if "timed out" in low or "timeout" in type(exc).__name__.lower():
        return "timeout"
    return "error"


def get_quota_status() -> dict[str, Any]:
    """Yerel api_usage sayaclarindan ve canli cooldown bilgisinden Gemini Free API kota durumunu dondurur."""
    pt_info = db.get_pt_day_info()
    counts = db.get_api_usage_counts(pt_info["pt_day"], rpm_window_sec=60.0)
    match_model = get_match_model()
    strategy_model = get_strategy_model()
    now_mono = time.monotonic()
    now_wall = time.time()

    ordered_models: list[str] = []
    for mdl in [strategy_model, match_model, FALLBACK_MODEL, *sorted(counts.keys())]:
        if mdl and mdl not in ordered_models:
            ordered_models.append(mdl)

    model_rows: list[dict[str, Any]] = []
    state_by_id: dict[str, dict[str, Any]] = {}
    for mdl in ordered_models:
        limits = FREE_TIER_LIMITS.get(mdl, {"rpd": 20, "rpm": 5, "label": mdl})
        c = counts.get(mdl, {})
        used_today = int(c.get("ok_today", 0))
        rpd_limit = int(limits["rpd"])
        rpm_used = int(c.get("rpm_used", 0))
        rpm_limit = int(limits["rpm"])
        hit_429_rpd = int(c.get("rpd_429_today", 0)) > 0
        last_err_ts = float(c.get("last_error_ts") or 0.0)
        last_err_status = str(c.get("last_error_status") or "")
        hit_503_recent = last_err_status == "503" and (now_wall - last_err_ts) < 120.0
        cooldown_sec = max(0, int(_UNHEALTHY_UNTIL.get(mdl, 0.0) - now_mono))
        pct = 100 if (hit_429_rpd or used_today >= rpd_limit) else min(100, round((used_today / max(1, rpd_limit)) * 100))

        if hit_429_rpd or used_today >= rpd_limit:
            st = "exhausted"
        elif cooldown_sec > 0 or hit_503_recent:
            st = "busy"
        elif pct >= 75 or rpm_used >= rpm_limit:
            st = "warn"
        else:
            st = "ok"

        roles: list[str] = []
        if mdl == strategy_model:
            roles.append("Strateji")
        if mdl == match_model:
            roles.append("Maç")
        if mdl == FALLBACK_MODEL and mdl not in (strategy_model, match_model):
            roles.append("Yedek")

        is_active = (
            mdl in (strategy_model, match_model)
            or (mdl == FALLBACK_MODEL and strategy_model != FALLBACK_MODEL)
        )
        t_parts: list[str] = []
        if mdl == strategy_model:
            tl = _generation_config(mdl, task="strategy").get("thinking_level")
            if tl:
                t_parts.append(f"Strateji: {tl.capitalize()}")
        if mdl == match_model:
            tl = _generation_config(mdl, task="match").get("thinking_level")
            if tl:
                t_parts.append(f"Maç: {tl.capitalize()}")
        thinking_info = " • ".join(t_parts)

        row = {
            "id": mdl,
            "label": limits["label"],
            "roles": roles,
            "is_active": is_active,
            "thinking_info": thinking_info,
            "used_today": used_today,
            "rpd_limit": rpd_limit,
            "pct": pct,
            "rpm_used": rpm_used,
            "rpm_limit": rpm_limit,
            "rpd_429_today": int(c.get("rpd_429_today", 0)),
            "rpm_429_today": int(c.get("rpm_429_today", 0)),
            "busy_503_today": int(c.get("busy_503_today", 0)),
            "timeout_today": int(c.get("timeout_today", 0)),
            "hit_429_rpd": hit_429_rpd,
            "hit_503_recent": hit_503_recent,
            "cooldown_sec": cooldown_sec,
            "state": st,
        }
        model_rows.append(row)
        state_by_id[mdl] = row

    severity = {"ok": 0, "warn": 1, "busy": 2, "exhausted": 3}
    primary = state_by_id.get(strategy_model) or (model_rows[0] if model_rows else None)
    match_row = state_by_id.get(match_model)
    overall_state = "ok"
    for r in (primary, match_row):
        if r and severity.get(r["state"], 0) > severity.get(overall_state, 0):
            overall_state = r["state"]

    if primary:
        if primary["state"] == "exhausted":
            pill_text = f"API: Sınır ({primary['used_today']}/{primary['rpd_limit']})"
        elif primary["state"] == "busy":
            pill_text = "API: Yoğun (503)"
        else:
            pill_text = f"API: {primary['used_today']}/{primary['rpd_limit']}"
    else:
        pill_text = "API: -"

    if overall_state == "exhausted":
        if strategy_model != FALLBACK_MODEL:
            guidance = (
                f"{strategy_model} günlük ücretsiz sınırına ulaştı. İstersen tek tıkla "
                f"yüksek kotalı {FALLBACK_MODEL} modeline geçebilir veya ~{pt_info['reset_in_text']} bekleyebilirsin."
            )
        else:
            guidance = (
                f"Ücretsiz API günlük sınırı doldu. Yaklaşık {pt_info['reset_in_text']} sonra "
                "sıfırlanır veya Google AI Studio'dan ücretli plana geçebilirsin."
            )
    elif overall_state == "busy":
        guidance = (
            "Seçili model son dakikalarda yoğunluk (503) veya zaman aşımı verdi; sistem "
            "otomatik olarak Gemini 3.5 Flash-Lite'a düşüyor. Kesintisiz yanıt için ekonomik moda geçebilirsin."
        )
    elif overall_state == "warn":
        guidance = (
            "Günlük veya dakikalık ücretsiz kota sınırına yaklaşıyorsun. "
            "Toplu analiz öncesi istek aralığı bırakman veya Flash-Lite kullanman önerilir."
        )
    else:
        if strategy_model == FALLBACK_MODEL:
            guidance = (
                "Free API için önerilen Gemini 3.5 Flash-Lite aktif "
                "(Strateji: High düşünme, Maç: Low düşünme). Günlük kota rahat; sayaçlar PT gece yarısı sıfırlanır."
            )
        else:
            guidance = "Ücretsiz API kotan rahat görünüyor. Günlük sayaçlar yerel kullanıma göre hesaplanır (PT gece yarısı sıfırlanır)."

    can_switch_eco = strategy_model != FALLBACK_MODEL and overall_state != "ok"

    return {
        "pt_day": pt_info["pt_day"],
        "reset_in_seconds": pt_info["reset_in_seconds"],
        "reset_in_text": pt_info["reset_in_text"],
        "strategy_model": strategy_model,
        "match_model": match_model,
        "fallback_model": FALLBACK_MODEL,
        "overall_state": overall_state,
        "pill_text": pill_text,
        "guidance": guidance,
        "can_switch_eco": can_switch_eco,
        "models": model_rows,
    }


def _call_interaction(client: genai.Client, *, task: str = "match", **kwargs):
    """Interactions API cagrisini sert zaman asimi + 503/timeout durumunda otomatik yedek model gecisiyle calistirir.

    Donus: (interaction, actual_model)
    """
    primary_model = kwargs.get("model") or DEFAULT_MODEL
    now = time.monotonic()

    candidates: list[str] = []
    # Birincil model son 10 dakikada 503/timeout verdiyse zaman kaybetmeden yedek modele gec
    if primary_model == FALLBACK_MODEL or _UNHEALTHY_UNTIL.get(primary_model, 0.0) <= now:
        candidates.append(primary_model)
    if FALLBACK_MODEL not in candidates:
        candidates.append(FALLBACK_MODEL)

    last_exc: Exception | None = None
    for idx, mdl in enumerate(candidates):
        has_fallback = idx + 1 < len(candidates)
        default_hard_timeout = 75.0 if task == "strategy" else 45.0
        hard_timeout = (40.0 if task == "strategy" else 20.0) if has_fallback else default_hard_timeout
        call_kwargs = dict(kwargs)
        call_kwargs["model"] = mdl
        call_kwargs["timeout"] = hard_timeout
        gen_cfg = _generation_config(mdl, task=task)
        if gen_cfg:
            call_kwargs["generation_config"] = gen_cfg
        else:
            call_kwargs.pop("generation_config", None)

        max_attempts = 3 if not has_fallback else (2 if task == "strategy" else 1)
        for attempt in range(max_attempts):
            fut = _EXECUTOR.submit(client.interactions.create, **call_kwargs)
            try:
                res = fut.result(timeout=hard_timeout + 2.0)
                _UNHEALTHY_UNTIL.pop(mdl, None)
                db.record_api_call(mdl, "ok", kind="coach")
                return res, mdl
            except concurrent.futures.TimeoutError as exc:
                last_exc = exc
                db.record_api_call(mdl, "timeout", kind="coach")
                if has_fallback:
                    _UNHEALTHY_UNTIL[mdl] = time.monotonic() + 60.0
                    break
                raise RuntimeError(
                    f"Gemini API ({mdl}) {int(hard_timeout)} sn icinde yanit vermedi. Biraz sonra tekrar dene."
                ) from exc
            except Exception as exc:
                last_exc = exc
                db.record_api_call(mdl, classify_api_error(exc), kind="coach")
                msg = security.scrub_secrets(str(exc))
                low = msg.lower()
                is_503 = "503" in msg or "Service Unavailable" in msg or "overloaded" in low
                is_timeout = "timed out" in low or "timeout" in type(exc).__name__.lower()
                is_429 = "429" in msg or "RESOURCE_EXHAUSTED" in msg or "rate limit" in low or "quota" in low
                if is_503 and attempt + 1 < max_attempts:
                    time.sleep(2.5 * (attempt + 1))
                    continue
                if (is_503 or is_timeout or is_429) and has_fallback:
                    cooldown = 1800.0 if (is_429 and "per day" in low) else 60.0
                    _UNHEALTHY_UNTIL[mdl] = time.monotonic() + cooldown
                    break
                if is_503:
                    raise RuntimeError(
                        "Google Gemini API şu an geçici olarak yoğun (503 Service Unavailable). "
                        "Biraz bekleyip tekrar dene veya Ayarlar'dan farklı bir model seç."
                    ) from exc
                if is_429:
                    raise RuntimeError(
                        "Gemini API hız/kota sınırına ulaşıldı (429). Kısa bir süre bekleyip tekrar dene."
                    ) from exc
                raise
    raise RuntimeError(security.scrub_secrets(str(last_exc)))


def _parse_json_output(raw: str) -> dict:
    """Model ciktisindan (opsiyonel ```json``` bloklarini ve kucuk bicim hatalarini onararak) JSON nesnesini cikarir."""
    txt = (raw or "").strip()
    txt = re.sub(r"^```(?:json)?\s*|\s*```$", "", txt, flags=re.IGNORECASE).strip()

    candidates: list[str] = [txt]
    start = txt.find("{")
    end = txt.rfind("}")
    if start != -1 and end > start:
        sub = txt[start : end + 1]
        if sub != txt:
            candidates.append(sub)

    last_err: Exception | None = None
    decoder = json.JSONDecoder(strict=False)
    for cand in candidates:
        repaired = re.sub(r",(\s*[}\]])", r"\1", cand)
        for attempt_str, use_strict in (
            (cand, True),
            (cand, False),
            (repaired, False),
        ):
            try:
                val = json.loads(attempt_str, strict=use_strict)
                if isinstance(val, dict):
                    return val
                last_err = ValueError("Model JSON yaniti bir nesne (dict) degil.")
            except Exception as exc:
                last_err = exc
        try:
            obj, _ = decoder.raw_decode(repaired)
            if isinstance(obj, dict):
                return obj
            last_err = ValueError("Model JSON yaniti bir nesne (dict) degil.")
        except Exception as exc:
            last_err = exc

    if last_err:
        raise last_err
    raise ValueError("Model bos veya gecersiz JSON yaniti dondurdu.")


def _call_json_interaction(
    client: genai.Client,
    *,
    model: str,
    system_instruction: str,
    user_input: str,
    schema: dict[str, Any],
    task: str = "match",
) -> tuple[dict, str | None, str]:
    """Schema-constrained response_format yerine prompt tabanli JSON kullanir (503 hatalarini onler)."""
    schema_str = json.dumps(schema, ensure_ascii=False)
    sys_inst = (
        system_instruction
        + "\nCIKTI FORMATI: YALNIZCA asagidaki JSON semasina tam uyan, gecerli tek bir JSON nesnesi dondur. "
        "Gecerli RFC 8259 JSON uret: sonda fazla virgul (trailing comma) birakma, tum anahtarlari cift tirnakla yaz. "
        "Markdown kod blogu (```) veya ekstra aciklama yazma."
    )
    full_input = f"{user_input}\n\n=== BEKLENEN JSON SEMASI ===\n{schema_str}"
    last_parse_err: Exception | None = None
    for attempt in range(2):
        interaction, actual_model = _call_interaction(
            client,
            task=task,
            model=model,
            system_instruction=sys_inst,
            input=full_input,
        )
        try:
            parsed = _parse_json_output(interaction.output_text or "")
            return parsed, getattr(interaction, "id", None), actual_model
        except (json.JSONDecodeError, ValueError) as exc:
            last_parse_err = exc
            if attempt == 0:
                continue
    raise RuntimeError(
        f"AI yaniti gecerli JSON formatinda alinamadi ({last_parse_err}). Lutfen raporu tekrar calistir."
    ) from last_parse_err


def analyze_match(match: dict, model_override: str | None = None) -> dict:
    client = _make_client()
    model = model_override or get_match_model()
    prompt = _format_match_prompt(match)

    parsed, interaction_id, actual_model = _call_json_interaction(
        client,
        model=model,
        system_instruction=SYSTEM_INSTRUCTION,
        user_input=f"Asagidaki MTG Arena macini ayrintili incele ve kocluk raporu uret:\n\n{prompt}",
        schema=MATCH_ANALYSIS_SCHEMA,
        task="match",
    )
    return db.save_analysis(match["id"], actual_model, interaction_id, parsed)


def ask_match_question(match: dict, question: str, model_override: str | None = None) -> dict:
    client = _make_client()
    model = model_override or get_match_model()
    analysis = match.get("analysis") or {}
    prev_id = analysis.get("interaction_id")

    kwargs: dict[str, Any] = {
        "model": model,
        "system_instruction": SYSTEM_INSTRUCTION,
    }
    qa_guard = (
        "ONEMLI: Bu tekli mac soru-cevap akisinda koleksiyon/format yasalligini araclarla dogrulamiyorsun. "
        "Ezberden rotasyon disi veya sahip olunmayan kart onerme! Kullanici kart degisikligi veya oneri guncelleme "
        "isterse yalnizca gereken stratejik rolu (or. 'ucuz anlik removal', 'erken oyun tehdidi') ozetle ve "
        "alttaki 'Kart Onerisini Yazismaya Gore Guncelle' butonunu kullanarak koleksiyon ve format yasalligina gore "
        "guncel kart onerisi uretebilecegini kisaca belirt."
    )
    if prev_id:
        kwargs["previous_interaction_id"] = prev_id
        kwargs["input"] = f"Bu mac hakkinda takip sorusu (kisa ve somut Turkce yanitla; {qa_guard}): {question}"
    else:
        prompt = _format_match_prompt(match)
        kwargs["input"] = (
            f"Asagidaki mac verisine dayanarak kullanicinin sorusunu kisa ve somut Turkce yanitla.\n"
            f"{qa_guard}\n\n"
            f"{prompt}\n\nSORU: {question}"
        )

    interaction, actual_model = _call_interaction(client, task="qa", **kwargs)
    answer = (interaction.output_text or "").strip()
    return db.save_qa(match["id"], question, answer, actual_model, getattr(interaction, "id", None))


def _build_deck_card_reference(matches: list[dict]) -> str:
    """Gonderilen maclardaki en guncel deck_list + card_texts verisinden kisa kart referansi uretir."""
    basics = {"swamp", "forest", "plains", "island", "mountain", "wastes"}
    merged_texts: dict[str, dict[str, Any]] = {}
    latest_deck_list: list[dict[str, Any]] = []
    for m in matches:
        if not latest_deck_list and (m.get("deck_list") or []):
            latest_deck_list = list(m.get("deck_list") or [])
        for k, v in (m.get("card_texts") or {}).items():
            if k not in merged_texts and isinstance(v, dict):
                merged_texts[k] = v

    lines: list[str] = []
    seen_low: set[str] = set()
    for entry in latest_deck_list:
        cname = (entry.get("name") or "").strip()
        if not cname:
            continue
        low = cname.lower()
        if low in seen_low or low in basics:
            continue
        seen_low.add(low)
        info = merged_texts.get(cname) or next(
            (v for k, v in merged_texts.items() if k.lower() == low),
            None,
        )
        qty = entry.get("qty", 1)
        if info:
            mc = info.get("manaCost") or "-"
            ctype = info.get("type") or ""
            ab = " | ".join(a.replace("\n", " ") for a in (info.get("abilities") or []))[:160]
            if ab:
                lines.append(f"- {qty}x {cname} [{mc}] {ctype} — {ab}")
            else:
                lines.append(f"- {qty}x {cname} [{mc}] {ctype}")
        else:
            lines.append(f"- {qty}x {cname}")
        if len(lines) >= 28:
            break

    if not lines:
        return ""
    return "=== DESTE KART REFERANSI ===\n" + "\n".join(lines)


def synthesize_matches(
    matches: list[dict], model_override: str | None = None, deck_name: str | None = None
) -> dict:
    if not matches:
        raise ValueError("Ozetlemek icin en az bir mac gerekli.")

    client = _make_client()
    model = model_override or get_strategy_model()

    blocks = []
    for m in matches:
        st = m.get("stats") or {}
        raw_time = (m.get("start_time") or "").replace("T", " ")[:16]
        label = f"{raw_time} (#{m['id']})" if raw_time else f"#{m['id']}"
        block = [
            f"### {label}",
            f"Deste: {m.get('deck_name') or '-'} | Sonuc: {m.get('winner')} ({m.get('end_reason')}) | Tur: {m.get('turns')} | Can: SEN {m.get('final_life_me')} / RAKIP {m.get('final_life_opp')}",
            f"Mana: {st.get('mana_status')} ({st.get('mana_note')})",
        ]
        if m.get("analysis"):
            a = m["analysis"]
            block.append(f"Onceki Analiz Hukum: {a.get('verdict')}")
            block.append(f"Onceki Tek Oneri: {a.get('single_takeaway')}")
            block.append(f"Deste Notu: {a.get('deck_note')}")
            for cm in a.get("critical_moments") or []:
                block.append(f"  - Tur {cm.get('turn')}: {cm.get('what_happened')} -> {cm.get('better_play')}")
        else:
            block.append(_format_match_prompt(m)[:4000])
        blocks.append("\n".join(block))

    deck_ctx = (
        f"Bu maclarin tamami '{deck_name}' destesiyle oynandi. Hem oynanis aliskanliklarini hem de bu desteye ozel kart/egri sinyallerini degerlendir.\n\n"
        if deck_name
        else ""
    )
    evo = None
    match_families = {
        db.split_deck_family(m.get("deck_name") or "")[0]
        for m in matches
        if m.get("deck_name")
    }
    if len(match_families) == 1:
        fam_only = next(iter(match_families))
        evo = db.build_family_evolution(fam_only)
    evo_prompt = db.format_family_evolution_prompt(evo)
    if evo and evo_prompt:
        evo_section = (
            f"{evo_prompt}\n"
            "Ailede birden fazla surum var; `version_evaluation` alanini doldurarak kart degisikliklerinin "
            "gercek etkisini (eklenen kartlarin mac ici performansi, mana dengesi, WR degisimi ve orneklem buyuklugu) "
            "degerlendir. Kucuk orneklemde (1-4 mac) kesin yargi yerine 'erken'/'orta' guven belirt.\n\n"
        )
    else:
        evo_section = "Tek surum oldugu icin `version_evaluation` alanini null birak.\n\n"

    card_ref_block = _build_deck_card_reference(matches)
    card_ref_section = f"{card_ref_block}\n\n" if card_ref_block else ""
    prompt = (
        f"{deck_ctx}"
        f"{evo_section}"
        f"{card_ref_section}"
        "Asagidaki son MTG Arena maclarini birlikte degerlendir ve oyuncunun en hizli gelismesi icin "
        "hepsini birlestiren TEK bir ana kocluk onerisi ile tekrarlayan kaliplari cikar:\n\n"
        + "\n\n".join(blocks)
    )

    parsed, _, actual_model = _call_json_interaction(
        client,
        model=model,
        system_instruction=SYSTEM_INSTRUCTION,
        user_input=prompt,
        schema=CROSS_INSIGHT_SCHEMA,
        task="strategy",
    )
    if evo:
        parsed["version_metrics"] = evo
    return db.save_cross_insight([m["id"] for m in matches], actual_model, parsed, deck_name=deck_name)
