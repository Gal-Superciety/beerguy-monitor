from services import strategy_lab as lab
import pytest

NOW=1800000000
def test_v5_migration_no_reset(tmp_path,monkeypatch):
    s=lab.fresh()
    s["books"]["Anti-Dump"]["enabled"]=True
    lab.activate_entry_quality(s,NOW)
    b=s["books"]["Low Cost Trading"]
    b.update(cash=49490000,trades=[{"pnl":-510000}])
    lab.activate_trend(s,NOW)
    assert s["schema"]==6
    assert b["cash"]==49490000 and b["trades"]==[{"pnl":-510000}]
    assert s["books"][lab.TREND_NAME]["enabled"]
    assert s["books"][lab.TREND_NAME]["cash"]==lab.START
    s["books"][lab.TREND_NAME]["cash"]=49000000
    lab.activate_entry_quality(s,NOW+1)
    lab.activate_trend(s,NOW+1)
    assert s["books"][lab.TREND_NAME]["cash"]==49000000
    monkeypatch.setattr(lab,"PATH",tmp_path/"state.json")
    lab.save(s)
    assert lab.load()==s

def test_paused_migration():
    s=lab.fresh()
    lab.activate_entry_quality(s,NOW)
    lab.activate_trend(s,NOW)
    assert not s["books"][lab.TREND_NAME]["enabled"]

def test_trend_confirmation():
    history={"pool":[dict(at=NOW-180,price=1,liquidity=30000,share=.65),
                     dict(at=NOW-120,price=1.02,liquidity=30000,share=.65),
                     dict(at=NOW-60,price=1.04,liquidity=30000,share=.65)]}
    p=dict(dexId="pumpswap",pairAddress="pool",priceUsd="1.06",liquidity={"usd":30000},
           txns={"m5":{"buys":30,"sells":10}},priceChange={"m5":6})
    assert lab.trend_confirmation(p,history,NOW) is None
    assert lab.trend_confirmation(dict(p,priceUsd="1.25"),history,NOW)=="trend_unstable"
    assert lab.trend_confirmation(dict(p,liquidity={"usd":20000}),history,NOW)=="trend_liquidity_or_flow"
    assert lab.trend_confirmation(p,{},NOW)=="await_trend_history"

@pytest.mark.asyncio
async def test_exit_immediate_fallback_and_router_memory(monkeypatch):
    calls=[]
    async def quote(session,source,dest,amount,**kwargs):
        calls.append(kwargs)
        return (4800000,"PumpSwap") if kwargs["metis_only"] else None
    monkeypatch.setattr(lab,"quote",quote)
    pos={"qty":100}
    assert await lab.recover_exit_quote(None,"mint",pos)==(4800000,"PumpSwap")
    assert pos["exit_metis"]
    assert calls==[{"with_venue":True,"metis_only":False},{"with_venue":True,"metis_only":True}]
    calls.clear()
    assert await lab.recover_exit_quote(None,"mint",pos)==(4800000,"PumpSwap")
    assert calls==[{"with_venue":True,"metis_only":True}]

@pytest.mark.asyncio
async def test_exit_unavailable_stays_unknown(monkeypatch):
    async def quote(*args,**kwargs): return None
    monkeypatch.setattr(lab,"quote",quote)
    assert await lab.recover_exit_quote(None,"mint",{"qty":100}) is None
