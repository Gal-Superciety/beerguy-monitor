from services import strategy_lab as lab

def test_resume_preserves_history_and_limits():
    s=lab.fresh()
    b=s["books"]["Balanced"]
    b.update(cash=44010000,halted=True,enabled=False,dd=.2255,verified_dd=.1198,
             legacy_dd=.2255,trades=[{"pnl":-5990000}])
    a=s["books"]["Aggressive"]
    a.update(cash=47580000,halted=True,enabled=False,dd=.20,verified_dd=.0484)
    lab.resume_requested_books(s,100)
    assert b["enabled"] and a["enabled"] and not b["halted"] and not a["halted"]
    assert b["cash"]==44010000 and b["dd"]==.2255 and b["trades"]==[{"pnl":-5990000}]
    lab.sample(b,101)
    assert not b["halted"]
    b["halted"]=True
    b["enabled"]=False
    lab.resume_requested_books(s,102)
    assert b["halted"] and not b["enabled"]

def test_no_resume_real_limit_or_open_positions():
    s=lab.fresh()
    b=s["books"]["Balanced"]
    b.update(cash=39000000,halted=True,enabled=False,dd=.22)
    a=s["books"]["Aggressive"]
    a.update(halted=True,enabled=False,positions={"mint":{}})
    lab.resume_requested_books(s,100)
    assert b["halted"] and a["halted"]
    assert not s["books"]["Prudent"]["enabled"]

def test_no_resume_manually_paused():
    s=lab.fresh()
    lab.resume_requested_books(s,100)
    assert not s["books"]["Balanced"]["enabled"]
