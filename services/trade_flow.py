"""Read-only, bounded sampling of indexed recent pool trades, not a live feed."""
import time
from datetime import datetime
import aiohttp
from services.paper_trading import MINT, num

BASE="https://api.geckoterminal.com/api/v2/networks/solana/pools"
CACHE={}
NEXT_REQUEST=0.0

def summarize(rows,mint,liquidity,now):
    if not isinstance(rows,list): raise ValueError("Invalid trade list")
    buys=sells=largest=0.0
    count=0
    seen=set()
    for row in rows:
        a=row["attributes"]
        ident=row["id"]
        if not isinstance(ident,str) or not ident or ident in seen: continue
        seen.add(ident)
        at=datetime.fromisoformat(a["block_timestamp"].replace("Z","+00:00")).timestamp()
        if not 0<=now-at<=120: continue
        source,dest=a.get("from_token_address"),a.get("to_token_address")
        if source==mint and dest!=mint and isinstance(dest,str) and MINT.fullmatch(dest):
            side="sell"
        elif dest==mint and source!=mint and isinstance(source,str) and MINT.fullmatch(source):
            side="buy"
        else:
            raise ValueError("Unverified trade direction")
        volume=float(a["volume_in_usd"])
        if volume<=0 or num(volume)!=volume: raise ValueError("Invalid volume")
        count+=1
        if side=="sell":
            sells+=volume
            largest=max(largest,volume)
        else: buys+=volume
    flags=[]
    if liquidity>0 and largest>=max(500,liquidity*.01): flags.append("large_indexed_sell")
    if buys+sells>=500 and sells/(buys+sells)>=.65: flags.append("sell_volume_pressure")
    return dict(count=count,buys=buys,sells=sells,largest_sell=largest,flags=flags)

async def inspect(session,pool,mint,liquidity):
    global NEXT_REQUEST
    if not isinstance(pool,str) or not MINT.fullmatch(pool): return None
    now=time.time()
    key=(pool,mint)
    for k,v in list(CACHE.items()):
        if now-v[0]>60: del CACHE[k]
    cached=CACHE.get(key)
    if cached and now-cached[0]<=20:
        return cached[1]
    if time.monotonic()<NEXT_REQUEST: return None
    NEXT_REQUEST=time.monotonic()+15
    try:
        async with session.get(f"{BASE}/{pool}/trades",timeout=aiohttp.ClientTimeout(total=3)) as response:
            if response.status==429:
                NEXT_REQUEST=time.monotonic()+60
                return None
            response.raise_for_status()
            data=await response.json()
        result=summarize(data["data"],mint,liquidity,time.time())
        CACHE[key]=(time.time(),result)
        return result
    except Exception:
        return None
