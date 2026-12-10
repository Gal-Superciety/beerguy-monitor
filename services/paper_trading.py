"""Simulation only: no wallet, private key or transaction signing."""
import asyncio
import json
import logging
import math
import os
import re
import time
from pathlib import Path
import aiohttp
from telegram.ext import CommandHandler
from config import DATA_DIR, settings
from services import pump_feed
from services.paper_risk import screen

LOG = logging.getLogger(__name__)
API = "https://api.dexscreener.com"
PATH = DATA_DIR / "trading_v2.json"
MINT = re.compile(r"^[1-9A-HJ-NP-Za-km-z]{32,44}$")
ORDER = 5.0
COST = 0.02
FIXED = 0.05

def num(x):
    try:
        n = float(x)
        return n if math.isfinite(n) else 0.0
    except (ValueError, TypeError):
        return 0.0

def fresh():
    return dict(cash=50.0, enabled=False, positions={}, trades=[], seen=[], scanned=0, last_scan=0)

def load():
    if not PATH.exists():
        return fresh()
    state = json.loads(PATH.read_text())
    if not isinstance(state, dict) or not set(fresh()).issubset(state):
        raise ValueError("Invalid paper state")
    return state

def save(state):
    PATH.parent.mkdir(parents=True, exist_ok=True)
    tmp = PATH.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, allow_nan=False, indent=2))
    os.replace(tmp, PATH)

def price(p):
    return num(p.get("priceUsd"))

def liq(p):
    return num((p.get("liquidity") or {}).get("usd"))

def eligible(p, now):
    tx = (p.get("txns") or {}).get("m5") or {}
    b, s = num(tx.get("buys")), num(tx.get("sells"))
    change = num((p.get("priceChange") or {}).get("m5"))
    volume = num((p.get("volume") or {}).get("m5"))
    age = now - num(p.get("pairCreatedAt")) / 1000
    mint = (p.get("baseToken") or {}).get("address", "")
    return (p.get("chainId") == "solana" and bool(MINT.fullmatch(mint))
            and bool(p.get("pairAddress")) and price(p) > 0 and liq(p) >= 20000
            and 300 <= age <= 86400 and b >= 15 and s >= 5
            and b >= 1.3*s and volume >= 1000 and 2 <= change <= 25)

def open_position(state, p, now):
    mint = p["baseToken"]["address"]
    if (mint in state["seen"] or len(state["positions"]) >= 3
            or state["cash"] < ORDER or not eligible(p, now)):
        return None
    pos = dict(mint=mint, pair=p["pairAddress"],
               symbol=str(p["baseToken"].get("symbol", "?"))[:20],
               qty=(ORDER-FIXED)*(1-COST)/price(p), cost=ORDER,
               entered=now, mark=price(p), marked_at=now)
    state["cash"] -= ORDER
    state["positions"][mint] = pos
    state["seen"].append(mint)
    return pos

def net_value(p, mark):
    return max(0.0, p["qty"]*mark*(1-COST)-FIXED)

def close_position(state, mint, mark, reason, now):
    p = state["positions"].pop(mint)
    value = net_value(p, mark)
    state["cash"] += value
    trade = dict(symbol=p["symbol"], mint=mint, proceeds=value,
                 pnl=value-p["cost"], reason=reason, closed=now)
    state["trades"].append(trade)
    return trade

async def get(session, path):
    async with session.get(API+path) as response:
        response.raise_for_status()
        return await response.json()

DISCOVERY_PATHS = ("/token-profiles/latest/v1", "/token-boosts/latest/v1", "/token-boosts/top/v1")
GECKO = "https://api.geckoterminal.com/api/v2/networks/solana/new_pools"

def discovery_mints(items, gecko=False):
    if not isinstance(items,list):
        raise ValueError("Invalid discovery response")
    result=[]
    for item in items:
        if not isinstance(item,dict): continue
        if gecko:
            relation=(item.get("relationships") or {}).get("base_token") or {}
            token=(relation.get("data") or {}).get("id","")
            mint=token.removeprefix("solana_") if isinstance(token,str) and token.startswith("solana_") else ""
        else:
            mint=item.get("tokenAddress","") if item.get("chainId")=="solana" else ""
        if isinstance(mint,str) and MINT.fullmatch(mint): result.append(mint)
    return list(dict.fromkeys(result))

async def discover(session, state):
    async def dex(path):
        return discovery_mints(await get(session,path))
    async def gecko():
        async with session.get(GECKO,params={"page":"1"}) as response:
            response.raise_for_status()
            return discovery_mints((await response.json()).get("data"),True)
    results=await asyncio.gather(*(dex(p) for p in DISCOVERY_PATHS),gecko(),return_exceptions=True)
    names=("profiles","boosts_latest","boosts_top","new_pools")
    live=pump_feed.candidates()
    counts={"pump_stream":len(live)}
    mints=list(state["positions"])
    # Round-robin source results so promoted profiles cannot monopolize discovery.
    lists=[live] if live else []
    for name,result in zip(names,results):
        if isinstance(result,BaseException):
            counts[name]=-1
            LOG.warning("Discovery feed %s unavailable: %s",name,type(result).__name__)
        else:
            counts[name]=len(result)
            lists.append(result)
    if not lists and not mints:
        raise RuntimeError("All discovery feeds unavailable")
    for i in range(max((len(x) for x in lists),default=0)):
        for items in lists:
            if i<len(items) and items[i] not in mints and len(mints)<120:
                mints.append(items[i])
    return mints,counts

async def collect(session,state):
    mints,counts=await discover(session,state)
    pairs=[]
    for i in range(0,len(mints),30):
        result=await get(session,"/tokens/v1/solana/"+",".join(mints[i:i+30]))
        if not isinstance(result,list):
            raise ValueError("Unexpected pairs response")
        pairs.extend(p for p in result if p.get("chainId")=="solana")
    LOG.info("Discovery feed counts: %s | unique mints %s",counts,len(mints))
    return mints,pairs

def equity(state):
    return state["cash"]+sum(net_value(p,p["mark"]) for p in state["positions"].values())

def apply_scan(state, mints, pairs, now, approved=None):
    events = []
    by_pair = {p.get("pairAddress"):p for p in pairs}
    for mint, pos in list(state["positions"].items()):
        p = by_pair.get(pos["pair"])
        if not p or price(p) <= 0 or liq(p) <= 0:
            continue
        mark = price(p)
        pos.update(mark=mark, marked_at=now)
        ratio = net_value(pos, mark)/pos["cost"]-1
        reason = ("stop" if ratio <= -0.10 else "target" if ratio >= 0.20
                  else "timeout" if now-pos["entered"] >= 3600
                  else "low liquidity" if liq(p) < 10000 else None)
        if reason:
            t = close_position(state,mint,mark,reason,now)
            events.append(f"PAPER SELL {t['symbol']} | {t['pnl']:+.2f} USD | {reason}")
    state["scanned"] += len(mints)
    state["last_scan"] = now
    stale = any(now-p["marked_at"] > 120 for p in state["positions"].values())
    if equity(state) <= 40:
        state["enabled"] = False
    if state["enabled"] and not stale and approved is not None:
        for p in sorted(pairs,key=liq,reverse=True):
            if (p.get('baseToken') or {}).get('address') not in approved:
                continue
            pos = open_position(state,p,now)
            if pos:
                events.append(f"PAPER BUY {pos['symbol']} | {ORDER:.2f} USD")
    return events

def report(state):
    now = time.time()
    trades = state["trades"]
    pnl = sum(t["pnl"] for t in trades)
    wins = sum(t["pnl"] > 0 for t in trades)
    stale = sum(now-p["marked_at"] > 120 for p in state["positions"].values())
    return (f"BeerGuy Trading | PAPER ONLY\nEntries: {'ON' if state['enabled'] else 'PAUSED'}"
            f"\nCash: {state['cash']:.2f} USD\nEstimated equity: {equity(state):.2f} USD"
            f"\nRealized P/L: {pnl:+.2f} USD\nClosed: {len(trades)} | Wins: {wins}"
            f"\nOpen: {len(state['positions'])} | Stale: {stale}"
            f"\nToken observations: {state['scanned']} (not unique)"
            f"\nLast successful scan age: {int(now-state['last_scan']) if state['last_scan'] else 'never'}"
            "\nCosts: assumed 2% + 0.05 USD per side. Not executable quotes.")

def authorized(update):
    return (settings.admin_telegram_id > 0 and update.effective_user
            and update.effective_user.id == settings.admin_telegram_id
            and update.effective_chat and update.effective_chat.type == "private")

def register_paper(app):
    lock = asyncio.Lock()
    async def tick(context):
        async with lock:
            try:
                state = load()
                if not state["enabled"] and not state["positions"]:
                    return
                async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=20)) as session:
                    mints,pairs = await collect(session,state)
                    approved = set()
                    checked = set()
                    if state["enabled"]:
                        for p in sorted(pairs, key=liq, reverse=True):
                            if len(checked) >= 5:
                                break
                            if not eligible(p,time.time()):
                                continue
                            mint = p["baseToken"]["address"]
                            if mint in checked or mint in state["seen"]:
                                continue
                            checked.add(mint)
                            ok, reason = await screen(session,mint)
                            if ok:
                                approved.add(mint)
                            else:
                                LOG.info("Paper risk rejected %s: %s",mint,reason)
                events = apply_scan(state,mints,pairs,time.time(),approved)
                save(state)
            except Exception:
                LOG.exception("Paper scan failed; no new paper trades committed")
                return
        if events and settings.admin_telegram_id:
            try:
                await context.bot.send_message(settings.admin_telegram_id,"\n".join(events))
            except Exception:
                LOG.exception("Paper notification failed")

    async def command(update, context):
        if not authorized(update):
            return
        name = update.effective_message.text.split()[0].split("@")[0]
        async with lock:
            try:
                state = load()
                if name in ("/start", "/help"):
                    message = ("BeerGuy Trading — simulation only\n"
                               "/trade_start — enable simulated entries\n"
                               "/trade_pause — pause new entries; monitor exits\n"
                               "/status — balance and results\n"
                               "/positions — open simulated positions\n"
                               "/history — closed trades")
                    await update.effective_message.reply_text(message)
                    return
                if name == "/trade_start":
                    if equity(state) > 40:
                        state["enabled"] = True
                    save(state)
                elif name == "/trade_pause":
                    state["enabled"] = False
                    save(state)
                message = report(state)
                if name == "/positions":
                    message = "\n".join(
                        f"{p['symbol']} | est. P/L {net_value(p,p['mark'])-p['cost']:+.2f} USD | {int(time.time()-p['marked_at'])}s old"
                        for p in state["positions"].values()) or "No open paper positions."
                if name == "/history":
                    message = "\n".join(f"{t['symbol']} | {t['pnl']:+.2f} USD | {t['reason']}" for t in state["trades"][-15:]) or "No closed paper trades."
            except Exception:
                LOG.exception("Paper command failed")
                message = "Paper state unavailable. Inspect logs."
        await update.effective_message.reply_text(message)

    for name in ("start","help","trade_start","trade_pause","status","positions","history"):
        app.add_handler(CommandHandler(name,command))
    if not app.job_queue:
        raise RuntimeError("Trading scheduler unavailable")
    app.job_queue.run_repeating(tick,interval=45,first=5,name="paper_market_scan")
