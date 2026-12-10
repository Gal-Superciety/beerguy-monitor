import json
from collections import OrderedDict
import pytest
from services import strategy_lab as lab

NOW=1800000000
MINT="11111111111111111111111111111112"

def test_migration_preserves_existing(tmp_path,monkeypatch):
    s=lab.fresh()
    s["schema"]=3
    del s["books"][lab.FAST_NAME]
    b=s["books"]["Balanced"]
    b.update(cash=42000000,enabled=True,trades=[{"pnl":-8000000}])
    path=tmp_path/"state.json"
    path.write_text(json.dumps(s))
    monkeypatch.setattr(lab,"PATH",path)
    n=lab.load()
    assert n["books"]["Balanced"]==b
    assert n["books"][lab.FAST_NAME]["cash"]==lab.START
    assert n["books"][lab.FAST_NAME]["enabled"]

def test_recent_event_and_exit_priority(monkeypatch):
    s=lab.fresh()
    s["books"][lab.FAST_NAME]["enabled"]=True
    monkeypatch.setattr(lab.pump_feed,"events",OrderedDict([(MINT,(NOW-61,"create"))]))
    monkeypatch.setattr(lab.pump_feed,"status",{"connected":True})
    assert lab.fast_candidate(s,NOW)==(MINT,NOW-61,"create")
    b=s["books"]["Balanced"]
    b["positions"][MINT]={"value":5000000,"quoted":NOW-6}
    assert lab.fast_candidate(s,NOW) is None

@pytest.mark.asyncio
async def test_failed_risk_never_quotes(monkeypatch):
    s=lab.fresh()
    s["books"][lab.FAST_NAME]["enabled"]=True
    monkeypatch.setattr(lab.pump_feed,"events",OrderedDict([(MINT,(NOW-61,"create"))]))
    monkeypatch.setattr(lab.pump_feed,"status",{"connected":True})
    monkeypatch.setattr(lab.time,"time",lambda: NOW)
    async def risk(*args): return False,"unsafe"
    async def market(*args): return []
    async def no_quote(*args,**kwargs): pytest.fail("unexpected quote")
    monkeypatch.setattr(lab,"screen",risk)
    monkeypatch.setattr(lab,"fast_market",market)
    monkeypatch.setattr(lab,"quote",no_quote)
    assert await lab.fast_scan(s,None)==[]
    assert s["fast_telemetry"]["reasons"]["risk_rejected_or_unknown"]==1
