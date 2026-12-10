"""Read-only PumpPortal creation and migration stream. No trade subscriptions."""
import asyncio
import json
import logging
import re
import time
from collections import OrderedDict
import aiohttp

LOG=logging.getLogger(__name__)
URL="wss://pumpportal.fun/api/data"
MINT=re.compile(r"^[1-9A-HJ-NP-Za-km-z]{32,44}$")
TTL=86400
CAP=5000
events=OrderedDict()
creators={}
status={"connected":False,"received":0,"last_event":0}

def ingest(payload,now=None):
    if not isinstance(payload,dict): return False
    mint=payload.get("mint")
    kind=payload.get("txType")
    if kind not in ("create","migration") or not isinstance(mint,str) or not MINT.fullmatch(mint):
        return False
    now=time.time() if now is None else now
    old=events.get(mint)
    if old and old[1]==kind: return False
    creator=payload.get("traderPublicKey")
    if kind=="create" and isinstance(creator,str) and MINT.fullmatch(creator): creators[mint]=creator
    events[mint]=(now,kind)
    events.move_to_end(mint)
    while len(events)>CAP:
        expired,_=events.popitem(last=False)
        creators.pop(expired,None)
    status["received"]+=1
    status["last_event"]=now
    return True

def candidates(now=None,limit=60):
    now=time.time() if now is None else now
    # Prefer mature launches; entries still require indexed market data and risk checks.
    for mint,(seen,_) in list(events.items()):
        if now-seen>TTL:
            del events[mint]
            creators.pop(mint,None)
    return [mint for mint,(seen,kind) in reversed(events.items())
            if kind=="migration" or now-seen>=60][:limit]

async def listen():
    delay=2
    async with aiohttp.ClientSession() as session:
        while True:
            try:
                async with session.ws_connect(URL,heartbeat=25,max_msg_size=262144) as ws:
                    await ws.send_json({"method":"subscribeNewToken"})
                    await ws.send_json({"method":"subscribeMigration"})
                    status["connected"]=True
                    LOG.info("PumpPortal websocket connected: creation + migration")
                    delay=2
                    async for msg in ws:
                        if msg.type==aiohttp.WSMsgType.TEXT:
                            try: ingest(json.loads(msg.data))
                            except (ValueError,TypeError): continue
                        elif msg.type in (aiohttp.WSMsgType.ERROR,aiohttp.WSMsgType.CLOSE): break
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                LOG.warning("PumpPortal stream unavailable: %s",type(exc).__name__)
            finally:
                status["connected"]=False
            await asyncio.sleep(delay)
            delay=min(60,delay*2)
