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
from services.paper_trading import collect, authorized, num, liq, price, MINT
from services.paper_risk import screen, rpc_probe
from services import pump_feed

LOG = logging.getLogger(__name__)
LEGACY_PATH = DATA_DIR / "strategy_lab_v1.json"
PATH = DATA_DIR / "strategy_lab_memecoin_v2.json"
QUOTE_LOCK = asyncio.Lock()
LAST_QUOTE = 0.0
USDC = "EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v"
URL = "https://api.jup.ag/swap/v2/order"
START = 50_000_000
RESERVE = 50_000
MAX_POS = 3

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

STRATEGIES = {
    "Prudent": Strategy(2_000_000,.15,-.08,20_000,900,.05,12,5,750,65),
    "Balanced": Strategy(5_000_000,.30,-.12,10_000,300,.10,8,3,400,55),
    "Aggressive": Strategy(10_000_000,.60,-.20,5_000,60,.15,5,2,200,45),
    "Anti-Dump": Strategy(5_000_000,.20,-.08,20_000,600,.05,12,5,750,65),
}

def new_book():
    return dict(cash=START,enabled=False,halted=False,positions={},
                trades=[],seen=[],peak=START,dd=0.0,curve=[],started=0)

def fresh():
    return dict(schema=3,started=0,last_scan=0,scans=0,errors=0,
                observations={},books={name:new_book() for name in STRATEGIES})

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
    if state.get("schema")==2 and set(state.get("books",{}))==set(STRATEGIES)-{"Anti-Dump"}:
        state["schema"]=3
        state["observations"]={}
        for b in state["books"].values(): b.setdefault("started",state["started"])
        b=new_book()
        b["enabled"]=any(x["enabled"] for x in state["books"].values())
        b["started"]=time.time() if b["enabled"] else 0
        state["books"]["Anti-Dump"]=b
    if state.get("schema")!=3 or set(state.get("books",{}))!=set(STRATEGIES):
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
    return dict(at=now,price=price(p),liquidity=liq(p),share=buys/max(1,buys+sells))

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

def strategy_rejection(name,p,cfg,now,previous):
    reason=rejection(p,cfg,now)
    if not reason and name=="Anti-Dump":
        return anti_dump_rejection(p,previous,now)
    return reason

def roundtrip_ok(name,cfg,exit_value):
    limit=.04 if name=="Anti-Dump" else -cfg.stop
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

async def quote(session,source,dest,amount,required_venue=None,with_venue=False):
    key=os.getenv("JUPITER_API_KEY","")
    if not key:
        LOG.warning("Jupiter quote unavailable: missing API key")
        return None
    try:
        await quote_slot()
        async with session.get(URL,headers={"x-api-key":key},
                               params={"inputMint":source,"outputMint":dest,
                                       "amount":str(amount),"slippageBps":"100"},
                               timeout=aiohttp.ClientTimeout(total=8)) as r:
            r.raise_for_status()
            data=await r.json()
            minimum=validated_quote(data,source,dest,amount)
            if required_venue or with_venue:
                mint=dest if source==USDC else source
                venue=route_venue(data,mint)
                if not venue or (required_venue and venue!=required_venue):
                    LOG.info("Paper quote rejected: not requested Pump venue")
                    return None
                if with_venue: return minimum,venue
            return minimum
    except aiohttp.ClientResponseError as exc:
        LOG.warning("Jupiter quote HTTP %s", exc.status)
    except (ValueError, KeyError, TypeError):
        LOG.warning("Jupiter quote response validation failed")
    except Exception as exc:
        LOG.warning("Jupiter quote transport failed: %s", type(exc).__name__)
    return None

def equity(b):
    return b["cash"]+sum(p["value"] or 0 for p in b["positions"].values())

def enter(b,cfg,mint,symbol,qty,exit_value,now):
    if (not b["enabled"] or b["halted"] or mint in b["seen"] or
            len(b["positions"])>=MAX_POS or b["cash"]<cfg.order or
            not qty or exit_value is None): return False
    b["cash"]-=cfg.order
    b["positions"][mint]=dict(symbol=str(symbol)[:20],qty=qty,cost=cfg.order,
                              value=exit_value,entered=now,quoted=now,peak_value=max(cfg.order,exit_value))
    b["seen"].append(mint)
    return True

def mark(b,cfg,mint,out,now):
    p=b["positions"][mint]
    if out is None:
        p["value"]=None
        return None
    value=max(0,out-RESERVE)
    peak=max(p.get("peak_value",p["cost"]),value)
    p.update(value=value,quoted=now,peak_value=peak)
    ratio=value/p["cost"]-1
    trailing=peak>=p["cost"]*(1+cfg.trailing) and value<=peak*(1-cfg.trailing)
    reason=("stop" if ratio<=cfg.stop else "target" if ratio>=cfg.target
            else "trailing" if trailing else "timeout" if now-p["entered"]>=3600 else None)
    if not reason: return None
    trade=dict(mint=mint,symbol=p["symbol"],pnl=value-p["cost"],
               cost=p["cost"],proceeds=value,closed=now,reason=reason,
               venue=p.get("venue","legacy"),exit_venue=p.get("exit_venue","legacy"))
    b["cash"]+=value
    del b["positions"][mint]
    b["trades"].append(trade)
    return trade

def sample(b,now):
    value=equity(b)
    b["peak"]=max(b["peak"],value)
    b["dd"]=max(b["dd"],1-value/b["peak"])
    if value<=40_000_000 or b["dd"]>=.20:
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
        unknown=sum(p["value"] is None or now-p["quoted"]>180 for p in b["positions"].values())
        value=b["cash"]+sum(p["value"] or 0 for p in b["positions"].values() if now-p["quoted"]<=180)
        began=b.get("started",state["started"])
        valid=bool(began and now-began>=30*86400
                   and len(pnls)>=300 and gains-losses>0 and value>START
                   and pf is not None and pf>=1.5 and b["dd"]<.15 and not unknown
                   and not b["halted"] and state["last_scan"] and now-state["last_scan"]<180)
        rows.append(dict(name=name,started=began,cash=b["cash"]/1e6,equity=value/1e6,
                         realized=sum(pnls)/1e6,returnPct=(value/START-1)*100,
                         closed=len(pnls),wins=sum(x>0 for x in pnls),
                         winRate=100*sum(x>0 for x in pnls)/len(pnls) if pnls else None,
                         profitFactor=pf,drawdown=b["dd"]*100,open=len(b["positions"]),
                         unknown=unknown,enabled=b["enabled"],halted=b["halted"],qualified=valid,
                         order=cfg.order/1e6,target=cfg.target*100,stop=cfg.stop*100,
                         liquidity=cfg.liquidity,minAge=cfg.min_age,trailing=cfg.trailing*100,minScore=cfg.min_score,curve=b["curve"][-288:],
                         recent=[dict(symbol=t["symbol"],pnl=t["pnl"]/1e6,reason=t["reason"],closed=t["closed"],venue=t.get("venue","legacy"),exitVenue=t.get("exit_venue","legacy"))
                                 for t in b["trades"][-10:]][::-1]))
    rows.sort(key=lambda r:r["returnPct"],reverse=True)
    return dict(mode="paper",experiment="memecoin-v2",started=state["started"],lastScan=state["last_scan"],
                scans=state["scans"],errors=state["errors"],strategies=rows,
                diagnostics=state.get("diagnostics",{}),
                pumpStream=dict(pump_feed.status),
                candidate=next((r["name"] for r in rows if r["qualified"]),None),
                marketScope="Pump.fun and PumpSwap; SOL/USDC bridge allowed",
                criteria=dict(days=30,closed=300,profitFactor=1.5,maxDrawdown=15),
                quoteSource="Jupiter V2 quote-only; 1% slippage threshold + 0.05 USDC reserve per side")

async def scan(state,session):
    union={m:p for b in state["books"].values() for m,p in b["positions"].items()}
    events=[]
    for name,b in state["books"].items():
        cfg=STRATEGIES[name]
        for mint,p in list(b["positions"].items()):
            # Existing legacy positions can still close; Pump positions must
            # exit via Pump.fun or PumpSwap (migration may change the venue).
            if p.get("venue"):
                quoted=await quote(session,mint,USDC,p["qty"],with_venue=True)
                out=quoted[0] if quoted else None
                if quoted: p["exit_venue"]=quoted[1]
            else:
                out=await quote(session,mint,USDC,p["qty"])
            t=mark(b,cfg,mint,out,time.time())
            if t: events.append(f"{name} SELL {t['symbol']} {t['pnl']/1e6:+.2f} USDC ({t['pnl']/t['cost']:+.2%}) | {t['reason']} | PAPER\nhttps://dexscreener.com/solana/{mint}")
        sample(b,time.time())
    if time.time()-state["last_scan"]<60 or not any(b["enabled"] for b in state["books"].values()):
        return events
    mints,pairs=await collect(session,{"positions":union})
    pump_pairs=sum(pump_venue(p.get("dexId")) is not None for p in pairs)
    risk_pass=entry_quotes=exit_quotes=0
    rejected={name:{} for name in STRATEGIES}
    previous=state.get("observations",{})
    observed_at=time.time()
    state["observations"]={observation_key(p):observation(p,observed_at) for p in pairs
                           if pump_venue(p.get("dexId")) and observation_key(p) and price(p)>0}
    for p in pairs:
        if not pump_venue(p.get("dexId")): continue
        for name,cfg in STRATEGIES.items():
            reason=strategy_rejection(name,p,cfg,observed_at,previous) or "preliminary_pass"
            rejected[name][reason]=rejected[name].get(reason,0)+1
    # Bound entry work, prefer candidates with stronger activity scores.
    deadline=time.monotonic()+15
    checked=set()
    for p in sorted(pairs,key=lambda p:max((token_score(p,cfg) for cfg in STRATEGIES.values() if not strategy_rejection(next(n for n,v in STRATEGIES.items() if v is cfg),p,cfg,observed_at,previous)),default=-1),reverse=True):
        if time.monotonic()>deadline: break
        mint=(p.get("baseToken") or {}).get("address","")
        if mint in checked: continue
        candidates=[(n,b,STRATEGIES[n]) for n,b in state["books"].items()
                    if b["enabled"] and not b["halted"] and mint not in b["seen"]
                    and len(b["positions"])<MAX_POS and b["cash"]>=STRATEGIES[n].order
                    and all(x["value"] is not None and time.time()-x["quoted"]<=180 for x in b["positions"].values())
                    and not strategy_rejection(n,p,STRATEGIES[n],observed_at,previous)]
        if not candidates: continue
        if len(checked)>=5: break
        checked.add(mint)
        ok,reason=await screen(session,mint)
        if not ok:
            LOG.info("Paper risk reject: %s",reason)
            continue
        risk_pass+=1
        for n,b,cfg in candidates:
            venue=pump_venue(p.get("dexId"))
            qty=await quote(session,USDC,mint,cfg.order-RESERVE,required_venue=venue)
            if not qty:
                rejected[n]["buy_quote"]=rejected[n].get("buy_quote",0)+1
                continue
            entry_quotes+=1
            exit_quote=await quote(session,mint,USDC,qty,required_venue=venue)
            if exit_quote is None:
                rejected[n]["sell_quote"]=rejected[n].get("sell_quote",0)+1
                continue
            exit_quotes+=1
            exit_value=max(0,exit_quote-RESERVE)
            if not roundtrip_ok(n,cfg,exit_value):
                rejected[n]["roundtrip_cost"]=rejected[n].get("roundtrip_cost",0)+1
                continue
            if enter(b,cfg,mint,p["baseToken"].get("symbol","?"),qty,exit_value,time.time()):
                b["positions"][mint]["venue"]=venue
                b["positions"][mint]["score"]=token_score(p,cfg)
                events.append(f"{n} {venue} BUY {p['baseToken'].get('symbol','?')} {cfg.order/1e6:.2f} USDC | score {token_score(p,cfg)} | roundtrip {(exit_value/cfg.order-1):+.2%} | PAPER\nhttps://dexscreener.com/solana/{mint}")
            sample(b,time.time())
    state["last_scan"]=time.time()
    state["scans"]+=1
    state["diagnostics"]=dict(mints=len(mints),pairs=len(pairs),pump_pairs=pump_pairs,risk_checked=len(checked),risk_pass=risk_pass,entry_quotes=entry_quotes,exit_quotes=exit_quotes,events=len(events),rejected=rejected)
    LOG.info("Paper scan #%s: %s",state["scans"],state["diagnostics"])
    return events

def text_report(s):
    lines=["BeerGuy Strategy Lab | PAPER ONLY | memecoin-v2","Market: Pump.fun + PumpSwap"]
    for r in s["strategies"]:
        mode="HALTED" if r["halted"] else "ACTIVE" if r["enabled"] else "PAUSED"
        lines.append(f"{r['name']} [{mode}]: {r['equity']:.2f} USDC | {r['returnPct']:+.2f}% | closed {r['closed']} | DD {r['drawdown']:.2f}% | unknown {r['unknown']}")
    lines.append(f"Successful scans: {s['scans']} | Errors: {s['errors']}")
    d=s.get("diagnostics",{})
    if d: lines.append(f"Last scan: {d['mints']} mints | {d['pairs']} pairs | Pump pairs {d.get('pump_pairs','n/a')} | risk pass {d['risk_pass']}/{d['risk_checked']} | entry quotes {d['entry_quotes']} | exit quotes {d['exit_quotes']}")
    for name,reasons in d.get("rejected",{}).items():
        lines.append(name+" filters: "+", ".join(f"{k}={v}" for k,v in sorted(reasons.items(),key=lambda x:-x[1])[:4]))
    stream=s.get("pumpStream",{})
    lines.append(f"Pump stream: {'CONNECTED' if stream.get('connected') else 'OFFLINE'} | events {stream.get('received',0)}")
    lines.append("Qualified candidate: "+(s["candidate"] or "none yet"))
    return "\n".join(lines)

def register_lab(app):
    lock=asyncio.Lock()
    async def tick(context):
        async with lock:
            state=load()
            if not any(b["enabled"] or b["positions"] for b in state["books"].values()): return
            try:
                async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=12)) as session:
                    events=await scan(state,session)
                save(state)
            except Exception:
                LOG.warning("Strategy cycle failed")
                state=load()
                state["errors"]+=1
                save(state)
                return
        if events:
            await context.bot.send_message(settings.admin_telegram_id,"\n".join(events)[:3900])

    async def command(update,context):
        if not authorized(update): return
        name=update.effective_message.text.split()[0].split("@")[0]
        async with lock:
            state=load()
            if name=="/diagnostics":
                async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=10)) as session:
                    result=await quote(session,USDC,"So11111111111111111111111111111111111111112",1_000_000)
                    rpc_result=await rpc_probe(session,next(iter(reversed(pump_feed.events)),None))
                LOG.info("Jupiter read-only probe: %s","PASS" if result else "FAIL")
                msg="Jupiter 1 USDC to SOL quote: "+("PASS" if result else "FAIL — check Railway logs")+"\nRPC holder check: "+rpc_result+"\nNo transaction signed or executed.\n"+text_report(snapshot(state))
            elif name in ("/start","/help"):
                msg="Private strategy lab (paper only)\n/trade_start /trade_pause /status /strategies /positions /history /diagnostics"
            elif name=="/trade_start" and not os.getenv("JUPITER_API_KEY"):
                msg="Missing JUPITER_API_KEY. No simulation started."
            else:
                if name=="/trade_start":
                    state["started"]=state["started"] or time.time()
                    for b in state["books"].values():
                        b["enabled"]=not b["halted"]
                        if b["enabled"] and not b.get("started"): b["started"]=time.time()
                    save(state)
                elif name=="/trade_pause":
                    for b in state["books"].values(): b["enabled"]=False
                    save(state)
                msg=text_report(snapshot(state))
                if name=="/positions":
                    msg="\n".join(f"{n} {p['symbol']} | "+("unavailable" if p["value"] is None else f"{p['value']/1e6:.2f} USDC") for n,b in state["books"].items() for p in b["positions"].values()) or "No open positions."
                if name=="/history":
                    msg="\n".join(f"{n} {t['symbol']} {t['pnl']/1e6:+.2f} USDC {t['reason']}" for n,b in state["books"].items() for t in b["trades"][-10:]) or "No closed trades."
        await update.effective_message.reply_text(msg[:3900])
    for name in ("start","help","trade_start","trade_pause","status","strategies","positions","history","diagnostics"):
        app.add_handler(CommandHandler(name,command))
    app.job_queue.run_repeating(tick,interval=10,first=5,name="strategy_lab",job_kwargs={"max_instances":1,"coalesce":True})

async def start_http(app):
    save(load())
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
