"""Arka planda kota dostu (RPM pacing) tam deste raporu calistiricisi ve sure tahmincisi."""
from __future__ import annotations

import asyncio
import math
import time
import uuid
from typing import Any

from app import coach, db, deck_advisor, security

_job: dict[str, Any] | None = None
_task: asyncio.Task | None = None
_cancel_event: asyncio.Event | None = None


def _format_duration_tr(sec: int) -> str:
    s = max(0, int(sec))
    if s <= 0:
        return "< 10 sn"
    if s < 60:
        return f"~{s} sn"
    m, rem = divmod(s, 60)
    if rem == 0:
        return f"~{m} dk"
    return f"~{m} dk {rem} sn"


def _rpm_gap_for_model(model: str) -> float:
    rpm = int(coach.FREE_TIER_LIMITS.get(model, {"rpm": 5})["rpm"])
    return max(2.5, float(math.ceil(60.0 / max(1, rpm)) + 1))


def _avg_step_seconds(model: str, is_strategy: bool = False) -> float:
    gap = _rpm_gap_for_model(model)
    base = 22.0 if is_strategy else 6.0
    return max(gap, base)


def estimate_report_plan(
    deck_name: str | None = None,
    deck_family: str | None = None,
    format_name: str = "Standard",
    limit: int = 10,
    force_deck_rec: bool = False,
    eco_matches: bool = False,
) -> dict[str, Any]:
    deck_filter = deck_name.strip() if deck_name and deck_name.strip() else None
    family_filter = deck_family.strip() if deck_family and deck_family.strip() else None
    fmt = format_name.strip() or "Standard"
    lim = max(1, min(int(limit or 10), 15))

    listed = db.list_matches(limit=lim, deck_name=deck_filter, deck_family=family_filter)
    target_deck = deck_filter or (listed[0]["deck_name"] if listed else None) or family_filter
    cross_label = deck_filter or (f"{family_filter} (Tum Surumler)" if family_filter else None)

    min_matches = int(db.get_setting("min_matches_for_rec", "5") or 5)
    version_match_count = len(db.list_matches(limit=50, deck_name=target_deck)) if target_deck else 0
    should_run_deck_rec = bool(target_deck) and (
        force_deck_rec or min_matches <= 0 or version_match_count >= min_matches
    )

    unanalyzed = [m for m in listed if not m["has_analysis"]]
    has_matches = len(listed) > 0
    total_steps = len(unanalyzed) + (1 if has_matches else 0) + (1 if should_run_deck_rec else 0)

    configured_match_model = coach.get_match_model()
    effective_match_model = coach.FALLBACK_MODEL if eco_matches else configured_match_model
    strategy_model = coach.get_strategy_model()
    strategy_steps = (1 if has_matches else 0) + (1 if should_run_deck_rec else 0)

    est_sec = int(
        len(unanalyzed) * _avg_step_seconds(effective_match_model, is_strategy=False)
        + strategy_steps * _avg_step_seconds(strategy_model, is_strategy=True)
    )
    eco_est_sec = int(
        len(unanalyzed) * _avg_step_seconds(coach.FALLBACK_MODEL, is_strategy=False)
        + strategy_steps * _avg_step_seconds(strategy_model, is_strategy=True)
    )

    quota = coach.get_quota_status()
    model_map = {m["id"]: m for m in quota.get("models") or []}
    match_q = model_map.get(configured_match_model, {})
    match_remaining = max(0, int(match_q.get("rpd_limit", 20)) - int(match_q.get("used_today", 0)))
    match_rpd_limit = int(match_q.get("rpd_limit", 20))

    recommend_eco_matches = (
        configured_match_model != coach.FALLBACK_MODEL
        and len(unanalyzed) >= 2
        and (match_rpd_limit <= 50 or len(unanalyzed) > match_remaining)
    )

    rpd_warning: str | None = None
    if len(unanalyzed) >= 2 and configured_match_model != coach.FALLBACK_MODEL:
        if len(unanalyzed) > match_remaining:
            rpd_warning = (
                f"Free API uyarısı: {len(unanalyzed)} yeni maç var ancak {configured_match_model} için "
                f"kalan günlük tahmin ~{match_remaining} istek. Maçları Flash-Lite ile taraman önerilir."
            )
        elif recommend_eco_matches:
            rpd_warning = (
                f"Free API kullanıyorsunuz ({configured_match_model}: günlük ~{match_rpd_limit} istek). "
                "Tekli maçları yüksek kotalı Flash-Lite (1000/gün) ile analiz etmek hem daha hızlıdır hem kotanızı korur."
            )

    return {
        "deck_name": deck_filter,
        "deck_family": family_filter,
        "format_name": fmt,
        "limit": lim,
        "target_deck": target_deck,
        "cross_label": cross_label,
        "total_steps": total_steps,
        "unanalyzed_count": len(unanalyzed),
        "total_matches": len(listed),
        "should_run_deck_rec": should_run_deck_rec,
        "version_match_count": version_match_count,
        "min_matches": min_matches,
        "match_model": configured_match_model,
        "effective_match_model": effective_match_model,
        "strategy_model": strategy_model,
        "rpm_gap_match": int(_rpm_gap_for_model(effective_match_model)),
        "estimated_seconds": est_sec,
        "estimated_text": _format_duration_tr(est_sec),
        "eco_estimated_seconds": eco_est_sec,
        "eco_estimated_text": _format_duration_tr(eco_est_sec),
        "recommend_eco_matches": recommend_eco_matches,
        "rpd_warning": rpd_warning,
        "listed_ids": [m["id"] for m in listed],
        "unanalyzed_items": [
            {"id": m["id"], "deck_name": m.get("deck_name") or "-", "turns": m.get("turns") or 0}
            for m in unanalyzed
        ],
    }


def _recompute_eta(job: dict[str, Any]) -> None:
    if job.get("status") != "running":
        job["eta_seconds"] = 0
        job["eta_text"] = ""
        return
    rem_steps = max(0, int(job.get("total_steps", 0)) - int(job.get("done_steps", 0)))
    if rem_steps == 0:
        job["eta_seconds"] = 0
        job["eta_text"] = "< 10 sn"
        return
    rem_match = max(0, int(job.get("unanalyzed_count", 0)) - int(job.get("match_done_count", 0)))
    rem_strat = max(0, rem_steps - rem_match)
    match_mdl = job.get("effective_match_model") or coach.get_match_model()
    strat_mdl = job.get("strategy_model") or coach.get_strategy_model()
    eta = int(
        rem_match * _avg_step_seconds(match_mdl, is_strategy=False)
        + rem_strat * _avg_step_seconds(strat_mdl, is_strategy=True)
    )
    job["eta_seconds"] = eta
    job["eta_text"] = _format_duration_tr(eta)


def _append_log(job: dict[str, Any], message: str, level: str = "") -> None:
    logs = job.setdefault("logs", [])
    logs.append({"message": message, "level": level, "ts": time.time()})
    if len(logs) > 60:
        del logs[:-60]


def get_job_status() -> dict[str, Any] | None:
    if _job is None:
        return None
    snap = dict(_job)
    snap["logs"] = list(_job.get("logs") or [])
    _recompute_eta(snap)
    return snap


def cancel_report_job() -> dict[str, Any] | None:
    if _job is None:
        return None
    if _job.get("status") == "running" and _cancel_event is not None:
        _cancel_event.set()
        _job["message"] = "Durduruluyor..."
    return get_job_status()


def dismiss_report_job() -> bool:
    global _job
    if _job is not None and _job.get("status") == "running":
        return False
    _job = None
    return True


def _is_running() -> bool:
    return _task is not None and not _task.done() and _job is not None and _job.get("status") == "running"


async def start_report_job(
    *,
    deck_name: str | None = None,
    deck_family: str | None = None,
    format_name: str = "Standard",
    limit: int = 10,
    force_deck_rec: bool = False,
    eco_matches: bool = False,
    sel_val: str | None = None,
) -> dict[str, Any]:
    global _job, _task, _cancel_event
    if not coach.get_api_key():
        raise ValueError("Gemini API anahtari ayarlanmamis. Ayarlar'dan gir.")
    if _is_running():
        raise RuntimeError("Zaten calisan bir arka plan raporu var.")

    plan = await asyncio.to_thread(
        estimate_report_plan, deck_name, deck_family, format_name, limit, force_deck_rec, eco_matches
    )
    resolved_family = deck_family or (
        db.split_deck_family(plan["target_deck"])[0] if plan["target_deck"] else None
    )
    deck_label = plan["cross_label"] or plan["target_deck"] or resolved_family or "Deste"

    _cancel_event = asyncio.Event()
    _job = {
        "id": uuid.uuid4().hex[:10],
        "status": "running",
        "deck_label": deck_label,
        "deck_family": resolved_family,
        "concrete_deck": plan["target_deck"],
        "sel_val": sel_val or (f"family:{resolved_family}" if resolved_family else ""),
        "format_name": plan["format_name"],
        "eco_matches": bool(eco_matches),
        "effective_match_model": plan["effective_match_model"],
        "strategy_model": plan["strategy_model"],
        "unanalyzed_count": plan["unanalyzed_count"],
        "match_done_count": 0,
        "done_steps": 0,
        "total_steps": plan["total_steps"],
        "pct": 0,
        "stage": "init",
        "message": "Rapor planlandı, başlatılıyor...",
        "pacing_wait_sec": 0,
        "eta_seconds": plan["estimated_seconds"],
        "eta_text": plan["estimated_text"],
        "logs": [],
        "rec_skipped_msg": (
            None
            if plan["should_run_deck_rec"]
            else f"kart önerisi {plan['version_match_count']}/{plan['min_matches']} maç sınırına takıldı"
        ),
        "error": None,
        "started_at": time.time(),
        "finished_at": None,
    }
    rec_txt = (
        "Kart Önerisi"
        if plan["should_run_deck_rec"]
        else f"Kart Önerisi kilitli ({plan['version_match_count']}/{plan['min_matches']} maç)"
    )
    _append_log(
        _job,
        f"Plan: {plan['unanalyzed_count']} yeni maç analizi + "
        f"{'Koçluk Özeti + ' if plan['total_matches'] else ''}{rec_txt} "
        f"(toplam {plan['total_steps']} adım, tahmini {plan['estimated_text']})",
    )
    if eco_matches:
        _append_log(_job, f"⚡ Ekonomik maç modu aktif: {coach.FALLBACK_MODEL}", "log-ok")

    _task = asyncio.create_task(_run_job_coroutine(plan, _cancel_event))
    return get_job_status() or {}


def _update_pct(job: dict[str, Any]) -> None:
    tot = max(1, int(job.get("total_steps", 0)))
    job["pct"] = min(100, round((int(job.get("done_steps", 0)) / tot) * 100))
    _recompute_eta(job)


async def _pace_before(
    model: str,
    last_call_ts: dict[str, float],
    cancel_ev: asyncio.Event,
    step_label: str,
) -> bool:
    """RPM sinirina uymak icin gerekiyorsa bekler; iptal edildiyse False dondurur."""
    prev = last_call_ts.get(model)
    if prev is None:
        return not cancel_ev.is_set()
    gap = _rpm_gap_for_model(model)
    while not cancel_ev.is_set():
        rem = gap - (time.monotonic() - prev)
        if rem <= 0:
            break
        if _job is not None:
            _job["stage"] = "pacing"
            _job["pacing_wait_sec"] = int(math.ceil(rem))
            _job["message"] = f"Free API hız koruması ({int(math.ceil(rem))} sn) — {step_label}"
        await asyncio.sleep(min(0.5, rem))
    if _job is not None:
        _job["pacing_wait_sec"] = 0
    return not cancel_ev.is_set()


async def _run_job_coroutine(plan: dict[str, Any], cancel_ev: asyncio.Event) -> None:
    assert _job is not None
    job = _job
    last_call_ts: dict[str, float] = {}
    match_mdl = plan["effective_match_model"]
    strategy_mdl = plan["strategy_model"]
    listed_ids = plan["listed_ids"]
    target_deck = plan["target_deck"]
    cross_label = plan["cross_label"]
    format_name = plan["format_name"]

    try:
        # 1) Sirali ve RPM-korumali mac analizleri
        unanalyzed = plan["unanalyzed_items"]
        for idx, m in enumerate(unanalyzed, start=1):
            if cancel_ev.is_set():
                break
            label = f"Maç #{m['id']} ({idx}/{len(unanalyzed)})"
            if not await _pace_before(match_mdl, last_call_ts, cancel_ev, label):
                break
            job["stage"] = "match"
            job["message"] = f"Maç analizi ({idx}/{len(unanalyzed)}): #{m['id']} ({m['deck_name']}, {m['turns']} tur)"
            try:
                full_m = await asyncio.to_thread(db.get_match, m["id"])
                if full_m:
                    await asyncio.to_thread(coach.analyze_match, full_m, match_mdl)
                last_call_ts[match_mdl] = time.monotonic()
                job["match_done_count"] += 1
                job["done_steps"] += 1
                _update_pct(job)
                _append_log(job, f"✓ Maç #{m['id']} ({m['deck_name']}) analizi tamamlandı.", "log-ok")
            except Exception as exc:
                last_call_ts[match_mdl] = time.monotonic()
                job["match_done_count"] += 1
                job["done_steps"] += 1
                _update_pct(job)
                _append_log(job, f"⚠ Maç #{m['id']} atlandı: {security.scrub_secrets(str(exc))}", "log-warn")

        if cancel_ev.is_set():
            job["status"] = "cancelled"
            job["stage"] = "cancelled"
            job["message"] = "Durduruldu (biten analizler kaydedildi)."
            _append_log(job, "⏹ Kullanıcı tarafından durduruldu (biten analizler kaydedildi).", "log-warn")
            job["finished_at"] = time.time()
            return

        # 2) Coklu mac koc ozeti
        if listed_ids:
            if not await _pace_before(strategy_mdl, last_call_ts, cancel_ev, "Koçluk Özeti"):
                job["status"] = "cancelled"
                job["stage"] = "cancelled"
                job["message"] = "Durduruldu (biten analizler kaydedildi)."
                _append_log(job, "⏹ Kullanıcı tarafından durduruldu.", "log-warn")
                job["finished_at"] = time.time()
                return
            job["stage"] = "cross"
            job["message"] = f"Deste koçu özeti hazırlanıyor ({len(listed_ids)} maç birleştiriliyor)..."
            full_matches = [fm for mid in listed_ids if (fm := await asyncio.to_thread(db.get_match, mid))]
            await asyncio.to_thread(coach.synthesize_matches, full_matches, None, cross_label)
            last_call_ts[strategy_mdl] = time.monotonic()
            job["done_steps"] += 1
            _update_pct(job)
            _append_log(job, "✓ Deste koçu özeti hazır!", "log-ok")

        if cancel_ev.is_set():
            job["status"] = "cancelled"
            job["stage"] = "cancelled"
            job["message"] = "Durduruldu (biten analizler kaydedildi)."
            _append_log(job, "⏹ Kullanıcı tarafından durduruldu.", "log-warn")
            job["finished_at"] = time.time()
            return

        # 3) 3 kademeli kart onerisi
        if target_deck and plan["should_run_deck_rec"]:
            if not await _pace_before(strategy_mdl, last_call_ts, cancel_ev, "Kart Önerisi"):
                job["status"] = "cancelled"
                job["stage"] = "cancelled"
                job["message"] = "Durduruldu (biten analizler kaydedildi)."
                _append_log(job, "⏹ Kullanıcı tarafından durduruldu.", "log-warn")
                job["finished_at"] = time.time()
                return
            job["stage"] = "deck"
            job["message"] = f"'{target_deck}' için 3 kademeli kart önerisi üretiliyor..."
            await asyncio.to_thread(deck_advisor.generate_deck_recommendations, target_deck, format_name)
            last_call_ts[strategy_mdl] = time.monotonic()
            job["done_steps"] += 1
            _update_pct(job)
            _append_log(job, "✓ 3 kademeli kart önerisi hazır!", "log-ok")
        elif target_deck and not plan["should_run_deck_rec"]:
            _append_log(
                job,
                f"ℹ Kart önerisi atlandı: '{target_deck}' sürümüyle "
                f"{plan['version_match_count']}/{plan['min_matches']} maç oynandı.",
                "log-warn",
            )

        job["status"] = "done"
        job["stage"] = "done"
        job["pct"] = 100
        job["eta_seconds"] = 0
        job["eta_text"] = ""
        job["message"] = "Tam rapor tamamlandı!"
        _append_log(job, "✓ Tam rapor tamamlandı!", "log-ok")
        job["finished_at"] = time.time()
    except asyncio.CancelledError:
        job["status"] = "cancelled"
        job["stage"] = "cancelled"
        job["message"] = "Durduruldu."
        job["finished_at"] = time.time()
    except Exception as exc:
        err_msg = security.scrub_secrets(str(exc))
        job["status"] = "error"
        job["stage"] = "error"
        job["error"] = err_msg
        job["message"] = f"Rapor hatası: {err_msg}"
        _append_log(job, f"Hata: {err_msg}", "log-err")
        job["finished_at"] = time.time()
