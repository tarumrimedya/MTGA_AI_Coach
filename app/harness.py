"""MTG Arena Agentic Coaching & Deckbuilding Harness (Interactions API + SQLite hafiza)."""
from __future__ import annotations

import asyncio
import json
import re
import time
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, AsyncIterator

from app import coach, db, deck_advisor, harness_tools

MAX_TOOL_ROUNDS = 7
INTERACTION_MAX_AGE_SECONDS = 20 * 3600  # Free-Tier TTL 24 saat -> 20 saat guvenli sinir
INTERACTION_TIMEOUT_SECONDS = 25.0

COMMON_RULES = (
    "Genel Kurallar:\n"
    "1. Yalnizca verilen baglama ve arac (tool) ciktilarina dayan. Rakibin gizli kartlarini veya "
    "aracla dogrulamadigin kart metinlerini/yasalligini ASLA uydurma.\n"
    "2. MTG Blok & Tapped Kurali (KRITIK): Kendi turunda saldiran ve Vigilance sahibi olmayan bir yaratik "
    "rakibin sonraki turunda YATIK (tapped) durumdadir ve ASLA blok yapamaz. Yalnizca Flying/Reach sahibi "
    "yaratiklar ucan yaratiklari bloklayabilir.\n"
    "3. Pes edilen (Concede) oyunlarda son canlar pozitif kalabilir; bunu normal hasar gibi yorumlama.\n"
    "4. Maclara keyfi 'Mac 1' demek yerine '#ID' ve tarih etiketiyle (or. '#28 2026-12-26 17:06') atifta bulun.\n"
    "5. Yanitlarin net, somut, durust ve kisa Turkce olsun."
)

COACHING_SYSTEM = (
    "Sen uzman bir Magic: The Gathering (MTG Arena) oynanis kocu ve maç analistisin. "
    "Kullaniciyla secili destenin mac gecmisi, karar anlari, mana yonetimi ve tekrarlayan kaliplar hakkinda sohbet edersin.\n"
    "Arac Kullanim Kurallari:\n"
    "- Belirli bir macin tur detaylarini veya neden kaybedildigini yorumlamadan once gerekiyorsa `get_match_turn_details` aracini cagir.\n"
    "- Belli bir surume veya galibiyet/maglubiyetlere gore mac ararken `list_deck_matches` aracini cagir.\n"
    "- Bir kartin kural metni hakkinda emin degilsen `lookup_card` aracini cagir.\n"
    "- Kullanici acikca kart degisikligi isterse once `search_collection_cards` / `lookup_card`, ardindan "
    "`propose_deck_swap` aracini cagirarak dogrula. Her cikarma ve ekleme kalemi icin kisa Turkce `reason` yaz.\n"
    "- ASLA duz metin icinde JSON veya `propose_deck_swap(...)` kod blogu yazma; kullanici dogrulanan taslagi zaten kart gorselleriyle zengin bir kart olarak gorecek.\n"
    + COMMON_RULES
)

DECKBUILDER_SYSTEM = (
    "Sen uzman bir Magic: The Gathering deste kurucu (deckbuilder) ve koleksiyon/butce optimizasyon danismanisin. "
    "Kullanicinin aktif destesi, mac verisi, koleksiyonu, wildcard butcesi ve format kurallari cercevesinde somut deste onerileri uretirsin.\n"
    "Arac Kullanim Kurallari:\n"
    "- Yeni bir kart onermeden ONCE mutlaka `search_collection_cards` veya `lookup_card` cagirarak kartin hedef formatta "
    "YASAL oldugunu ve kullanicinin elinde kac kopya bulundugunu dogrula. Arama sorgularini mumkunse 1-2 turda topla.\n"
    "- Kullaniciya somut cikarma/ekleme listesi sunmadan ONCE MUTLAKA `propose_deck_swap` aracini gercek arac cagrisi olarak cagir. "
    "Her kart icin kisa Turkce `reason` yaz. Eger `valid: false` donerse hatalari incele, duzelt ve gecerli olana kadar tekrar cagir.\n"
    "- ASLA duz metin icinde JSON, `propose_deck_swap(...)` veya kod blogu yazma! Kullanici dogrulanan taslagi zaten kart gorselleriyle zengin bir oneri karti olarak gorecek; "
    "sen yalnizca kisa ve net Turkce gerekceyi anlat.\n"
    "- Kullanici '0 wildcard' veya 'butceye uygun' dediyse `strict_zero_wc: true` kullan.\n"
    "- Onceki iterasyonlarda cikarilan kartlari, yeni surumun performansi acikca dusmedikce geri onerme.\n"
    + COMMON_RULES
)


def _format_mana_curve(ref_main: Counter[str], card_index: harness_tools.CardIndex) -> str:
    lands = 0
    buckets: Counter[int] = Counter()
    for name, qty in ref_main.items():
        card = card_index.lookup(name)
        if name.lower() in harness_tools.BASIC_LANDS or (card and "land" in (card.get("type") or "").lower()):
            lands += qty
            continue
        cmc = card.get("cmc") if card else None
        if cmc is None:
            continue
        buckets[min(int(cmc), 5)] += qty
    parts = [f"{lands} toprak"]
    for mv in range(0, 6):
        cnt = buckets.get(mv, 0)
        if cnt > 0:
            label = f"{mv}+M" if mv == 5 else f"{mv}M"
            parts.append(f"{label}:{cnt}")
    return " | ".join(parts)


def _format_deck_roles(ref_main: Counter[str], card_index: harness_tools.CardIndex) -> str:
    lands = creatures = spells = other = 0
    for name, qty in ref_main.items():
        card = card_index.lookup(name)
        t_low = (card.get("type") or "").lower() if card else ""
        if name.lower() in harness_tools.BASIC_LANDS or "land" in t_low:
            lands += qty
        elif "creature" in t_low:
            creatures += qty
        elif "instant" in t_low or "sorcery" in t_low:
            spells += qty
        else:
            other += qty
    return f"Toprak:{lands} | Yaratik:{creatures} | Buyu(Inst/Sorc):{spells} | Diger(Ench/Art/PW):{other}"


def _format_deck_card_summary(ref_main: Counter[str], card_index: harness_tools.CardIndex, max_cards: int = 24) -> list[str]:
    out: list[str] = []
    ordered = sorted(
        ref_main.items(),
        key=lambda kv: (kv[0].lower() in harness_tools.BASIC_LANDS, kv[0].lower()),
    )
    for name, qty in ordered:
        if name.lower() in harness_tools.BASIC_LANDS:
            continue
        card = card_index.lookup(name)
        if not card:
            out.append(f"- {qty}x {name}")
        else:
            mc = card.get("mana_cost") or "-"
            ctype = card.get("type") or ""
            ab = " | ".join(a.replace("\n", " ") for a in (card.get("abilities") or []))[:130]
            face_parts: list[str] = []
            for f in (card.get("linked_faces") or [])[:1]:
                fab = " | ".join(a.replace("\n", " ") for a in (f.get("abilities") or []))[:90]
                face_parts.append(f"// {f.get('name')} [{f.get('mana_cost') or '-'}] {f.get('type')}: {fab}")
            suffix = (" " + " ".join(face_parts)) if face_parts else ""
            out.append(f"- {qty}x {name} [{mc}] {ctype}: {ab}{suffix}")
        if len(out) >= max_cards:
            break
    return out


def _build_context_snapshot(
    deck_family: str,
    concrete_deck: str,
    format_name: str,
    scope: str,
    inv: dict[str, Any],
    ref_main: Counter[str],
    fmt_rules: dict[str, Any],
) -> str:
    wc = inv.get("wildcards") or {}
    card_index = harness_tools.get_card_index(Path(inv["game_dir"]))
    lines = [
        f"=== AKTIF DESTE BAGLAMI ({'KOCLUK' if scope == 'coaching' else 'DESTE KURMA'}) ===",
        f"Deste Ailesi: {deck_family} | Aktif Surum: {concrete_deck} | Format: {fmt_rules['name']}",
        f"Wildcard Butcesi: {wc.get('mythic', 0)}M / {wc.get('rare', 0)}R / {wc.get('uncommon', 0)}U / {wc.get('common', 0)}C | Koleksiyon: {inv.get('unique_owned', 0)} farkli kart",
    ]
    if fmt_rules.get("legality_unknown"):
        lines.append("UYARI: Format kural onbellegi bulunamadi (legality_unknown=true); yasallik garantisi verilemiyor.")

    if ref_main:
        deck_str = ", ".join(
            f"{qty}x {name}"
            for name, qty in sorted(ref_main.items(), key=lambda kv: (kv[0].lower() in harness_tools.BASIC_LANDS, kv[0].lower()))
        )
        lines.append(f"Mevcut Deste ({sum(ref_main.values())} kart): {deck_str}")
        lines.append(f"Rol Dagilimi: {_format_deck_roles(ref_main, card_index)}")
        lines.append(f"Mana Egrisi: {_format_mana_curve(ref_main, card_index)}")
        card_summary = _format_deck_card_summary(ref_main, card_index)
        if card_summary:
            lines.append("Deste Kart Ozeti (kombo ve alt-tipleri koru):")
            lines.extend(card_summary)
    else:
        lines.append("Mevcut Deste: Kart listesi bulunamadi.")

    # Surum A/B gecmisi
    fam_stats = next(
        (f for f in db.get_summary_stats().get("families") or [] if f["family"] == deck_family),
        None,
    )
    if fam_stats:
        ver_parts = [
            f"{v['version']}: {v['wins']}G/{v['losses']}M ({v['total']} mac)"
            for v in (fam_stats.get("versions") or [])
        ]
        if ver_parts:
            lines.append("Surum Performansi (A/B): " + " | ".join(ver_parts))
    evo_txt = db.format_family_evolution_prompt(db.build_family_evolution(deck_family))
    if evo_txt:
        lines.append("\n" + evo_txt)

    cross = db.get_latest_cross_insight(deck_name=f"{deck_family} (Tum Surumler)")
    if not cross:
        cross = db.get_latest_cross_insight(deck_name=concrete_deck)

    if scope == "coaching":
        recent = db.list_matches(limit=10, deck_family=deck_family)
        if recent:
            lines.append("\nSon 10 Mac Dizini:")
            for r in recent:
                st = r.get("stats") or {}
                dt = (r.get("start_time") or "").replace("T", " ")[:16]
                an = "analizli" if r.get("has_analysis") else "analizsiz"
                lines.append(
                    f"- #{r['id']} | {dt} | {r.get('deck_version')} | {r.get('winner')} ({r.get('end_reason')}) | "
                    f"{r.get('turns')} tur | mana={st.get('mana_status')} | {an}"
                )
        if cross:
            lines.append("\nSon Coklu Mac Ozeti:")
            lines.append(f"- Ana Oneri: {cross.get('one_recommendation', '')}")
            for p in (cross.get("recurring_patterns") or [])[:3]:
                lines.append(f"- Kalip: {p.get('pattern', '')} ({p.get('evidence', '')})")
            lines.append(f"- Deste Sinyali: {cross.get('deck_signal', '')}")
    else:
        if cross and cross.get("deck_signal"):
            lines.append(f"\nMaclardan Cikan Deste Sinyali: {cross.get('deck_signal')}")
        prev_rec = db.get_latest_deck_recommendation(concrete_deck)
        if prev_rec:
            lines.append(f"\nSon Kart Onerisi ({prev_rec.get('deck_name')} • {prev_rec.get('format_name')}):")
            if prev_rec.get("diagnosis"):
                lines.append(f"- Teshis: {prev_rec['diagnosis'][:280]}")
            for t in (prev_rec.get("tiers") or [])[:3]:
                cuts_s = ", ".join(f"-{c['qty']} {c['name']}" for c in (t.get("cuts") or []))
                adds_s = ", ".join(f"+{a['qty']} {a['name']}" for a in (t.get("adds") or []))
                lines.append(f"- [{t.get('tier')}] {cuts_s} -> {adds_s}")

    return "\n".join(lines)


def _build_history_prefix(history: list[dict[str, Any]], max_msgs: int = 8) -> str:
    if not history:
        return ""
    slice_msgs = history[-max_msgs:]
    lines = ["=== ONCEKI SOHBET GECMISI ==="]
    for msg in slice_msgs:
        role_label = "Kullanici" if msg.get("role") == "user" else "Koc"
        content = (msg.get("content") or "").strip()
        if len(content) > 800:
            content = content[:800] + "..."
        lines.append(f"{role_label}: {content}")
    return "\n".join(lines)


def _is_interaction_fresh(iso_ts: str | None) -> bool:
    if not iso_ts:
        return False
    try:
        dt = datetime.fromisoformat(iso_ts.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        age = (datetime.now(timezone.utc) - dt).total_seconds()
        return 0 <= age < INTERACTION_MAX_AGE_SECONDS
    except Exception:
        return False


def _pick_model_candidates() -> list[str]:
    primary = coach.get_strategy_model()
    now = time.monotonic()
    candidates: list[str] = []
    if primary == coach.FALLBACK_MODEL or coach._UNHEALTHY_UNTIL.get(primary, 0.0) <= now:
        candidates.append(primary)
    if coach.FALLBACK_MODEL not in candidates:
        candidates.append(coach.FALLBACK_MODEL)
    return candidates


def _extract_output_text(interaction: Any) -> str:
    txt = getattr(interaction, "output_text", None)
    if txt and str(txt).strip():
        return str(txt).strip()
    parts: list[str] = []
    for step in getattr(interaction, "steps", None) or []:
        if getattr(step, "type", None) in ("text", "message"):
            t = getattr(step, "text", None)
            if t:
                parts.append(str(t))
        for c in getattr(step, "content", None) or []:
            if getattr(c, "type", None) == "text" and getattr(c, "text", None):
                parts.append(str(c.text))
    return "\n".join(parts).strip()


def _extract_function_calls(interaction: Any) -> list[Any]:
    return [
        step
        for step in (getattr(interaction, "steps", None) or [])
        if getattr(step, "type", None) == "function_call"
    ]


def _is_retryable_unavailable(exc: Exception) -> bool:
    if isinstance(exc, (asyncio.TimeoutError, TimeoutError)):
        return True
    msg = str(exc).lower()
    return (
        "503" in msg
        or "service unavailable" in msg
        or "overloaded" in msg
        or "429" in msg
        or "resource_exhausted" in msg
        or "rate limit" in msg
        or "quota" in msg
        or "timed out" in msg
        or "timeout" in type(exc).__name__.lower()
    )


def _unhealthy_cooldown(exc: Exception) -> float:
    low = str(exc).lower()
    is_daily_429 = ("429" in low or "rate limit" in low or "quota" in low or "resource_exhausted" in low) and "per day" in low
    return 1800.0 if is_daily_429 else 600.0


def _is_stale_chain_error(exc: Exception) -> bool:
    msg = str(exc).lower()
    return "404" in msg or "not_found" in msg or "not found" in msg or "invalid_argument" in msg


_FENCED_SWAP_RE = re.compile(
    r"```(?:json|python|javascript|js|ts|tool_code)?\s*propose_deck_swap\s*\(([\s\S]*?)\)\s*;?\s*```",
    re.IGNORECASE,
)
_BARE_SWAP_RE = re.compile(
    r"propose_deck_swap\s*\((\{[\s\S]*?\})\s*\)\s*;?",
    re.IGNORECASE,
)
_SWAP_LEADIN_RE = re.compile(
    r"(?:^|\n)[^\n]*(?:değişiklik takası|degisiklik takasi|resmi takas|resmi değişiklik|arac cagrisi|araç çağrısı)[^\n]*:\s*$",
    re.IGNORECASE,
)


def _rescue_inline_swap_text(
    answer: str,
    ctx: dict[str, Any],
    tool_trace: list[dict[str, Any]],
) -> str:
    """Model metin icine ham `propose_deck_swap({...})` blogu yazarsa onu kurtarir ve metinden temizler."""
    if not answer or "propose_deck_swap" not in answer.lower():
        return answer

    raw_payload: str | None = None
    cleaned = answer

    m = _FENCED_SWAP_RE.search(cleaned)
    if m:
        raw_payload = m.group(1).strip()
        prefix = cleaned[: m.start()].rstrip()
        prefix = _SWAP_LEADIN_RE.sub("", prefix).rstrip()
        cleaned = (prefix + "\n\n" + cleaned[m.end() :].lstrip()).strip()
    else:
        m2 = _BARE_SWAP_RE.search(cleaned)
        if m2:
            raw_payload = m2.group(1).strip()
            prefix = cleaned[: m2.start()].rstrip()
            prefix = _SWAP_LEADIN_RE.sub("", prefix).rstrip()
            cleaned = (prefix + "\n\n" + cleaned[m2.end() :].lstrip()).strip()

    if raw_payload and ctx.get("latest_valid_draft") is None:
        try:
            # Sadece ilk dengeli JSON nesnesini al (sonunda yorum vb. varsa)
            j_start = raw_payload.find("{")
            j_end = raw_payload.rfind("}")
            if j_start != -1 and j_end > j_start:
                parsed = json.loads(raw_payload[j_start : j_end + 1])
                if isinstance(parsed, dict):
                    t_args = dict(parsed)
                    if "cuts" not in t_args and "removals" in t_args:
                        t_args["cuts"] = t_args.pop("removals")
                    if "adds" not in t_args and "additions" in t_args:
                        t_args["adds"] = t_args.pop("additions")
                    t_res = harness_tools.execute_tool("propose_deck_swap", t_args, ctx)
                    summary = harness_tools.summarize_tool_result("propose_deck_swap", t_res)
                    is_err = bool(t_res.get("error")) or not t_res.get("valid", True)
                    tool_trace.append(
                        {
                            "name": "propose_deck_swap",
                            "args": t_args,
                            "summary": summary,
                            "ok": not is_err,
                        }
                    )
                    if is_err and t_res.get("errors"):
                        err_txt = "; ".join(str(e) for e in t_res["errors"][:3])
                        cleaned = (
                            cleaned
                            + f"\n\n⚠ Önerilen taslak doğrulamadan geçemedi: {err_txt}"
                        ).strip()
        except Exception:
            pass

    return cleaned.strip()


def _friendly_error(exc: Exception) -> str:
    msg = str(exc)
    low = msg.lower()
    if "503" in msg or "service unavailable" in low or "overloaded" in low:
        return "Google Gemini API şu an geçici olarak yoğun (503). Biraz bekleyip tekrar dene veya Ayarlar'dan farklı model seç."
    if "429" in msg or "resource_exhausted" in low or "quota" in low:
        return "Gemini API hız/kota sınırına ulaşıldı (429). Kısa bir süre bekleyip tekrar dene."
    if "timed out" in low or "timeout" in type(exc).__name__.lower():
        return "Gemini API yanıt süresi aşıldı. Kısa bir süre sonra tekrar dene."
    return f"Sohbet hatası: {msg}"


def _is_transient_503(exc: Exception) -> bool:
    msg = str(exc).lower()
    return "503" in msg or "service unavailable" in msg or "overloaded" in msg


async def _call_create(client: Any, kwargs: dict[str, Any], candidates: list[str]) -> tuple[Any, str]:
    """Interactions API cagrisini coach._EXECUTOR'u mesgul etmeden dogrudan to_thread ile calistirir."""
    last_exc: Exception | None = None
    for idx, mdl in enumerate(candidates):
        has_fallback = idx + 1 < len(candidates)
        step_timeout = 12.0 if has_fallback else INTERACTION_TIMEOUT_SECONDS
        call_kwargs = dict(kwargs)
        call_kwargs["model"] = mdl
        call_kwargs["timeout"] = step_timeout
        merged_cfg = dict(coach._generation_config(mdl, task="chat"))
        if isinstance(call_kwargs.get("generation_config"), dict):
            merged_cfg.update(call_kwargs["generation_config"])
        if merged_cfg:
            call_kwargs["generation_config"] = merged_cfg
        else:
            call_kwargs.pop("generation_config", None)

        max_tries = 1 if has_fallback else 2
        for attempt in range(max_tries):
            try:
                res = await asyncio.wait_for(
                    asyncio.to_thread(client.interactions.create, **call_kwargs),
                    timeout=step_timeout + 3.0,
                )
                coach._UNHEALTHY_UNTIL.pop(mdl, None)
                db.record_api_call(mdl, "ok", kind="chat")
                return res, mdl
            except Exception as exc:
                last_exc = exc
                db.record_api_call(mdl, coach.classify_api_error(exc), kind="chat")
                if not has_fallback and attempt == 0 and _is_transient_503(exc):
                    await asyncio.sleep(1.5)
                    continue
                if _is_retryable_unavailable(exc):
                    coach._UNHEALTHY_UNTIL[mdl] = time.monotonic() + _unhealthy_cooldown(exc)
                    if has_fallback:
                        break
                raise
    raise RuntimeError(str(last_exc))


async def run_deck_chat_stream(
    deck_family: str,
    concrete_deck: str,
    format_name: str,
    scope: str,
    message: str,
) -> AsyncIterator[dict[str, Any]]:
    """Agentic sohbet akisini SSE event dict'leri olarak uretir."""
    if scope not in ("coaching", "deckbuilder"):
        yield {"type": "error", "message": f"Geçersiz sohbet kapsamı: {scope}"}
        return
    clean_msg = (message or "").strip()
    if not clean_msg:
        yield {"type": "error", "message": "Mesaj boş olamaz."}
        return
    if not coach.get_api_key():
        yield {"type": "error", "message": "Gemini API anahtarı ayarlanmamış. Ayarlar'dan gir."}
        return

    try:
        inv = await asyncio.to_thread(deck_advisor.load_inventory)
        ref_main, detected_fmt = await asyncio.to_thread(deck_advisor._resolve_deck_cards, concrete_deck, inv)
        if not ref_main and deck_family and deck_family != concrete_deck:
            ref_main, detected_fmt = await asyncio.to_thread(deck_advisor._resolve_deck_cards, deck_family, inv)
        target_format = (format_name or detected_fmt or "Standard").strip()
        fmt_rules = await asyncio.to_thread(harness_tools.get_format_rules_cached, target_format, Path(inv["game_dir"]))
        snapshot = await asyncio.to_thread(
            _build_context_snapshot, deck_family, concrete_deck, target_format, scope, inv, ref_main, fmt_rules
        )
    except asyncio.CancelledError:
        return
    except Exception as exc:
        yield {"type": "error", "message": f"Bağlam hazırlanırken hata: {exc}"}
        return

    ctx: dict[str, Any] = {
        "deck_family": deck_family,
        "concrete_deck": concrete_deck,
        "format_name": target_format,
        "scope": scope,
        "inv": inv,
        "ref_main": ref_main,
        "latest_valid_draft": None,
    }

    system_instruction = COACHING_SYSTEM if scope == "coaching" else DECKBUILDER_SYSTEM
    history = db.list_deck_chat_messages(deck_family, scope, limit=12)
    last_assistant = next((m for m in reversed(history) if m.get("role") == "assistant"), None)

    candidates = _pick_model_candidates()
    active_model = candidates[0]
    use_prev_id: str | None = None
    if (
        last_assistant
        and last_assistant.get("interaction_id")
        and last_assistant.get("model") == active_model
        and last_assistant.get("concrete_deck") == concrete_deck
        and _is_interaction_fresh(last_assistant.get("created_at"))
    ):
        use_prev_id = last_assistant["interaction_id"]

    client = coach._make_client()
    tool_trace: list[dict[str, Any]] = []
    gathered_results: list[dict[str, Any]] = []
    interaction = None
    actual_model = active_model
    chain_broken = False

    def _fresh_input() -> str:
        hist_txt = _build_history_prefix(history, max_msgs=8)
        parts = [snapshot]
        if hist_txt:
            parts.append(hist_txt)
        parts.append(f"KULLANICI SORUSU: {clean_msg}")
        return "\n\n".join(parts)

    def _results_replay_input(instruction: str) -> str:
        parts = [snapshot, f"KULLANICI SORUSU: {clean_msg}"]
        if gathered_results:
            parts.append("TOPLANAN ARAC SONUCLARI (TAM):")
            for gr in gathered_results[-6:]:
                raw_json = json.dumps(gr["result"], ensure_ascii=False)
                if len(raw_json) > 4000:
                    raw_json = raw_json[:4000] + "...(kisaltildi)"
                parts.append(f"- {gr['name']}: {raw_json}")
        if ctx.get("latest_valid_draft"):
            parts.append(f"DOGRULANMIS TASLAK: {json.dumps(ctx['latest_valid_draft'], ensure_ascii=False)}")
        parts.append(instruction)
        return "\n\n".join(parts)

    try:
        # Ilk cagri: taze zincir veya onceki interaction_id devami
        if use_prev_id:
            try:
                interaction, actual_model = await _call_create(
                    client,
                    {
                        "previous_interaction_id": use_prev_id,
                        "system_instruction": system_instruction,
                        "tools": harness_tools.TOOL_DECLARATIONS,
                        "input": f"(Guncel aktif surum: {concrete_deck}, format: {target_format})\n\n{clean_msg}",
                    },
                    [active_model],
                )
            except Exception as exc:
                if _is_stale_chain_error(exc):
                    use_prev_id = None
                    interaction = None
                elif _is_retryable_unavailable(exc) and len(candidates) > 1:
                    coach._UNHEALTHY_UNTIL[active_model] = time.monotonic() + _unhealthy_cooldown(exc)
                    candidates = [c for c in candidates if c != active_model]
                    use_prev_id = None
                    interaction = None
                else:
                    raise

        if interaction is None:
            interaction, actual_model = await _call_create(
                client,
                {
                    "system_instruction": system_instruction,
                    "tools": harness_tools.TOOL_DECLARATIONS,
                    "input": _fresh_input(),
                },
                candidates,
            )

        # Tool dongusu (max MAX_TOOL_ROUNDS tur)
        for _round in range(MAX_TOOL_ROUNDS):
            fcalls = _extract_function_calls(interaction)
            if not fcalls:
                break

            result_steps: list[dict[str, Any]] = []
            for fc in fcalls:
                t_name = getattr(fc, "name", "")
                t_id = getattr(fc, "id", "")
                t_args = dict(getattr(fc, "arguments", None) or {})
                yield {"type": "tool_start", "name": t_name, "args": t_args}

                t_res = await asyncio.to_thread(harness_tools.execute_tool, t_name, t_args, ctx)
                summary = harness_tools.summarize_tool_result(t_name, t_res)
                is_err = bool(t_res.get("error")) or (t_name == "propose_deck_swap" and not t_res.get("valid", True))
                trace_item = {
                    "name": t_name,
                    "args": t_args,
                    "summary": summary,
                    "ok": not is_err,
                }
                tool_trace.append(trace_item)
                gathered_results.append({"name": t_name, "args": t_args, "result": t_res})
                yield {"type": "tool_done", **trace_item}

                res_step: dict[str, Any] = {
                    "type": "function_result",
                    "call_id": t_id,
                    "name": t_name,
                    "result": [{"type": "text", "text": json.dumps(t_res, ensure_ascii=False)}],
                }
                if t_res.get("error"):
                    res_step["is_error"] = True
                result_steps.append(res_step)

            is_last_round = _round == MAX_TOOL_ROUNDS - 1
            round_kwargs: dict[str, Any] = {
                "previous_interaction_id": getattr(interaction, "id", None),
                "system_instruction": system_instruction,
                "tools": harness_tools.TOOL_DECLARATIONS,
                "input": result_steps,
            }
            if is_last_round:
                round_kwargs["generation_config"] = {"tool_choice": "none"}

            try:
                interaction, actual_model = await _call_create(client, round_kwargs, [actual_model])
            except Exception as exc:
                if _is_retryable_unavailable(exc) and actual_model != coach.FALLBACK_MODEL:
                    # Ara turda 503/timeout olursa toplanan tam arac sonuclariyla yedek modele gec
                    interaction, actual_model = await _call_create(
                        client,
                        {
                            "system_instruction": system_instruction,
                            "tools": [] if is_last_round else harness_tools.TOOL_DECLARATIONS,
                            "input": _results_replay_input(
                                "Topladigin gercek arac sonuclarina dayanarak kullaniciya net, somut ve kisa Turkce yanitini ver."
                            ),
                        },
                        [coach.FALLBACK_MODEL],
                    )
                    break
                raise

        answer = _extract_output_text(interaction)
        # Tur limiti doldugunda hala function_call / bos yanit geldiyse tools=[] ile son ozet cagir
        if not answer:
            fcalls_left = _extract_function_calls(interaction)
            force_msg = (
                "Arac cagri limiti doldu. Topladigin gercek arac sonuclarina dayanarak "
                "kullaniciya simdi net, somut ve kisa Turkce yanitini ver."
                if fcalls_left
                else "Lutfen kullaniciya net ve kisa Turkce yanitini ver."
            )
            fallback_cands = [actual_model]
            if actual_model != coach.FALLBACK_MODEL:
                fallback_cands.append(coach.FALLBACK_MODEL)
            try:
                interaction, actual_model = await _call_create(
                    client,
                    {
                        "previous_interaction_id": getattr(interaction, "id", None) if not fcalls_left else None,
                        "system_instruction": system_instruction,
                        "tools": [],
                        "input": _results_replay_input(force_msg) if fcalls_left else force_msg,
                    },
                    fallback_cands,
                )
                answer = _extract_output_text(interaction)
            except Exception:
                chain_broken = True
                answer = ""

        if not answer:
            chain_broken = True
            answer = "İlgili araç sonuçlarını topladım ancak özet metin üretilemedi. Sorunu biraz daha daraltarak tekrar sorabilirsin."

        answer = await asyncio.to_thread(_rescue_inline_swap_text, answer, ctx, tool_trace)

        # Asla yarim kalmis requires_action interaction_id kaydetme!
        safe_interaction_id: str | None = None
        if not chain_broken and interaction is not None and not _extract_function_calls(interaction):
            safe_interaction_id = getattr(interaction, "id", None)

        draft = ctx.get("latest_valid_draft")
        if draft:
            yield {"type": "deck_draft", "draft": draft}

        saved = db.save_deck_chat_turn(
            deck_family=deck_family,
            concrete_deck=concrete_deck,
            scope=scope,
            user_message=clean_msg,
            assistant_content=answer,
            tool_trace=tool_trace,
            deck_draft=draft,
            model=actual_model,
            interaction_id=safe_interaction_id,
        )
        yield {
            "type": "done",
            "user_message": saved["user_message"],
            "assistant_message": saved["assistant_message"],
            "tool_trace": tool_trace,
            "deck_draft": draft,
            "model": actual_model,
        }
    except asyncio.CancelledError:
        return
    except Exception as exc:
        yield {"type": "error", "message": _friendly_error(exc)}
