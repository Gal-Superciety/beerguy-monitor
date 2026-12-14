from services import strategy_lab as lab
import json
import pytest

NOW=1800000000
MINT="11111111111111111111111111111112"

def test_upgrade_retains_old_books_and_is_idempotent(tmp_path,monkeypatch):
    s=lab.fresh()
    old=s["books"]["Prudent"]
    old.update(cash=46400000,enabled=True,trades=[{"pnl":-3600000}])
    old["positions"]["mint"]={"qty":100}
    s["books"]["Anti-Dump"].update(cash=50150000,enabled=True)
    s["books"]["Balanced"].update(cash=39740000,halted=True)
    lab.activate_entry_quality(s,NOW)
    assert s["schema"]==5
    assert old["cash"]==46400000 and old["trades"]==[{"pnl":-3600000}]
    assert old["positions"]=={"mint":{"qty":100}}
    assert not old["enabled"] and old["archived"]
    assert s["books"]["Balanced"]["halted"]
    assert s["books"]["Anti-Dump"]["cash"]==50150000 and s["books"]["Anti-Dump"]["enabled"]
    for n in lab.NEW_NAMES:
        assert s["books"][n]["cash"]==lab.START and s["books"][n]["enabled"]
    s["books"]["Low Cost Trading"]["cash"]=49000000
    lab.activate_entry_quality(s,NOW+10)
    assert s["books"]["Low Cost Trading"]["cash"]==49000000
    path=tmp_path/"state.json"
    monkeypatch.setattr(lab,"PATH",path)
    lab.save(s)
    assert lab.load()==s

def test_paused_upgrade_does_not_start():
    s=lab.fresh()
    lab.activate_entry_quality(s,NOW)
    assert not any(b["enabled"] for b in s["books"].values())

def pair(price=1.00):
    return dict(chainId="solana",dexId="pumpswap",pairAddress="pool",
        baseToken={"address":MINT},pairCreatedAt=(NOW-1800)*1000,
        priceUsd=str(price),liquidity={"usd":30000},txns={"m5":{"buys":30,"sells":10}},
        volume={"m5":5000},priceChange={"m5":4})

def history():
    return {"pool":[dict(at=NOW-240,price=1.06,liquidity=30000,share=.65),
                    dict(at=NOW-180,price=1.03,liquidity=30000,share=.60),
                    dict(at=NOW-120,price=.96,liquidity=30000,share=.55),
                    dict(at=NOW-60,price=.98,liquidity=30000,share=.65)]}

def test_pullback_confirmed_not_chasing():
    cfg=lab.STRATEGIES["Pullback Recovery"]
    assert lab.strategy_rejection("Pullback Recovery",pair(),cfg,NOW,{},history()) is None
    assert lab.pullback_confirmation(pair(1.09),history(),NOW)=="pullback_rebound"
    assert lab.pullback_confirmation(pair(.95),history(),NOW)=="pullback_rebound"
    assert lab.pullback_confirmation(pair(),{},NOW)=="await_pullback_history"
    p=pair()
    p["dexId"]="pumpfun"
    assert lab.strategy_rejection("Pullback Recovery",p,cfg,NOW,{},history())=="await_migration"

def test_cost_limits():
    cfg=lab.STRATEGIES["Low Cost Trading"]
    assert lab.roundtrip_ok("Low Cost Trading",cfg,4800000)
    assert not lab.roundtrip_ok("Low Cost Trading",cfg,4700000)
    cfg=lab.STRATEGIES["Pullback Recovery"]
    assert lab.roundtrip_ok("Pullback Recovery",cfg,4750000)
    assert not lab.roundtrip_ok("Pullback Recovery",cfg,4650000)

def test_archived_cannot_enter_even_if_enabled():
    b=lab.new_book()
    b.update(archived=True,enabled=True)
    assert not lab.enter(b,lab.STRATEGIES["Prudent"],MINT,"T",100,1900000,NOW)

@pytest.mark.asyncio
async def test_quote_fallback_still_venue_restricted(monkeypatch):
    calls=[]
    async def quote(session,source,dest,amount,**kwargs):
        calls.append(kwargs)
        return 100 if kwargs["metis_only"] else None
    monkeypatch.setattr(lab,"quote",quote)
    assert await lab.bounded_entry_quote(None,"a","b",100,"PumpSwap",lab.time.monotonic()+3)==100
    assert calls==[{"required_venue":"PumpSwap","metis_only":False},{"required_venue":"PumpSwap","metis_only":True}]
