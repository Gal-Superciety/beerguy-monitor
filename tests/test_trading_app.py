from dataclasses import replace
import pytest
import main
from services import strategy_lab as lab

def test_missing_admin_rejected():
    with pytest.raises(RuntimeError):
        replace(main.settings,telegram_bot_token="123456:example",admin_telegram_id=0).validate()

def test_only_trading_commands(monkeypatch):
    monkeypatch.setattr(main,"settings",replace(main.settings,telegram_bot_token="123456:example",admin_telegram_id=42))
    app=main.build_application()
    names=set().union(*(h.commands for group in app.handlers.values() for h in group))
    assert names=={"start","help","trade_start","trade_pause","status","strategies","positions","history","diagnostics","analysis","report","notifications"}
    assert {job.name for job in app.job_queue.jobs()}=={
        "strategy_lab_exits","strategy_lab_discovery","strategy_lab_recovery","fast_momentum","paper_notifications"}

def test_independent_books():
    s=lab.fresh()
    a=s["books"]["Prudent"]
    a["enabled"]=True
    assert lab.enter(a,lab.STRATEGIES["Prudent"],"mint","TEST",100,1950000,1)
    assert a["cash"]==48000000
    assert s["books"]["Aggressive"]["cash"]==50000000
    assert lab.mark(a,lab.STRATEGIES["Prudent"],"mint",2400000,2)["pnl"]==350000
    assert lab.snapshot(s,3)["candidate"] is None

def test_no_route_not_fake_sale():
    b=lab.fresh()["books"]["Balanced"]
    b["enabled"]=True
    cfg=lab.STRATEGIES["Balanced"]
    lab.enter(b,cfg,"mint","TEST",100,4800000,1)
    assert lab.mark(b,cfg,"mint",None,2) is None
    assert len(b["trades"])==0 and b["positions"]["mint"]["value"] is None

def test_quote_validation():
    d=dict(inputMint="a",outputMint="b",inAmount="2",outAmount="100",otherAmountThreshold="99",swapMode="ExactIn",routePlan=[{}],transaction=None)
    assert lab.validated_quote(d,"a","b",2)==99
    with pytest.raises(ValueError):
        lab.validated_quote(dict(d,transaction="signed"),"a","b",2)


def test_status_includes_paused_and_scan_count():
    s=lab.snapshot(lab.fresh(),3)
    assert "[PAUSED]" in lab.text_report(s)
    assert "Successful scans: 0" in lab.text_report(s)

