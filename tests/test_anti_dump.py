import json
from services import strategy_lab as lab

NOW=1800000000
MINT="11111111111111111111111111111112"

def pair(mark=1.02,liq=25000,buys=30,sells=10,change=8):
    return dict(chainId="solana",dexId="pumpswap",pairAddress="pair",
        baseToken={"address":MINT},pairCreatedAt=(NOW-900)*1000,
        priceUsd=str(mark),liquidity={"usd":liq},txns={"m5":{"buys":buys,"sells":sells}},
        volume={"m5":5000},priceChange={"m5":change})

def test_anti_dump_confirmation():
    old={"pair":lab.observation(pair(mark=1),NOW-60)}
    assert lab.anti_dump_rejection(pair(),old,NOW) is None
    assert lab.anti_dump_rejection(pair(mark=.96),old,NOW)=="price_confirmation"
    assert lab.anti_dump_rejection(pair(mark=1.1),old,NOW)=="price_confirmation"
    assert lab.anti_dump_rejection(pair(liq=20000),old,NOW)=="liquidity_drop"
    assert lab.anti_dump_rejection(pair(buys=10,sells=20),old,NOW)=="sell_pressure"
    assert lab.anti_dump_rejection(pair(change=25),old,NOW)=="overheated_or_weak"
    assert lab.anti_dump_rejection(pair(),{},NOW)=="await_confirmation"
    assert lab.anti_dump_rejection(pair(),old,NOW+200)=="await_confirmation"

def test_roundtrip_limit():
    cfg=lab.STRATEGIES["Anti-Dump"]
    assert lab.roundtrip_ok("Anti-Dump",cfg,4850000)
    assert not lab.roundtrip_ok("Anti-Dump",cfg,4700000)

def test_migration_preserves_positions_and_results(tmp_path,monkeypatch):
    s=lab.fresh()
    s["schema"]=2
    s["started"]=100
    del s["books"]["Anti-Dump"]
    del s["books"]["Fast Momentum"]
    b=s["books"]["Balanced"]
    b["enabled"]=True
    b["cash"]=45000000
    b["positions"][MINT]={"cost":5000000,"value":4700000}
    b["trades"]=[{"pnl":-1270000}]
    path=tmp_path/"state.json"
    path.write_text(json.dumps(s))
    monkeypatch.setattr(lab,"PATH",path)
    n=lab.load()
    assert n["books"]["Balanced"]==b
    assert n["books"]["Anti-Dump"]["cash"]==50000000
    assert n["books"]["Anti-Dump"]["enabled"]
    assert n["books"]["Anti-Dump"]["started"]>100
    lab.save(n)
    assert lab.load()==n
