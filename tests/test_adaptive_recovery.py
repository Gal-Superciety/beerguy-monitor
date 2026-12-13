from services import strategy_lab as lab
import pytest

def opened(name="Prudent"):
    b=lab.new_book()
    b["enabled"]=True
    cfg=lab.STRATEGIES[name]
    assert lab.enter(b,cfg,"mint","TEST",100,int(cfg.order*.97),100)
    return b,cfg

def test_adaptive_wait_and_recovery_paired():
    b,cfg=opened()
    assert lab.mark(b,cfg,"mint",1770000,160) is None
    assert b["positions"]["mint"]["baseline_exit"]["value"]==1720000
    assert lab.mark(b,cfg,"mint",1900000,399) is None
    t=lab.mark(b,cfg,"mint",2400000,410)
    assert t["reason"]=="target" and t["pnl"]==350000
    assert t["baseline_exit"]["value"]==1720000
    assert t["policy"]=="adaptive-v3"

def test_emergency_during_grace():
    b,cfg=opened()
    t=lab.mark(b,cfg,"mint",1550000,110)
    assert t["reason"]=="emergency_stop"

def test_soft_stop_after_grace():
    b,cfg=opened("Anti-Dump")
    assert lab.mark(b,cfg,"mint",4200000,699) is None
    t=lab.mark(b,cfg,"mint",4200000,700)
    assert t["reason"]=="stop"

def test_legacy_open_keeps_old_stop():
    b,cfg=opened()
    del b["positions"]["mint"]["policy"]
    t=lab.mark(b,cfg,"mint",1770000,160)
    assert t["reason"]=="stop" and t["policy"]=="legacy"

def test_missing_quote_never_fake_exit():
    b,cfg=opened()
    assert lab.mark(b,cfg,"mint",None,150) is None
    assert "baseline_exit" not in b["positions"]["mint"]

def test_prudent_entry_cost_limit():
    cfg=lab.STRATEGIES["Prudent"]
    assert lab.roundtrip_ok("Prudent",cfg,1890000)
    assert not lab.roundtrip_ok("Prudent",cfg,1850000)

@pytest.mark.asyncio
async def test_recovery_probe_does_not_change_cash(monkeypatch):
    s=lab.fresh()
    b,cfg=opened()
    t=lab.mark(b,cfg,"mint",1550000,110)
    s["books"]["Prudent"]=b
    cash=b["cash"]
    async def quote(*args,**kwargs): return 2200000,"PumpSwap"
    monkeypatch.setattr(lab,"quote",quote)
    monkeypatch.setattr(lab.time,"time",lambda:410)
    await lab.recovery_probe(s,None,410)
    assert t["recovery"]["5"]["pnl"]==150000
    assert b["cash"]==cash
    assert len(b["trades"])==1

@pytest.mark.asyncio
async def test_recovery_never_competes_with_open_position(monkeypatch):
    s=lab.fresh()
    b,cfg=opened()
    s["books"]["Prudent"]=b
    async def quote(*args,**kwargs): pytest.fail("open position has priority")
    monkeypatch.setattr(lab,"quote",quote)
    await lab.recovery_probe(s,None,410)
