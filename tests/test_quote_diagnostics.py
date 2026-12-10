from services import strategy_lab as lab

def test_trade_attribution():
    b=lab.new_book()
    b["enabled"]=True
    cfg=lab.STRATEGIES["Balanced"]
    assert lab.enter(b,cfg,"mint","TEST",100,4800000,100)
    t=lab.mark(b,cfg,"mint",4050000,110)
    assert t["entry_exit_value"]==4800000
    assert t["pnl"]==-1000000
    s=lab.fresh()
    s["books"]["Balanced"]=b
    assert "Measured entry drag 0.200" in lab.trade_analysis(s)
    assert "subsequent net quote move -0.800" in lab.trade_analysis(s)

def test_quote_reason():
    assert lab.quote_reason({"routePlan":[]})=="no_route"
    assert lab.quote_reason({"error":"x"})=="provider_error"

def test_fast_prefers_migration(monkeypatch):
    now=1800000000
    s=lab.fresh()
    s["books"][lab.FAST_NAME]["enabled"]=True
    monkeypatch.setattr(lab.pump_feed,"events",{"new":(now-61,"create"),"migrated":(now-120,"migration")})
    monkeypatch.setattr(lab.pump_feed,"status",{"connected":True})
    assert lab.fast_candidate(s,now)[0]=="migrated"
