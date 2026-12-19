"""Private, persistent and rate-limited notifications for the PAPER lab.

No network/Telegram calls here. The caller claims a message in durable state
before sending it, so a restart or an ambiguous delivery cannot replay it.
"""
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

ZONE = ZoneInfo("Europe/Berlin")
REPORT_HOUR = 9
OUTAGE_SECONDS = 120
SCAN_STALE_SECONDS = 300
CRITICAL_COOLDOWN = 6 * 3600
LOG_INTERVAL = 15 * 60
MODES = {"daily", "critical", "off"}


def local_time(now):
    return datetime.fromtimestamp(now, ZONE)


def due_date(now):
    local = local_time(now)
    day = local.date() if local.hour >= REPORT_HOUR else local.date() - timedelta(days=1)
    return day.isoformat()


def counters(state, now):
    telemetry = state.get("exit_telemetry", {})
    return {"at": now, "scans": state.get("scans", 0), "errors": state.get("errors", 0),
            "attempts": telemetry.get("attempts", 0), "missing": telemetry.get("missing", 0),
            "books": {name: {"entered": len(b.get("seen", [])), "closed": len(b.get("trades", []))}
                      for name, b in state["books"].items()}}


def ensure(state, now):
    if "notifications" not in state:
        state["notifications"] = {
            "mode": "daily", "baseline": counters(state, now), "last_digest_date": due_date(now),
            "last_digest_at": 0, "last_critical_at": 0, "last_log_at": 0,
            "notified_halts": [n for n, b in state["books"].items() if b.get("halted")],
            "notified_outages": [], "delivery_failures": 0, "runtime_started": now,
        }
    return state["notifications"]


def select_mode(state, mode, now):
    if mode not in MODES:
        raise ValueError("Invalid notification mode")
    n = ensure(state, now)
    if n["mode"] != mode:
        n["mode"] = mode
        # No backlog or surprise report when daily summaries are re-enabled.
        if mode == "daily":
            n["baseline"] = counters(state, now)
            n["last_digest_date"] = due_date(now)
    return n


def mode_text(n):
    descriptions = {"daily": "raport zilnic la 09:00 + incidente critice", "critical": "doar incidente critice", "off": "oprite (comenzile manuale rămân active)"}
    return ("BeerGuy | NOTIFICĂRI PAPER\n"
            f"Mod: {n['mode']} — {descriptions[n['mode']]}\n"
            "Fus orar: Europe/Berlin (CET/CEST). Cotațiile lipsă pe termen scurt nu generează alerte.\n"
            "Incidentele critice sunt grupate, maximum o alertă la 6 ore.\n"
            "/notifications daily | /notifications critical | /notifications off\n"
            "/report — raportul scurt la cerere\n"
            f"Livrări automate nereușite: {n.get('delivery_failures', 0)}")


def delta(current, previous):
    return max(0, current - previous)


def digest(state, snapshot, now, baseline=None):
    """One compact current-state report; unavailable equity is never a loss."""
    n = ensure(state, now)
    base = baseline if baseline is not None else n["baseline"]
    current = counters(state, now)
    rows = {r["name"]: r for r in snapshot["strategies"]}
    start = local_time(base["at"])
    end = local_time(now)
    lines = ["BEERGUY | PAPER ONLY — RAPORT", f"{start:%d.%m %H:%M} → {end:%d.%m %H:%M %Z}"]
    entries = closed = wins = pnl = 0
    details = []
    for name, book in state["books"].items():
        previous = base.get("books", {}).get(name, {})
        added = delta(current["books"][name]["entered"], previous.get("entered", 0))
        all_trades = book.get("trades", [])
        new_trades = all_trades[min(len(all_trades), previous.get("closed", 0)):]
        count = len(new_trades)
        net = sum(t["pnl"] for t in new_trades)
        entries += added
        closed += count
        wins += sum(t["pnl"] > 0 for t in new_trades)
        pnl += net
        row = rows[name]
        if book.get("enabled") or book.get("positions") or added or count:
            eq = "necunoscut" if row["equity"] is None else f"{row['equity']:.2f} USDC ({row['returnPct']:+.2f}%)"
            details.append(f"• {name}{' [OPRITĂ]' if row['halted'] else ''}: {eq} | {count} închise, {net/1e6:+.2f} USDC")
    active = [r for r in rows.values() if r["enabled"] and not r["halted"] and not r.get("archived")]
    if active and any(r["equity"] is None for r in active):
        total = "necunoscut (cotații incomplete)"
    elif active:
        total = f"{sum(r['equity'] for r in active):.2f} USDC"
    else:
        total = "nicio strategie activă"
    attempts = delta(current["attempts"], base.get("attempts", 0))
    missing = delta(current["missing"], base.get("missing", 0))
    lines.extend([f"Portofolii active: {total}",
                  f"Intrări {entries} | închise {closed} | câștigătoare {wins} | P/L realizat {pnl/1e6:+.2f} USDC",
                  *details,
                  f"Scanări {delta(current['scans'],base.get('scans',0))} | erori {delta(current['errors'],base.get('errors',0))}",
                  f"Cotații ieșire {attempts} | lipsă {missing}" + (f" ({missing/attempts:.1%})" if attempts else ""),
                  f"Poziții deschise {sum(r['open'] for r in rows.values())} | evaluări necunoscute {sum(r['unknown'] for r in rows.values())}",
                  "Candidat validat: " + (snapshot.get("candidate") or "niciunul"),
                  "/status • /analysis • /notifications"])
    return "\n".join(lines)


def active_incidents(state, now, n):
    incidents = {}
    for name, book in state["books"].items():
        for mint, pos in book.get("positions", {}).items():
            quote_age = now - pos.get("quoted", pos.get("entered", now))
            if quote_age >= OUTAGE_SECONDS:
                key = f"quote:{name}:{mint}:{pos.get('entered',0)}"
                incidents[key] = f"{name} / {pos.get('symbol','?')}: cotație indisponibilă de {int(quote_age//60)} min."
    if any(b.get("enabled") for b in state["books"].values()):
        last = max(state.get("last_scan") or state.get("started") or n["baseline"]["at"], n.get("runtime_started",0))
        if now-last >= SCAN_STALE_SECONDS:
            incidents["scanner"] = f"Scannerul nu a finalizat o scanare de {int((now-last)//60)} min."
    return incidents


def claim_notification(state, snapshot, now):
    """Claim at most one aggregate message. Persist before attempting delivery."""
    n = ensure(state, now)
    incidents = active_incidents(state, now, n)
    # Resolved incidents are silently cleared; flapping is still rate-limited.
    n["notified_outages"] = [k for k in n["notified_outages"] if k in incidents]
    if n["mode"] == "off":
        return None
    halts = [name for name, b in state["books"].items() if b.get("halted") and name not in n["notified_halts"]]
    fresh = {k: v for k, v in incidents.items() if k not in n["notified_outages"]}
    critical = bool(halts or fresh) and (not n["last_critical_at"] or now-n["last_critical_at"] >= CRITICAL_COOLDOWN)
    today = due_date(now)
    ongoing = any(b.get("enabled") or b.get("positions") for b in state["books"].values())
    daily = (n["mode"] == "daily" and local_time(now).hour >= REPORT_HOUR
             and today > n["last_digest_date"] and ongoing)
    if not critical and not daily:
        return None
    messages = []
    if critical:
        messages.append("BEERGUY | ALERTĂ CRITICĂ — PAPER ONLY\n" + "\n".join(
            [f"• {name}: oprită de limita de risc." for name in halts] + [f"• {v}" for v in fresh.values()])
            + "\nVerifică /status și /positions. Nicio tranzacție reală.")
        n["last_critical_at"] = now
        n["notified_halts"].extend(halts)
        n["notified_outages"].extend(fresh)
    if daily:
        messages.append(digest(state, snapshot, now))
        n["last_digest_date"] = today
        n["last_digest_at"] = now
        n["baseline"] = counters(state, now)
    return {"kind": "critical+daily" if critical and daily else "critical" if critical else "daily", "text": "\n\n".join(messages)}


def operational_summary(snapshot):
    # Only private operational numbers: no token mints, symbols, credentials,
    # chat IDs, headers or wallet information in this log record.
    return {"experiment": snapshot["experiment"], "release": snapshot.get("release"), "scans": snapshot["scans"], "errors": snapshot["errors"],
            "exit_telemetry_v6": snapshot.get("exitTelemetryV6", {}), "candidate": snapshot.get("candidate"),
            "strategies": [{k: r[k] for k in ("name", "equity", "returnPct", "realized", "closed", "wins", "open", "unknown", "enabled", "halted", "archived")}
                           for r in snapshot["strategies"]]}
