"""Independent, quote-only experimental portfolios. No swaps or wallets."""
import asyncio
import json
import logging
import os
import time
from dataclasses import dataclass
from secrets import compare_digest
import aiohttp
from aiohttp import web
from telegram.ext import CommandHandler
from config import DATA_DIR, settings
from services.paper_trading import collect, authorized, num, liq, price, MINT, get
from services.paper_risk import screen, rpc_probe, creator_balance
from services import pump_feed, trade_flow, lab_notifications

LOG = logging.getLogger(__name__)
LEGACY_PATH = DATA_DIR / "strategy_lab_v1.json"
PATH = DATA_DIR / "strategy_lab_memecoin_v2.json"
QUOTE_LOCK = asyncio.Lock()
LAST_QUOTE = 0.0
QUOTE_STATS = {}

USDC = "EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v"
URL = "https://api.jup.ag/swap/v2/order"
START = 50_000_000
RESERVE = 50_000
MAX_POS = 3
MAX_QUOTE_AGE = 30


@dataclass(frozen=True)
class Strategy:
    order: int
    target: float
    stop: float
    liquidity: int
    min_age: int
    trailing: float
    min_buys: int
    min_sells: int
    min_volume: int
    min_score: int
    grace: int = 0
    emergency: float = -1.0
    legacy_stop: float = -.08
    trail_activation: float = 0.0

STRATEGIES = {
    "Prudent": Strategy(2_000_000,.15,-.12,20_000,900,.05,12,5,750,65,300,-.20,-.08,.10),
    "Balanced": Strategy(5_000_000,.30,-.12,10_000,300,.10,8,3,400,55),
    "Aggressive": Strategy(10_000_000,.60,-.20,5_000,60,.15,5,2,200,45),
    "Anti-Dump": Strategy(5_000_000,.20,-.15,20_000,600,.05,12,5,750,65,600,-.25,-.08,.12),
    "Fast Momentum": Strategy(5_000_000,.20,-.15,10_000,60,.05,8,3,400,55,300,-.25,-.08,.10),
    "Pullback Recovery": Strategy(5_000_000,.20,-.12,18_000,900,.06,8,3,500,55,600,-.22,-.08,.12),
    "Low Cost Trading": Strategy(5_000_000,.10,-.10,25_000,900,.04,10,3,750,60,600,-.20,-.08,.07),
    "Trend Continuation": Strategy(5_000_000,.15,-.10,25_000,1800,.05,10,3,750,60,900,-.20,-.08,.10),
    "Consolidation Breakout": Strategy(5_000_000,.15,-.10,30_000,1800,.05,10,3,900,60,900,-.22,-.08,.10),
}
TREND_NAME="Trend Continuation"
BREAKOUT_NAME="Consolidation Breakout"

NEW_NAMES=("Pullback Recovery","Low Cost Trading")
ARCHIVE_NAMES=("Prudent","Fast Momentum","Balanced","Aggressive")
V5_NAMES=set(STRATEGIES)-{BREAKOUT_NAME}
V4_NAMES=V5_NAMES-{TREND_NAME}
LEGACY_NAMES=V4_NAMES-set(NEW_NAMES)
LIMIT_ONE=set(NEW_NAMES)|{TREND_NAME,BREAKOUT_NAME}
ENTRY_SINGLE=LIMIT_ONE|{"Anti-Dump"}

def activate_entry_quality(state,now):
    # One-time upgrade, no capital transfers, no wiping losses.
    if state["schema"] in (5,6,7): return
    if state["schema"]!=4: raise ValueError("Unexpected upgrade source")
    running=any(b["enabled"] and not b["halted"] for b in state["books"].values())
    for name in ARCHIVE_NAMES:
        b=state["books"][name]
        b["archived"]=True
        b["enabled"]=False
    for name in NEW_NAMES:
        b=new_book()
        b["enabled"]=running
        b["started"]=now if running else 0
        state["books"][name]=b
    state["schema"]=5
    state["entry_quality_started"]=now
    LOG.info("Entry quality v4 activated; legacy balances retained, new paper books independent")


def activate_trend(state,now):
    if state["schema"] in (6,7): return
    if state["schema"]!=5: raise ValueError("Unexpected upgrade source")
    running=any(b["enabled"] and not b["halted"] and not b.get("archived") for b in state["books"].values())
    b=new_book()
    b.update(enabled=running,started=now if running else 0)
    state["books"][TREND_NAME]=b
    state["schema"]=6
    state["trend_started"]=now
    LOG.info("Trend v5 activated; independent 50 USDC virtual allocation")

def activate_breakout(state,now):
    """One-time paper experiment upgrade; retain all historical and open trades."""
    if state["schema"]==7: return
    if state["schema"]!=6: raise ValueError("Unexpected upgrade source")
    running=any(b["enabled"] and not b["halted"] and not b.get("archived") for b in state["books"].values())
    old=state["books"][TREND_NAME]
    old.update(archived=True,enabled=False)
    b=new_book()
    b.update(enabled=running,started=now if running else 0)
    state["books"][BREAKOUT_NAME]=b
    state["schema"]=7
    state["breakout_started"]=now
    state["exit_telemetry_v6"]={"attempts":0,"missing":0,"max_gap_s":0,"max_latency_s":0}
    LOG.info("Consolidation v6 activated; trend entries archived, old positions continue monitoring")


def new_book():
    return dict(cash=START,enabled=False,halted=False,positions={},
                trades=[],seen=[],peak=START,dd=0.0,curve=[],started=0)

def fresh():
    return dict(schema=4,started=0,last_scan=0,scans=0,errors=0,
                observations={},books={name:new_book() for name in STRATEGIES if name in LEGACY_NAMES})

def load():
    if not PATH.exists():
        state=fresh()
        if LEGACY_PATH.exists():
            previous=json.loads(LEGACY_PATH.read_text())
            if any(b["positions"] for b in previous["books"].values()):
                raise RuntimeError("Legacy open positions require resolution before experiment change")
            for name,b in state["books"].items():
                prior=previous["books"].get(name,previous["books"].get("Balanced",{}))
                b["enabled"]=bool(prior.get("enabled") and not prior.get("halted"))
            if any(b["enabled"] for b in state["books"].values()):
                state["started"]=time.time()
                for b in state["books"].values():
                    if b["enabled"]: b["started"]=state["started"]
        return state
    state=json.loads(PATH.read_text())
    if state.get("schema")==2 and set(state.get("books",{}))==LEGACY_NAMES-{"Anti-Dump","Fast Momentum"}:
        state["schema"]=3
        state["observations"]={}
        for b in state["books"].values(): b.setdefault("started",state["started"])
        b=new_book()
        b["enabled"]=any(x["enabled"] for x in state["books"].values())
        b["started"]=time.time() if b["enabled"] else 0
        state["books"]["Anti-Dump"]=b
    if state.get("schema")==3 and set(state.get("books",{}))==LEGACY_NAMES-{"Fast Momentum"}:
        state["schema"]=4
        b=new_book()
        b["enabled"]=any(x["enabled"] for x in state["books"].values())
        b["started"]=time.time() if b["enabled"] else 0
        state["books"]["Fast Momentum"]=b
    expected={4:LEGACY_NAMES,5:V4_NAMES,6:V5_NAMES,7:set(STRATEGIES)}.get(state.get("schema"))
    if expected is None or set(state.get("books",{}))!=expected:
        raise ValueError("Invalid experiment state")
    return state

def save(state):
    PATH.parent.mkdir(parents=True,exist_ok=True)
    tmp=PATH.with_suffix(".tmp")
    tmp.write_text(json.dumps(state,allow_nan=False))
    os.replace(tmp,PATH)

SOL = "So11111111111111111111111111111111111111112"

def pump_venue(label):
    normalized="".join(c for c in str(label).lower() if c.isalnum())
    return {"pumpfun":"Pump.fun","pumpfunamm":"PumpSwap","pumpswap":"PumpSwap"}.get(normalized)

def route_venue(data, mint):
    # Every leg touching the meme token must use Pump. Only SOL/USDC
    # conversion legs can use another venue.
    venues=set()
    for leg in data.get("routePlan",[]):
        info=leg.get("swapInfo") or {}
        a,b=info.get("inputMint"),info.get("outputMint")
        if not a or not b: return None
        if mint in (a,b):
            venue=pump_venue(info.get("label"))
            if not venue: return None
            venues.add(venue)
        elif not {a,b} <= {SOL,USDC}: return None
    return next(iter(venues)) if len(venues)==1 else None

def token_score(p,cfg):
    tx=(p.get("txns") or {}).get("m5") or {}
    b,s=num(tx.get("buys")),num(tx.get("sells"))
    volume=num((p.get("volume") or {}).get("m5"))
    change=num((p.get("priceChange") or {}).get("m5"))
    # Explainable market-activity score, not a probability or safety rating.
    return round(25*min(1,max(0,liq(p)/cfg.liquidity/2))
        +25*min(1,max(0,volume/cfg.min_volume/3))
        +20*min(1,max(0,b/cfg.min_buys/2))
        +20*min(1,max(0,b/max(1,b+s)))
        +10*min(1,max(0,change/15)))

def rejection(p,cfg,now):
    mint=(p.get("baseToken") or {}).get("address","")
    venue=pump_venue(p.get("dexId"))
    if p.get("chainId")!="solana" or not venue or mint in (USDC,SOL) or not isinstance(mint,str) or not MINT.fullmatch(mint):
        return "not_pump_token"
    age=now-num(p.get("pairCreatedAt"))/1000
    if not cfg.min_age<=age<=86400: return "age"
    if price(p)<=0: return "missing_price"
    # Curve reserves are not interchangeable with AMM TVL. For now require
    # positive indexed liquidity as a conservative proxy for BOTH venues.
    if liq(p)<cfg.liquidity: return "curve_liquidity_proxy" if venue=="Pump.fun" else "pool_liquidity"
    tx=(p.get("txns") or {}).get("m5") or {}
    b,s=num(tx.get("buys")),num(tx.get("sells"))
    if b<cfg.min_buys or s<cfg.min_sells or b<1.1*s: return "buy_sell_activity"
    if num((p.get("volume") or {}).get("m5"))<cfg.min_volume: return "volume"
    if not 1<=num((p.get("priceChange") or {}).get("m5"))<=50: return "momentum"
    if token_score(p,cfg)<cfg.min_score: return "score"
    return None

def observation(p,now):
    tx=(p.get("txns") or {}).get("m5") or {}
    buys,sells=num(tx.get("buys")),num(tx.get("sells"))
    return dict(at=now,price=price(p),liquidity=liq(p),share=buys/max(1,buys+sells),volume=num((p.get("volume") or {}).get("m5")))

def observation_key(p):
    return p.get("pairAddress") or ""

def anti_dump_rejection(p,previous,now):
    if not observation_key(p): return "missing_pair"
    current=observation(p,now)
    if current["share"]<.60: return "sell_pressure"
    if not 1<=num((p.get("priceChange") or {}).get("m5"))<=15: return "overheated_or_weak"
    old=previous.get(observation_key(p))
    if not old or not 45<=now-old["at"]<=180 or old["price"]<=0 or old["liquidity"]<=0:
        return "await_confirmation"
    move=current["price"]/old["price"]-1
    if not 0<=move<=.05: return "price_confirmation"
    if current["liquidity"]<old["liquidity"]*.95: return "liquidity_drop"
    if current["share"]<old["share"]-.05: return "buy_pressure_fading"
    return None

def market_warnings(obs,series,p):
    flags=[]
    if series:
        old=series[-1]
        if old["liquidity"]>0 and obs["liquidity"]<old["liquidity"]*.85:
            flags.append("reported_liquidity_drop")
        if old["price"]>0 and obs["price"]<old["price"]*.90:
            flags.append("rapid_price_drop")
        older=next((x for x in series if obs["at"]-x["at"]>=240),None)
        if older and older["price"]>0 and obs["price"]<older["price"]*.9:
            flags.append("multi_minute_decline")
    tx=(p.get("txns") or {}).get("m5") or {}
    if num(tx.get("sells"))>=10 and obs["share"]<.4:
        flags.append("sell_count_pressure")
    return flags

def prudent_confirmation(p,previous,now):
    old=previous.get(observation_key(p))
    cur=observation(p,now)
    if not old or not 45<=now-old["at"]<=180 or old["price"]<=0 or old["liquidity"]<=0:
        return "await_prudent_confirmation"
    if not 0<=cur["price"]/old["price"]-1<=.04:
        return "prudent_price_confirmation"
    if cur["liquidity"]<old["liquidity"]*.95 or cur["share"]<.55 or cur["share"]<old["share"]-.05:
        return "prudent_flow_confirmation"
    if num((p.get("priceChange") or {}).get("m5"))>15:
        return "prudent_overheated"
    return None

def pullback_confirmation(p,history,now):
    # Only use observations that occurred before the current decision.
    series=sorted((x for x in history.get(observation_key(p),[])
                   if 0<now-x["at"]<=600 and x["price"]>0 and x["liquidity"]>0),
                  key=lambda x:x["at"])
    if len(series)<3 or now-series[-1]["at"]>180 or series[-1]["at"]-series[0]["at"]<90:
        return "await_pullback_history"
    cur=observation(p,now)
    # A local trough after a preceding high, then a confirmed rebound.
    trough=min(range(1,len(series)),key=lambda i:series[i]["price"])
    low=series[trough]
    high=max(series[:trough],key=lambda x:x["price"])
    dip=1-low["price"]/high["price"]
    rebound=cur["price"]/low["price"]-1
    if not .05<=dip<=.12: return "pullback_depth"
    if not .02<=rebound<=.06 or cur["price"]>=high["price"]: return "pullback_rebound"
    if cur["price"]<series[-1]["price"] or cur["share"]<.60 or cur["share"]<low["share"]:
        return "pullback_pressure"
    if min(low["liquidity"],cur["liquidity"])<high["liquidity"]*.95:
        return "pullback_liquidity"
    if not 1<=num((p.get("priceChange") or {}).get("m5"))<=15:
        return "pullback_momentum"
    return None

def trend_confirmation(p,history,now):
    if pump_venue(p.get("dexId"))!="PumpSwap": return "await_migration"
    series=sorted((x for x in history.get(observation_key(p),[])
                   if 0<now-x["at"]<=600 and x["price"]>0 and x["liquidity"]>0),
                   key=lambda x:x["at"])
    if len(series)<3 or now-series[-1]["at"]>180 or now-series[0]["at"]<180:
        return "await_trend_history"
    cur=observation(p,now)
    recent=series[-3:]+[cur]
    if any(y["at"]-x["at"]>180 for x,y in zip(recent,recent[1:])):
        return "trend_history_gap"
    moves=[y["price"]/x["price"]-1 for x,y in zip(recent,recent[1:])]
    if any(m<-.025 or m>.06 for m in moves) or sum(m>0 for m in moves)<2:
        return "trend_unstable"
    total=cur["price"]/recent[0]["price"]-1
    if not .015<=total<=.12: return "trend_weak_or_overheated"
    if min(x["liquidity"] for x in recent)<recent[0]["liquidity"]*.95 or cur["share"]<.60:
        return "trend_liquidity_or_flow"
    if not 1<=num((p.get("priceChange") or {}).get("m5"))<=15:
        return "trend_momentum"
    return None

def consolidation_history(p,history,now):
    return sorted((x for x in history.get(observation_key(p),[])
                   if 0<now-x["at"]<=600 and x["price"]>0 and x["liquidity"]>0
                   and x.get("volume",0)>0),key=lambda x:x["at"])[-6:]


def breakout_confirmation(p,history,now):
    if pump_venue(p.get("dexId"))!="PumpSwap": return "await_migration"
    series=consolidation_history(p,history,now)
    if len(series)<4 or series[-1]["at"]-series[0]["at"]<180 or now-series[-1]["at"]>120:
        return "await_consolidation"
    if any(y["at"]-x["at"]>120 for x,y in zip(series,series[1:])): return "consolidation_gap"
    lo=min(x["price"] for x in series)
    hi=max(x["price"] for x in series)
    if not .015<=hi/lo-1<=.06: return "consolidation_range"
    cur=observation(p,now)
    if not .01<=cur["price"]/hi-1<=.04: return "breakout_price"
    if min(x["liquidity"] for x in series+[cur])<max(x["liquidity"] for x in series)*.95:
        return "breakout_liquidity"
    volumes=sorted(x["volume"] for x in series)
    median=(volumes[(len(volumes)-1)//2]+volumes[len(volumes)//2])/2
    if cur["share"]<.60 or cur["volume"]<1.25*median: return "breakout_flow"
    if not 1<=num((p.get("priceChange") or {}).get("m5"))<=12: return "breakout_momentum"
    return None


def breakout_stop(p,history,now):
    # Freeze this experimental stop at entry; never widen an existing position.
    series=consolidation_history(p,history,now)
    if len(series)<4: return -.10
    width=max(x["price"] for x in series)/min(x["price"] for x in series)-1
    return -min(.14,max(.08,.06+1.5*width))


def strategy_rejection(name,p,cfg,now,previous,history=None):
    reason=rejection(p,cfg,now)
    if not reason and name==BREAKOUT_NAME:
        return breakout_confirmation(p,history or {},now)
    if not reason and name==TREND_NAME:
        return trend_confirmation(p,history or {},now)
    if not reason and name in NEW_NAMES:
        if pump_venue(p.get("dexId"))!="PumpSwap": return "await_migration"
        if name=="Pullback Recovery": return pullback_confirmation(p,history or {},now)
        return prudent_confirmation(p,previous,now)
    if not reason and name=="Prudent":
        return prudent_confirmation(p,previous,now)
    if not reason and name=="Anti-Dump":
        return anti_dump_rejection(p,previous,now)
    return reason

def roundtrip_ok(name,cfg,exit_value):
    limit={BREAKOUT_NAME:.045,TREND_NAME:.05,"Pullback Recovery":.06,"Low Cost Trading":.05,"Anti-Dump":.04,"Fast Momentum":.04,"Prudent":.08}.get(name,-cfg.stop)
    return exit_value/cfg.order-1>-limit

def eligible(p,cfg,now):
    return rejection(p,cfg,now) is None

async def quote_slot():
    global LAST_QUOTE
    async with QUOTE_LOCK:
        await asyncio.sleep(max(0,1.15-(time.monotonic()-LAST_QUOTE)))
        LAST_QUOTE=time.monotonic()

def validated_quote(d,source,dest,amount):
    if (d.get("error") or d.get("errorCode") or d.get("transaction")
            or d.get("inputMint")!=source or d.get("outputMint")!=dest
            or int(d["inAmount"])!=amount or d.get("swapMode")!="ExactIn"
            or not d.get("routePlan")): raise ValueError("Invalid quote")
    out,minimum=int(d["outAmount"]),int(d["otherAmountThreshold"])
    if out<=0 or not 0<minimum<=out: raise ValueError("Invalid output")
    return minimum

def quote_stat(side,reason):
    key=side+":"+reason
    QUOTE_STATS[key]=QUOTE_STATS.get(key,0)+1

def quote_reason(data):
    if not isinstance(data,dict): return "invalid_response"
    if data.get("error") or data.get("errorCode"): return "provider_error"
    if not data.get("routePlan"): return "no_route"
    return "invalid_response"

async def quote(session,source,dest,amount,required_venue=None,with_venue=False,metis_only=False):
    side="sell" if dest==USDC else "buy"
    key=os.getenv("JUPITER_API_KEY","")
    if not key:
        quote_stat(side,"missing_key")
        LOG.warning("Jupiter quote unavailable: missing API key")
        return None
    try:
        await quote_slot()
        params={"inputMint":source,"outputMint":dest,"amount":str(amount),"slippageBps":"100"}
        if metis_only: params["excludeRouters"]="jupiterz,dflow,okx"
        async with session.get(URL,headers={"x-api-key":key},
                               params=params,
                               timeout=aiohttp.ClientTimeout(total=4 if dest==USDC else 6)) as r:
            r.raise_for_status()
            data=await r.json()
            try: minimum=validated_quote(data,source,dest,amount)
            except (ValueError,KeyError,TypeError,AttributeError):
                quote_stat(side,quote_reason(data))
                return None
            if required_venue or with_venue:
                mint=dest if source==USDC else source
                venue=route_venue(data,mint)
                if not venue or (required_venue and venue!=required_venue):
                    quote_stat(side,"venue_mismatch")
                    LOG.info("Paper quote rejected: not requested Pump venue")
                    return None
                if with_venue:
                    quote_stat(side,"metis_ok" if metis_only else "ok")
                    return minimum,venue
            quote_stat(side,"metis_ok" if metis_only else "ok")
            return minimum
    except aiohttp.ClientResponseError as exc:
        quote_stat(side,"http_"+str(exc.status))
        LOG.warning("Jupiter quote HTTP %s", exc.status)
    except (ValueError, KeyError, TypeError):
        quote_stat(side,"invalid_response")
        LOG.warning("Jupiter quote response validation failed")
    except Exception as exc:
        quote_stat(side,"transport_"+type(exc).__name__)
        LOG.warning("Jupiter quote transport failed: %s", type(exc).__name__)
    return None

def unknown_positions(b,now):
    return sum(p.get("value") is None or now-p.get("quoted",0)>MAX_QUOTE_AGE for p in b["positions"].values())

def equity(b):
    # Last observed equity, never a fictional zero price.
    if any(p.get("value") is None for p in b["positions"].values()): return None
    return b["cash"]+sum(p["value"] for p in b["positions"].values())

def all_fresh(state,now):
    return not any(unknown_positions(b,now) for b in state["books"].values())

def enter(b,cfg,mint,symbol,qty,exit_value,now):
    if (not b["enabled"] or b["halted"] or b.get("archived") or mint in b["seen"] or
            len(b["positions"])>=MAX_POS or b["cash"]<cfg.order or
            not qty or exit_value is None): return False
    b["cash"]-=cfg.order
    b["positions"][mint]=dict(symbol=str(symbol)[:20],qty=qty,cost=cfg.order,entry_exit_value=exit_value,
                              value=exit_value,entered=now,quoted=now,peak_value=max(cfg.order,exit_value))
    if cfg.grace:
        b.setdefault("adaptive_started",now)
        b["positions"][mint]["policy"]=dict(version="adaptive-v3",grace=cfg.grace,stop=cfg.stop,
            emergency=cfg.emergency,legacy_stop=cfg.legacy_stop,trail_activation=cfg.trail_activation)
    b["seen"].append(mint)
    return True

def mark(b,cfg,mint,out,now):
    p=b["positions"][mint]
    p["last_attempt"]=now
    if out is None:
        if p.get("value") is not None: p["last_known_value"]=p["value"]
        p["value"]=None
        p["quote_failures"]=p.get("quote_failures",0)+1
        return None
    value=max(0,out-RESERVE)
    peak=max(p.get("peak_value",p["cost"]),value)
    p.update(value=value,quoted=now,peak_value=peak,last_known_value=value,quote_failures=0)
    ratio=round(value/p["cost"]-1,10)
    age=now-p["entered"]
    policy=p.get("policy",{})
    legacy_stop=policy.get("legacy_stop",cfg.legacy_stop if cfg.grace else cfg.stop)
    legacy_trailing=peak>=p["cost"]*(1+cfg.trailing) and value<=peak*(1-cfg.trailing)
    baseline=("stop" if ratio<=legacy_stop else "target" if ratio>=cfg.target
              else "trailing" if legacy_trailing else "timeout" if age>=3600 else None)
    if policy.get("version")=="adaptive-v3":
        if baseline and "baseline_exit" not in p:
            p["baseline_exit"]=dict(at=now,value=value,reason=baseline)
        trailing=peak>=p["cost"]*(1+policy["trail_activation"]) and value<=peak*(1-cfg.trailing)
        reason=("emergency_stop" if ratio<=policy["emergency"] else "target" if ratio>=cfg.target
                else "trailing" if trailing else "stop" if age>=policy["grace"] and ratio<=policy["stop"]
                else "timeout" if age>=3600 else None)
    else:
        reason=baseline
    if not reason: return None
    trade=dict(mint=mint,symbol=p["symbol"],pnl=value-p["cost"],
               cost=p["cost"],proceeds=value,closed=now,reason=reason,
               entered=p.get("entered"),entry_exit_value=p.get("entry_exit_value"),
               policy=policy.get("version","legacy"),baseline_exit=p.get("baseline_exit"),qty=p["qty"],
               max_quote_gap=p.get("max_quote_gap",0),missing_quotes=p.get("missing_quotes",0),
               venue=p.get("venue","legacy"),exit_venue=p.get("exit_venue","legacy"))
    b["cash"]+=value
    del b["positions"][mint]
    b["trades"].append(trade)
    return trade

def sample(b,now):
    # Preserve old drawdown/halts for audit, but do not update confirmed
    # drawdown or chart from unavailable or stale quotes.
    b.setdefault("legacy_dd",b["dd"])
    b.setdefault("verified_dd",0.0)
    if unknown_positions(b,now): return
    value=equity(b)
    b["peak"]=max(b["peak"],value)
    b["verified_dd"]=max(b["verified_dd"],1-value/b["peak"])
    b["dd"]=max(b["dd"],b["verified_dd"])
    if value<=40_000_000 or b["verified_dd"]>=.20:
        b["halted"]=True
        b["enabled"]=False
    if not b["curve"] or now-b["curve"][-1][0]>=300:
        b["curve"].append([now,value/1e6])
        b["curve"]=b["curve"][-10000:]

def snapshot(state,now=None):
    now=now or time.time()
    rows=[]
    for name,b in state["books"].items():
        cfg=STRATEGIES[name]
        pnls=[t["pnl"] for t in b["trades"]]
        gains=sum(x for x in pnls if x>0)
        losses=-sum(x for x in pnls if x<0)
        pf=gains/losses if losses else None
        unknown=unknown_positions(b,now)
        value=None if unknown else equity(b)
        known_floor=b["cash"]+sum(p["value"] for p in b["positions"].values()
                                 if p.get("value") is not None and now-p.get("quoted",0)<=MAX_QUOTE_AGE)
        began=b.get("started",state["started"])
        phase=[t for t in b["trades"] if t.get("policy")=="adaptive-v3"]
        phase_pnl=sum(t["pnl"] for t in phase)
        phase_gains=sum(t["pnl"] for t in phase if t["pnl"]>0)
        phase_losses=-sum(t["pnl"] for t in phase if t["pnl"]<0)
        phase_ok=(not cfg.grace or (len(phase)>=300 and b.get("adaptive_started",0)>0
                  and now-b["adaptive_started"]>=30*86400 and phase_pnl>0
                  and phase_losses>0 and phase_gains/phase_losses>=1.5))
        valid=bool(not b.get("archived") and phase_ok and began and now-began>=30*86400
                   and len(pnls)>=300 and gains-losses>0 and value is not None and value>START
                   and pf is not None and pf>=1.5 and b["dd"]<.15 and not unknown
                   and not b["halted"] and state["last_scan"] and now-state["last_scan"]<180)
        rows.append(dict(name=name,started=began,cash=b["cash"]/1e6,equity=None if value is None else value/1e6,knownFloor=known_floor/1e6,
                         realized=sum(pnls)/1e6,returnPct=None if value is None else (value/START-1)*100,
                         policy="adaptive-v3" if cfg.grace else "legacy",graceSec=cfg.grace,emergencyStop=cfg.emergency*100 if cfg.grace else None,
                         phaseClosed=len(phase),phaseRealized=phase_pnl/1e6,
                         closed=len(pnls),wins=sum(x>0 for x in pnls),
                         winRate=100*sum(x>0 for x in pnls)/len(pnls) if pnls else None,
                         profitFactor=pf,drawdown=b["dd"]*100,verifiedDrawdown=b.get("verified_dd",0)*100,legacyDrawdown=b.get("legacy_dd",b["dd"])*100,open=len(b["positions"]),
                         unknown=unknown,enabled=b["enabled"],halted=b["halted"],archived=b.get("archived",False),qualified=valid,
                         order=cfg.order/1e6,target=cfg.target*100,stop=cfg.stop*100,
                         liquidity=cfg.liquidity,minAge=cfg.min_age,trailing=cfg.trailing*100,minScore=cfg.min_score,curve=b["curve"][-288:],
                         recent=[dict(symbol=t["symbol"],pnl=t["pnl"]/1e6,reason=t["reason"],closed=t["closed"],venue=t.get("venue","legacy"),exitVenue=t.get("exit_venue","legacy"))
                                 for t in b["trades"][-10:]][::-1]))
    rows.sort(key=lambda r:r["returnPct"] if r["returnPct"] is not None else -float("inf"),reverse=True)
    return dict(mode="paper",release="notification-v7",notificationMode=state.get("notifications",{}).get("mode","daily"),experiment={7:"consolidation-v6",6:"trend-confirmed-v5",5:"entry-quality-v4"}.get(state.get("schema"),"memecoin-v2"),started=state["started"],lastScan=state["last_scan"],
                scans=state["scans"],errors=state["errors"],strategies=rows,
                diagnostics=state.get("diagnostics",{}),
                pumpStream=dict(pump_feed.status),exitTelemetry=state.get("exit_telemetry",{}),exitTelemetryV6=state.get("exit_telemetry_v6",{}),fastTelemetry=state.get("fast_telemetry",{}),quoteDiagnostics=dict(QUOTE_STATS),entryCostStats=state.get("entry_cost_stats",{}),
                candidate=next((r["name"] for r in rows if r["qualified"]),None),
                marketScope="Pump.fun and PumpSwap; SOL/USDC bridge allowed",
                criteria=dict(days=30,closed=300,profitFactor=1.5,maxDrawdown=15),
                quoteSource="Jupiter V2 quote-only; 1% slippage threshold + 0.05 USDC reserve per side")

RECOVERY_MINUTES=(5,10,15,30,60,120)
RECOVERY_WINDOW=90

async def recovery_probe(state,session,now):
    # Recovery observations never take priority over a due or unknown exit.
    if any(p.get("value") is None or now-p.get("quoted",0)>7
           for b in state["books"].values() for p in b["positions"].values()): return
    due=[]
    for b in state["books"].values():
        for t in b["trades"]:
            if t.get("policy")!="adaptive-v3" or t["pnl"]>=0 or not t.get("qty"): continue
            samples=t.setdefault("recovery",{})
            for minute in RECOVERY_MINUTES:
                key=str(minute)
                if key in samples: continue
                age=now-t["closed"]-minute*60
                if age>RECOVERY_WINDOW:
                    samples[key]=dict(status="missed")
                elif age>=0:
                    due.append((t["closed"]+minute*60,t,key))
    if not due: return
    _,t,key=min(due,key=lambda x:x[0])
    try:
        quoted=await asyncio.wait_for(recover_exit_quote(session,t["mint"],{"qty":t["qty"]}),timeout=4)
    except asyncio.TimeoutError:
        quoted=None
    at=time.time()
    if quoted:
        value=max(0,quoted[0]-RESERVE)
        t["recovery"][key]=dict(status="observed",at=at,value=value,pnl=value-t["cost"])
    else:
        t["recovery"][key]=dict(status="unavailable",at=at)

async def bounded_entry_quote(session,source,dest,amount,venue,deadline):
    # Try the normal router then Metis, within the shared discovery deadline.
    for metis in (False,True):
        remaining=deadline-time.monotonic()
        if remaining<=0: return None
        try:
            result=await asyncio.wait_for(quote(session,source,dest,amount,required_venue=venue,
                                                metis_only=metis),timeout=remaining)
        except asyncio.TimeoutError:
            return None
        if result is not None: return result
    return None

async def recover_exit_quote(session,mint,position):
    # Same venue rules; prefer the last router that actually worked.
    preferred=bool(position.get("exit_metis"))
    deadline=time.monotonic()+7.5
    for use_metis in (preferred,not preferred):
        remaining=deadline-time.monotonic()
        if remaining<=0: break
        try:
            result=await asyncio.wait_for(quote(session,mint,USDC,position["qty"],
                            with_venue=True,metis_only=use_metis),timeout=min(3.75,remaining))
        except asyncio.TimeoutError:
            result=None
        if result is not None:
            position["exit_metis"]=use_metis
            return result
    return None

async def monitor_exits(state,session):
    events=[]
    telemetry=state.setdefault("exit_telemetry",{"attempts":0,"missing":0,"max_gap_s":0,"max_latency_s":0})
    # Global oldest-attempt priority; avoid one strategy monopolizing exit quotes.
    pending=sorted([(name,b,mint,p) for name,b in state["books"].items()
                    for mint,p in b["positions"].items()],key=lambda row:row[3].get("last_attempt",0))
    # Identical virtual holdings share a single executable-size quote within this cycle.
    # Limit concurrent outward requests; the provider-wide quote slot still applies.
    cache={}
    semaphore=asyncio.Semaphore(2)
    async def fetch(mint,p):
        async with semaphore:
            request_at=time.monotonic()
            if p.get("venue"):
                result=await recover_exit_quote(session,mint,p)
            else:
                value=await quote(session,mint,USDC,p["qty"])
                result=(value,None) if value is not None else None
            return result,time.monotonic()-request_at,p.get("exit_metis"),time.time()
    for _,_,mint,p in pending:
        key=(mint,p["qty"],bool(p.get("venue")))
        if key not in cache: cache[key]=asyncio.create_task(fetch(mint,p))
    try:
        await asyncio.gather(*cache.values())
    finally:
        for task in cache.values():
            if not task.done(): task.cancel()
        await asyncio.gather(*cache.values(),return_exceptions=True)
    for name,b,mint,p in pending:
        cfg=STRATEGIES[name]
        previous_failures=p.get("quote_failures",0)
        quoted,latency,prefer,quote_at=cache[(mint,p["qty"],bool(p.get("venue")))].result()
        gap=max(0,quote_at-p.get("quoted",0))
        out=quoted[0] if quoted else None
        if quoted and quoted[1]:
            p["exit_venue"]=quoted[1]
            p["exit_metis"]=bool(prefer)
        for stats in (telemetry,state.get("exit_telemetry_v6")):
            if stats is None: continue
            stats["attempts"]+=1
            stats["missing"]+=int(out is None)
            stats["max_gap_s"]=max(stats["max_gap_s"],round(gap,2))
            stats["max_latency_s"]=max(stats["max_latency_s"],round(latency,2))
        p["max_quote_gap"]=max(p.get("max_quote_gap",0),round(gap,2))
        p["missing_quotes"]=p.get("missing_quotes",0)+int(out is None)
        t=mark(b,cfg,mint,out,quote_at)
        LOG.info("Paper exit quote: %s %s gap=%.1fs available=%s",name,mint,gap,out is not None)
        if out is None and previous_failures==0:
            events.append(f"{name} QUOTE UNAVAILABLE {p['symbol']} | new entries blocked | PAPER")
        if out is not None and previous_failures:
            events.append(f"{name} QUOTE RESTORED {p['symbol']} | prior gap {gap:.0f}s | PAPER")
        if t: events.append(f"{name} SELL {t['symbol']} {t['pnl']/1e6:+.2f} USDC ({t['pnl']/t['cost']:+.2%}) | {t['reason']} | PAPER\nhttps://dexscreener.com/solana/{mint}")
    for b in state["books"].values(): sample(b,time.time())
    return events


async def discover(state,session):
    events=[]
    union={m:p for b in state["books"].values() for m,p in b["positions"].items()}
    if time.time()-state["last_scan"]<60 or not any(b["enabled"] for b in state["books"].values()):
        return events
    # Bound total discovery/entry I/O so the serialized exit worker cannot be starved.
    deadline=time.monotonic()+(6 if union else 15)
    # Discovery can maintain market history even when an exit is missing.
    # New purchases still require fresh portfolio valuations.
    entry_allowed=all_fresh(state,time.time()) and not any(time.time()-p.get("quoted",0)>10 for b in state["books"].values() for p in b["positions"].values())
    try:
        mints,pairs=await asyncio.wait_for(collect(session,{"positions":union}),timeout=min(4 if union else 10,max(.01,deadline-time.monotonic())))
    except Exception as exc:
        state["errors"]+=1
        LOG.warning("Discovery deferred: %s",type(exc).__name__)
        return events
    pump_pairs=sum(pump_venue(p.get("dexId")) is not None for p in pairs)
    risk_pass=entry_quotes=exit_quotes=0
    rejected={name:{} for name in STRATEGIES}
    previous=state.get("observations",{})
    observed_at=time.time()
    history=state.get("market_history",{})
    market_flags={}
    for p in pairs:
        key=observation_key(p)
        if not key or not pump_venue(p.get("dexId")) or price(p)<=0: continue
        obs=observation(p,observed_at)
        series=[x for x in history.get(key,[]) if observed_at-x["at"]<=900][-14:]
        flags=market_warnings(obs,series,p)
        if flags: market_flags[key]=flags
        history[key]=series+[obs]
    state["market_history"]={k:v for k,v in history.items() if v and observed_at-v[-1]["at"]<=900}
    state["observations"]={observation_key(p):observation(p,observed_at) for p in pairs
                           if pump_venue(p.get("dexId")) and observation_key(p) and price(p)>0}
    for p in pairs:
        if not pump_venue(p.get("dexId")): continue
        for name,b in state["books"].items():
            if name=="Fast Momentum" or b.get("archived") or not b["enabled"] or b["halted"]: continue
            cfg=STRATEGIES[name]
            reason=strategy_rejection(name,p,cfg,observed_at,previous,history) or "preliminary_pass"
            rejected[name][reason]=rejected[name].get(reason,0)+1
    # Bound entry work, prefer candidates with stronger activity scores.
    flow_checks=flow_unknown=flow_rejections=0
    checked=set()
    active=[(n,STRATEGIES[n]) for n,b in state["books"].items() if n!="Fast Momentum" and b["enabled"] and not b["halted"] and not b.get("archived")]
    for p in sorted(pairs if entry_allowed else [],key=lambda p:max((token_score(p,cfg) for n,cfg in active if not strategy_rejection(n,p,cfg,observed_at,previous,history)),default=-1),reverse=True):
        if time.monotonic()>deadline or not all_fresh(state,time.time()): break
        mint=(p.get("baseToken") or {}).get("address","")
        if mint in checked: continue
        candidates=[(n,b,STRATEGIES[n]) for n,b in state["books"].items()
                    if n!="Fast Momentum" and b["enabled"] and not b["halted"] and not b.get("archived") and mint not in b["seen"]
                    and len(b["positions"])<(1 if n in ENTRY_SINGLE else MAX_POS) and b["cash"]>=STRATEGIES[n].order
                    and all(x["value"] is not None and time.time()-x["quoted"]<=180 for x in b["positions"].values())
                    and not strategy_rejection(n,p,STRATEGIES[n],observed_at,previous,history)]
        if not candidates: continue
        flags=market_flags.get(observation_key(p),[])
        if flags:
            for n,_,_ in candidates:
                for flag in flags: rejected[n][flag]=rejected[n].get(flag,0)+1
            continue
        if len(checked)>=5: break
        checked.add(mint)
        try:
            ok,reason=await asyncio.wait_for(screen(session,mint),timeout=max(.01,deadline-time.monotonic()))
        except asyncio.TimeoutError:
            break
        if not ok:
            for n,_,_ in candidates:
                key="risk:"+reason
                rejected[n][key]=rejected[n].get(key,0)+1
            LOG.info("Paper risk reject: %s",reason)
            continue
        risk_pass+=1
        if time.monotonic()>=deadline or not all_fresh(state,time.time()): break
        # Indexed trades are evidence of recent activity, not a complete feed.
        try:
            flow=await asyncio.wait_for(trade_flow.inspect(session,p.get("pairAddress"),mint,liq(p)),timeout=max(.01,deadline-time.monotonic()))
        except asyncio.TimeoutError:
            break
        if flow is None or not flow["count"]:
            flow_unknown+=1
        else:
            flow_checks+=1
            if flow["flags"]:
                flow_rejections+=1
                for n,_,_ in candidates:
                    for flag in flow["flags"]: rejected[n][flag]=rejected[n].get(flag,0)+1
                LOG.info("Indexed trade warning %s %s",mint,flow["flags"])
                continue
        creator=pump_feed.creators.get(mint)
        if creator and time.monotonic()<deadline and all_fresh(state,time.time()):
            try:
                balance=await asyncio.wait_for(creator_balance(session,mint,creator),timeout=min(4,max(.01,deadline-time.monotonic())))
                old=state.get("creator_observations",{}).get(mint)
                state.setdefault("creator_observations",{})[mint]={"at":time.time(),"balance":balance}
                if old and balance<old["balance"]:
                    for n,_,_ in candidates:
                        rejected[n]["creator_balance_decrease"]=rejected[n].get("creator_balance_decrease",0)+1
                    continue
            except Exception:
                LOG.info("Creator balance unavailable")
        quote_cache={}
        for n,b,cfg in candidates:
            if time.monotonic()>deadline or not all_fresh(state,time.time()): break
            venue=pump_venue(p.get("dexId"))
            cache_key=(cfg.order,venue)
            cached=quote_cache.get(cache_key)
            if cached and time.monotonic()-cached[2]<=3:
                qty,exit_quote,_=cached
            else:
                qty=await bounded_entry_quote(session,USDC,mint,cfg.order-RESERVE,venue,deadline)
                if not qty:
                    rejected[n]["buy_quote"]=rejected[n].get("buy_quote",0)+1
                    continue
                entry_quotes+=1
                exit_quote=await bounded_entry_quote(session,mint,USDC,qty,venue,deadline)
                if exit_quote is None:
                    rejected[n]["sell_quote"]=rejected[n].get("sell_quote",0)+1
                    continue
                exit_quotes+=1
                quote_cache[cache_key]=(qty,exit_quote,time.monotonic())
            if time.monotonic()>deadline or not all_fresh(state,time.time()): break
            exit_value=max(0,exit_quote-RESERVE)
            stats=state.setdefault("entry_cost_stats",{}).setdefault(n,dict(samples=0,accepted=0,drag_sum=0))
            stats["samples"]+=1
            stats["drag_sum"]+=cfg.order-exit_value
            if not roundtrip_ok(n,cfg,exit_value):
                rejected[n]["roundtrip_cost"]=rejected[n].get("roundtrip_cost",0)+1
                continue
            if enter(b,cfg,mint,p["baseToken"].get("symbol","?"),qty,exit_value,time.time()):
                stats["accepted"]+=1
                if n==BREAKOUT_NAME:
                    b["positions"][mint]["policy"]["stop"]=breakout_stop(p,history,observed_at)
                b["positions"][mint]["venue"]=venue
                b["positions"][mint]["score"]=token_score(p,cfg)
                events.append(f"{n} {venue} BUY {p['baseToken'].get('symbol','?')} {cfg.order/1e6:.2f} USDC | score {token_score(p,cfg)} | roundtrip {(exit_value/cfg.order-1):+.2%} | PAPER\nhttps://dexscreener.com/solana/{mint}")
            sample(b,time.time())
    state["creator_observations"]={k:v for k,v in state.get("creator_observations",{}).items() if time.time()-v["at"]<=86400}
    state["last_scan"]=time.time()
    state["scans"]+=1
    state["diagnostics"]=dict(entry_blocked_by_valuation=not entry_allowed,mints=len(mints),pairs=len(pairs),pump_pairs=pump_pairs,risk_checked=len(checked),risk_pass=risk_pass,entry_quotes=entry_quotes,exit_quotes=exit_quotes,events=len(events),rejected=rejected,market_warnings=sum(len(v) for v in market_flags.values()),creator_observed=len(state.get("creator_observations",{})),flow_checks=flow_checks,flow_unknown=flow_unknown,flow_rejections=flow_rejections)
    LOG.info("Paper scan #%s: %s",state["scans"],state["diagnostics"])
    return events


async def scan(state,session):
    # Compatibility wrapper for callers/tests; production schedules these separately.
    events=await monitor_exits(state,session)
    if any(b["positions"] for b in state["books"].values()) or events: save(state)
    events.extend(await discover(state,session))
    if not events: await recovery_probe(state,session,time.time())
    return events


FAST_NAME="Fast Momentum"
FAST_BUDGET=5.0
FAST_INTERVAL=10
FAST_MAX_EVENT_AGE=300
FAST_MAX_OPEN=1

def fast_candidate(state,now):
    b=state["books"][FAST_NAME]
    if not b["enabled"] or b["halted"] or b["positions"] or b["cash"]<STRATEGIES[FAST_NAME].order:
        return None
    if not pump_feed.status.get("connected") or not all_fresh(state,now):
        return None
    # Reserve capacity for exits in all portfolios.
    if any(now-p.get("quoted",0)>5 for book in state["books"].values() for p in book["positions"].values()):
        return None
    if now-state.get("fast_last_attempt",0)<FAST_INTERVAL: return None
    recent=state.get("fast_seen",{})
    # Prioritize migrations: newly launched curve vaults often dominate supply.
    ordered=sorted(pump_feed.events.items(),key=lambda item:(item[1][1]=="migration",item[1][0]),reverse=True)
    for mint,(at,kind) in ordered:
        age=now-at
        if age<0 or age>FAST_MAX_EVENT_AGE or (kind=="create" and age<60): continue
        if mint in b["seen"] or now-recent.get(mint,0)<90: continue
        return mint,at,kind
    return None

async def fast_market(session,mint):
    rows=await get(session,"/tokens/v1/solana/"+mint)
    if not isinstance(rows,list): raise ValueError("Invalid market response")
    return [p for p in rows if isinstance(p,dict) and (p.get("baseToken") or {}).get("address")==mint]

async def fast_scan(state,session):
    now=time.time()
    candidate=fast_candidate(state,now)
    if not candidate: return []
    mint,event_at,kind=candidate
    state["fast_last_attempt"]=now
    recent=state.setdefault("fast_seen",{})
    state["fast_seen"]={k:v for k,v in recent.items() if now-v<=FAST_MAX_EVENT_AGE}
    state["fast_seen"][mint]=now
    telemetry=state.setdefault("fast_telemetry",{"attempts":0,"entries":0,"reasons":{},"maxDecisionSec":0})
    telemetry["attempts"]+=1
    started=time.monotonic()
    def finish(reason):
        elapsed=round(time.monotonic()-started,3)
        telemetry["lastDecisionSec"]=elapsed
        telemetry["lastEventAgeSec"]=round(time.time()-event_at,2)
        telemetry["maxDecisionSec"]=max(telemetry["maxDecisionSec"],elapsed)
        reasons=telemetry["reasons"]
        reasons[reason]=reasons.get(reason,0)+1
        LOG.info("Fast paper decision %s %s %.3fs",mint,reason,elapsed)
        return []
    cfg=STRATEGIES[FAST_NAME]
    b=state["books"][FAST_NAME]
    async def evaluate():
        # Market data and required on-chain security screening independently.
        market,risk=await asyncio.gather(fast_market(session,mint),screen(session,mint),return_exceptions=True)
        if isinstance(risk,BaseException): return finish("risk_exception")
        if not risk[0]:
            detail=telemetry.setdefault("riskReasons",{})
            detail[risk[1]]=detail.get(risk[1],0)+1
            LOG.info("Fast risk detail %s",risk[1])
            return finish("risk_rejected_or_unknown")
        if isinstance(market,BaseException): return finish("market_unavailable")
        eligible_pairs=[]
        for p in market:
            why=rejection(p,cfg,time.time())
            if why:
                filters=telemetry.setdefault("marketReasons",{})
                filters[why]=filters.get(why,0)+1
                continue
            if num((p.get("priceChange") or {}).get("m5"))>20: continue
            if observation(p,time.time())["share"]<.60: continue
            history=state.get("market_history",{}).get(observation_key(p),[])
            if market_warnings(observation(p,time.time()),history,p): continue
            eligible_pairs.append(p)
        if not eligible_pairs: return finish("no_eligible_indexed_pair")
        p=max(eligible_pairs,key=liq)
        venue=pump_venue(p.get("dexId"))
        if not all_fresh(state,time.time()): return finish("exit_priority")
        # Indexed whale check and buy quote can overlap. No missing-risk bypass.
        flow,qty=await asyncio.gather(trade_flow.inspect(session,p.get("pairAddress"),mint,liq(p)),
                      quote(session,USDC,mint,cfg.order-RESERVE,required_venue=venue))
        if flow and flow["flags"]: return finish("indexed_sell_warning")
        if not qty: return finish("buy_quote_missing")
        exit_quote=await quote(session,mint,USDC,qty,required_venue=venue)
        if exit_quote is None: return finish("sell_quote_missing")
        value=max(0,exit_quote-RESERVE)
        if not roundtrip_ok(FAST_NAME,cfg,value): return finish("roundtrip_cost")
        if not all_fresh(state,time.time()): return finish("exit_priority")
        if time.monotonic()-started>FAST_BUDGET: return finish("deadline")
        if not enter(b,cfg,mint,p["baseToken"].get("symbol","?"),qty,value,time.time()): return finish("entry_blocked")
        pos=b["positions"][mint]
        pos.update(venue=venue,score=token_score(p,cfg),decision_sec=round(time.monotonic()-started,3),
                   event_age_sec=round(time.time()-event_at,2))
        telemetry["entries"]+=1
        finish("entered")
        sample(b,time.time())
        return [f"{FAST_NAME} {venue} BUY {pos['symbol']} {cfg.order/1e6:.2f} USDC | decision {pos['decision_sec']:.2f}s | event age {pos['event_age_sec']:.1f}s | PAPER\nhttps://dexscreener.com/solana/{mint}"]
    try:
        return await asyncio.wait_for(evaluate(),timeout=FAST_BUDGET)
    except asyncio.TimeoutError:
        return finish("deadline")
    except Exception as exc:
        LOG.warning("Fast paper candidate failed: %s",type(exc).__name__)
        return finish("candidate_error")

def text_report(s):
    lines=["BeerGuy Strategy Lab | PAPER ONLY | "+s["experiment"],"Market: Pump.fun + PumpSwap"]
    for r in s["strategies"]:
        mode="HALTED" if r["halted"] else "ARCHIVED" if r.get("archived") else "ACTIVE" if r["enabled"] else "PAUSED"
        valuation="VALUATION UNKNOWN" if r["equity"] is None else f"{r['equity']:.2f} USDC | {r['returnPct']:+.2f}%"
        lines.append(f"{r['name']} [{mode}]: {valuation} | closed {r['closed']} | DD verified {r['verifiedDrawdown']:.2f}% | historical {r['drawdown']:.2f}% | unknown {r['unknown']}")
        if r.get("policy")=="adaptive-v3" and not r.get("archived"):
            lines.append(f"  Adaptive: {r['graceSec']//60}min grace | stop {r['stop']:.0f}% | emergency {r['emergencyStop']:.0f}% | new trades {r['phaseClosed']} | P/L {r['phaseRealized']:+.2f}")
    if s["experiment"]=="consolidation-v6":
        lines.append("Consolidation Breakout: entry-frozen volatility stop -8% to -14%; 15min grace; emergency -22%; target +15%.")
    if s["experiment"] in ("entry-quality-v4","trend-confirmed-v5","consolidation-v6"):
        allocation={"entry-quality-v4":100,"trend-confirmed-v5":150,"consolidation-v6":200}[s["experiment"]]
        lines.append(f"New books: {allocation} USDC virtual allocation; legacy balances retained separately.")
    lines.append(f"Successful scans: {s['scans']} | Errors: {s['errors']}")
    d=s.get("diagnostics",{})
    if d: lines.append(f"Last scan: {d['mints']} mints | {d['pairs']} pairs | Pump pairs {d.get('pump_pairs','n/a')} | risk pass {d['risk_pass']}/{d['risk_checked']} | entry quotes {d['entry_quotes']} | exit quotes {d['exit_quotes']}")
    for name,reasons in d.get("rejected",{}).items():
        if not reasons: continue
        lines.append(name+" filters: "+", ".join(f"{k}={v}" for k,v in sorted(reasons.items(),key=lambda x:-x[1])[:4]))
    if d.get("entry_blocked_by_valuation"): lines.append("Discovery only: new entries blocked by stale/unknown valuation.")
    if d: lines.append(f"Market warnings: {d.get('market_warnings',0)} | creator balances observed: {d.get('creator_observed',0)}")
    if d: lines.append(f"Indexed trades: checked {d.get('flow_checks',0)} | unknown {d.get('flow_unknown',0)} | blocked {d.get('flow_rejections',0)}")
    et=s.get("exitTelemetry",{})
    if et: lines.append(f"Exit quotes: {et['attempts']} attempts | {et['missing']} missing | max gap {et['max_gap_s']:.1f}s | max latency {et['max_latency_s']:.1f}s")
    et6=s.get("exitTelemetryV6",{})
    if et6:
        missing=et6["missing"]/max(1,et6["attempts"])
        lines.append(f"V6 exit quotes: {et6['attempts']} attempts | {missing:.1%} missing | max gap {et6['max_gap_s']:.1f}s")
    ft=s.get("fastTelemetry",{})
    if ft and s["experiment"]=="memecoin-v2": lines.append(f"Fast: attempts {ft['attempts']} | entries {ft['entries']} | last decision {ft.get('lastDecisionSec',0):.2f}s | event age {ft.get('lastEventAgeSec',0):.1f}s")
    if ft and s["experiment"]=="memecoin-v2":
        for label,key in (("Fast outcomes","reasons"),("Fast risk","riskReasons"),("Fast market","marketReasons")):
            counts=ft.get(key,{})
            if counts: lines.append(label+": "+", ".join(f"{k}={v}" for k,v in sorted(counts.items(),key=lambda x:-x[1])[:3]))
    qd=s.get("quoteDiagnostics",{})
    if qd: lines.append("Quote diagnostics (since restart): "+", ".join(f"{k}={v}" for k,v in sorted(qd.items(),key=lambda x:-x[1])[:8]))
    stream=s.get("pumpStream",{})
    lines.append(f"Pump stream: {'CONNECTED' if stream.get('connected') else 'OFFLINE'} | events {stream.get('received',0)}")
    for name,stats in s.get("entryCostStats",{}).items():
        if name in LIMIT_ONE and stats["samples"]:
            lines.append(f"{name} cost: {stats['accepted']}/{stats['samples']} accepted | avg candidate modeled drag {stats['drag_sum']/stats['samples']/STRATEGIES[name].order:.2%}")
    lines.append("Qualified candidate: "+(s["candidate"] or "none yet"))
    lines.append(f"Notifications: {s.get('notificationMode','daily')} | /report /notifications | notification-v7")
    return "\n".join(lines)

def trade_analysis(state):
    lines=["PAPER trade analysis | all recorded closed trades"]
    for name,b in state["books"].items():
        trades=b["trades"]
        if not trades: continue
        pnl=sum(t["pnl"] for t in trades)
        wins=sum(t["pnl"]>0 for t in trades)
        measured=[t for t in trades if t.get("entry_exit_value") is not None]
        initial_drag=sum(t["cost"]-t["entry_exit_value"] for t in measured)
        later_move=sum(t["proceeds"]-t["entry_exit_value"] for t in measured)
        reasons={}
        for t in trades:
            reason=t.get("reason","unknown")
            reasons[reason]=reasons.get(reason,0)+1
        lines.append(f"{name}{' (archived)' if b.get('archived') else ''}: {len(trades)} closed | {wins} wins | P/L {pnl/1e6:+.2f} USDC")
        lines.append("Exits: "+", ".join(f"{k}={v}" for k,v in reasons.items()))
        lines.append(f"Measured entry drag {initial_drag/1e6:.3f} | subsequent net quote move {later_move/1e6:+.3f} USDC ({len(measured)}/{len(trades)} trades)")
        if measured:
            reserve=2*RESERVE*len(measured)
            lines.append(f"Modeled fixed reserve {reserve/1e6:.3f} | residual drag {(initial_drag-reserve)/1e6:+.3f} USDC (not actual fees)")
        phase=[t for t in trades if t.get("policy")=="adaptive-v3"]
        paired=[t for t in phase if t.get("baseline_exit")]
        if phase:
            delta=sum(t["proceeds"]-t["baseline_exit"]["value"] for t in paired)
            better=sum(t["proceeds"]>t["baseline_exit"]["value"] for t in paired)
            worse=sum(t["proceeds"]<t["baseline_exit"]["value"] for t in paired)
            lines.append(f"Adaptive: {len(phase)} closed | P/L {sum(t['pnl'] for t in phase)/1e6:+.2f} | paired {len(paired)} | better {better} worse {worse} | delta {delta/1e6:+.3f} USDC")
            for minute in RECOVERY_MINUTES:
                rows=[t.get("recovery",{}).get(str(minute),{}) for t in phase if t["pnl"]<0]
                observed=[r for r in rows if r.get("status")=="observed"]
                if rows:
                    lines.append(f"  +{minute}m: {sum(r['pnl']>0 for r in observed)}/{len(observed)} observed profitable | unavailable/missed {sum(r.get('status') in ('unavailable','missed') for r in rows)}")
        for t in trades[-3:]:
            lines.append(f"  {t['symbol']} {t['pnl']/1e6:+.2f} | {t['reason']} | gap {t.get('max_quote_gap','n/a')}s")
    lines.append("Paired exits compare observed quotes on identical entries; missing future quotes are not wins. Recovery timestamps are after a losing exit (up to 120m), best effort; never affect balance. Entry drag is not exact on-chain fees.")
    return "\n".join(lines)

def log_paper_summary(state,now):
    LOG.info("Paper summary %s",json.dumps(lab_notifications.operational_summary(snapshot(state,now)),allow_nan=False))


def register_lab(app):
    lock=asyncio.Lock()
    async def run_cycle(context,operation,skip_busy=False):
        if skip_busy and lock.locked(): return
        async with lock:
            state=load()
            if not any(b["enabled"] or b["positions"] for b in state["books"].values()): return
            try:
                async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=12)) as session:
                    events=await operation(state,session)
                save(state)
                if any(" BUY " in event or " SELL " in event for event in events):
                    log_paper_summary(state,time.time())
            except Exception:
                LOG.warning("Strategy cycle failed")
                state=load()
                state["errors"]+=1
                save(state)
                return
        # Individual buys/sells and transient quote changes stay in history/logs.
        # Only notification_tick delivers unsolicited messages.

    async def tick(context):
        await run_cycle(context,monitor_exits)

    async def discovery_tick(context):
        await run_cycle(context,discover,skip_busy=True)

    async def recovery_tick(context):
        async def recovery(state,session):
            await recovery_probe(state,session,time.time())
            return []
        await run_cycle(context,recovery,skip_busy=True)

    async def fast_tick(context):
        if lock.locked(): return
        async with lock:
            state=load()
            if not fast_candidate(state,time.time()): return
            async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=FAST_BUDGET)) as session:
                events=await fast_scan(state,session)
            save(state)
            if any(" BUY " in event or " SELL " in event for event in events):
                log_paper_summary(state,time.time())

    async def notification_tick(context):
        if lock.locked(): return
        async with lock:
            state=load()
            now=time.time()
            n=lab_notifications.ensure(state,now)
            snap=snapshot(state,now)
            message=lab_notifications.claim_notification(state,snap,now)
            if now-n.get("last_log_at",0)>=lab_notifications.LOG_INTERVAL:
                log_paper_summary(state,now)
                n["last_log_at"]=now
            # Commit the deduplication marker before delivery. If a timeout
            # makes delivery ambiguous, never retry and risk a duplicate.
            save(state)
        if message:
            try:
                await context.bot.send_message(settings.admin_telegram_id,message["text"][:3900])
                LOG.info("Paper notification delivered: %s",message["kind"])
            except Exception as exc:
                LOG.warning("Paper notification delivery failed: %s",type(exc).__name__)
                async with lock:
                    state=load()
                    n=lab_notifications.ensure(state,time.time())
                    n["delivery_failures"]=n.get("delivery_failures",0)+1
                    save(state)

    async def command(update,context):
        if not authorized(update): return
        name=update.effective_message.text.split()[0].split("@")[0]
        async with lock:
            state=load()
            if name=="/notifications":
                args=update.effective_message.text.split()[1:]
                n=lab_notifications.ensure(state,time.time())
                if args and (len(args)!=1 or args[0].lower() not in lab_notifications.MODES):
                    msg="Mod necunoscut. Folosește /notifications daily, critical sau off."
                else:
                    if args:
                        n=lab_notifications.select_mode(state,args[0].lower(),time.time())
                    save(state)
                    msg=lab_notifications.mode_text(n)
            elif name=="/report":
                now=time.time()
                msg=lab_notifications.digest(state,snapshot(state,now),now)
            elif name=="/diagnostics":
                async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=10)) as session:
                    result=await quote(session,USDC,"So11111111111111111111111111111111111111112",1_000_000)
                    rpc_result=await rpc_probe(session,next(iter(reversed(pump_feed.events)),None))
                LOG.info("Jupiter read-only probe: %s","PASS" if result else "FAIL")
                msg="Jupiter 1 USDC to SOL quote: "+("PASS" if result else "FAIL — check Railway logs")+"\nRPC holder check: "+rpc_result+"\nNo transaction signed or executed.\n"+text_report(snapshot(state))
            elif name in ("/start","/help"):
                msg="Private strategy lab (paper only)\n/trade_start /trade_pause /status /strategies /positions /history /diagnostics /analysis /report /notifications"
            elif name=="/trade_start" and not os.getenv("JUPITER_API_KEY"):
                msg="Missing JUPITER_API_KEY. No simulation started."
            else:
                if name=="/trade_start":
                    state["started"]=state["started"] or time.time()
                    for b in state["books"].values():
                        b["enabled"]=not b["halted"] and not b.get("archived")
                        if b["enabled"] and not b.get("started"): b["started"]=time.time()
                    save(state)
                elif name=="/trade_pause":
                    for b in state["books"].values(): b["enabled"]=False
                    save(state)
                msg=text_report(snapshot(state))
                if name=="/positions":
                    msg="\n".join(f"{n} {p['symbol']} | "+("unavailable / stale" if p["value"] is None or time.time()-p.get("quoted",0)>MAX_QUOTE_AGE else f"{p['value']/1e6:.2f} USDC") for n,b in state["books"].items() for p in b["positions"].values()) or "No open positions."
                if name=="/analysis": msg=trade_analysis(state)
                if name=="/history":
                    msg="\n".join(f"{n} {t['symbol']} {t['pnl']/1e6:+.2f} USDC {t['reason']}" for n,b in state["books"].items() for t in b["trades"][-10:]) or "No closed trades."
        # Keep all analysis lines available after adding new experiments.
        while len(msg)>3900:
            split=msg.rfind("\n",0,3900)
            if split<=0: split=3900
            await update.effective_message.reply_text(msg[:split])
            msg=msg[split:].lstrip("\n")
        if msg: await update.effective_message.reply_text(msg)
    for name in ("start","help","trade_start","trade_pause","status","strategies","positions","history","diagnostics","analysis","report","notifications"):
        app.add_handler(CommandHandler(name,command))
    app.job_queue.run_repeating(tick,interval=6,first=2,name="strategy_lab_exits",job_kwargs={"max_instances":1,"coalesce":True})
    app.job_queue.run_repeating(discovery_tick,interval=12,first=5,name="strategy_lab_discovery",job_kwargs={"max_instances":1,"coalesce":True})
    app.job_queue.run_repeating(recovery_tick,interval=15,first=9,name="strategy_lab_recovery",job_kwargs={"max_instances":1,"coalesce":True})
    app.job_queue.run_repeating(fast_tick,interval=3,first=7,name="fast_momentum",job_kwargs={"max_instances":1,"coalesce":True})
    app.job_queue.run_repeating(notification_tick,interval=60,first=21,name="paper_notifications",job_kwargs={"max_instances":1,"coalesce":True})

def resume_requested_books(state,now):
    """One-time owner-requested paper resume; never bypass current risk limits."""
    key="resume_balanced_aggressive_20261210"
    if key in state: return state[key]
    results={}
    for name in ("Balanced","Aggressive"):
        b=state["books"][name]
        if b["enabled"] and not b["halted"]:
            results[name]="already active"
            continue
        if not b["halted"]:
            results[name]="paused manually; unchanged"
            continue
        if b["positions"]:
            results[name]="blocked: open positions require review"
            continue
        sample(b,now)
        if b["cash"]<=40_000_000 or b["verified_dd"]>=.20:
            results[name]="blocked: verified risk limit"
            continue
        b["halted"]=False
        b["enabled"]=True
        results[name]="resumed with existing balance and historical drawdown"
    state[key]=dict(at=now,results=results)
    LOG.info("One-time paper strategy resume: %s",results)
    return state[key]

async def start_http(app):
    state=load()
    resume_requested_books(state,time.time())
    activate_entry_quality(state,time.time())
    activate_trend(state,time.time())
    activate_breakout(state,time.time())
    now=time.time()
    n=lab_notifications.ensure(state,now)
    n["runtime_started"]=now
    log_paper_summary(state,now)
    n["last_log_at"]=now
    save(state)
    async def health(_): return web.json_response({"status":"ok","mode":"paper"})
    async def data(request):
        token=os.getenv("TRADING_DASHBOARD_TOKEN","")
        if len(token)<32 or not compare_digest(request.headers.get("Authorization",""),"Bearer "+token):
            return web.json_response({"error":"Unauthorized"},status=401,headers={"Cache-Control":"no-store"})
        try:
            return web.json_response(snapshot(load()),headers={"Cache-Control":"no-store"})
        except Exception:
            return web.json_response({"error":"State unavailable"},status=503)
    api=web.Application()
    api.router.add_get("/health",health)
    api.router.add_get("/strategies",data)
    runner=web.AppRunner(api,access_log=None)
    await runner.setup()
    await web.TCPSite(runner,"0.0.0.0",int(os.getenv("PORT","8080"))).start()
    app.bot_data["http_runner"]=runner
    app.bot_data["pump_feed_task"]=asyncio.create_task(pump_feed.listen())

async def stop_http(app):
    task=app.bot_data.pop("pump_feed_task",None)
    if task:
        task.cancel()
        await asyncio.gather(task,return_exceptions=True)
    runner=app.bot_data.pop("http_runner",None)
    if runner: await runner.cleanup()

