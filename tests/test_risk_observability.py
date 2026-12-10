from services import strategy_lab as lab

def opened():
    b=lab.new_book()
    b["enabled"]=True
    assert lab.enter(b,lab.STRATEGIES["Aggressive"],"mint","TEST",100,9700000,100)
    return b

def test_missing_quote_not_loss_and_recovery():
    b=opened()
    lab.mark(b,lab.STRATEGIES["Aggressive"],"mint",None,110)
    lab.sample(b,110)
    assert b["dd"]==0 and not b["halted"]
    assert lab.unknown_positions(b,110)==1 and lab.equity(b) is None
    assert b["positions"]["mint"]["last_known_value"]==9700000
    lab.mark(b,lab.STRATEGIES["Aggressive"],"mint",10000000,120)
    lab.sample(b,120)
    assert b["verified_dd"]>0 and b["verified_dd"]<.01

def test_stale_blocks_all_new_entries():
    s=lab.fresh()
    s["books"]["Aggressive"]=opened()
    assert lab.all_fresh(s,110)
    assert not lab.all_fresh(s,131)
    r=next(x for x in lab.snapshot(s,131)["strategies"] if x["name"]=="Aggressive")
    assert r["equity"] is None and r["returnPct"] is None and r["knownFloor"]==40

def test_halted_preserved():
    b=lab.new_book()
    b.update(dd=.2255,halted=True,enabled=False,cash=44010000)
    lab.sample(b,100)
    assert b["halted"] and not b["enabled"] and b["legacy_dd"]==.2255

def test_actual_drawdown_halts():
    b=lab.new_book()
    b.update(cash=39000000,enabled=True)
    lab.sample(b,100)
    assert b["halted"] and b["verified_dd"]>.20

def test_market_warning():
    old={"at":10,"liquidity":100,"price":1,"share":.7}
    now={"at":300,"liquidity":80,"price":.8,"share":.3}
    flags=lab.market_warnings(now,[old],{"txns":{"m5":{"sells":20}}})
    assert set(flags)=={"reported_liquidity_drop","rapid_price_drop","multi_minute_decline","sell_count_pressure"}


import pytest
from services import paper_risk as risk

@pytest.mark.asyncio
async def test_creator_balance_checked(monkeypatch):
    async def rpc(*args):
        return [{"pubkey":"a","account":{"data":{"parsed":{"info":{"owner":"dev","mint":"mint","tokenAmount":{"amount":"42"}}}}}}]
    monkeypatch.setattr(risk,"rpc",rpc)
    assert await risk.creator_balance(None,"mint","dev")==42
    with pytest.raises(ValueError):
        await risk.creator_balance(None,"mint","other")
