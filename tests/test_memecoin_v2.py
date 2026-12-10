from services import strategy_lab as lab
from services.paper_trading import MINT

NOW=1800000000
TOKEN="11111111111111111111111111111112"

def pair(age=120, liquidity=6000):
    return dict(chainId="solana",dexId="pumpfun",baseToken={"address":TOKEN},
                pairCreatedAt=(NOW-age)*1000,priceUsd="0.001",liquidity={"usd":liquidity},
                txns={"m5":{"buys":20,"sells":5}},volume={"m5":1200},priceChange={"m5":10})

def test_aggressive_new_token():
    assert lab.eligible(pair(),lab.STRATEGIES["Aggressive"],NOW)
    assert lab.rejection(pair(),lab.STRATEGIES["Prudent"],NOW)=="age"
    assert lab.rejection(pair(liquidity=0),lab.STRATEGIES["Aggressive"],NOW)=="curve_liquidity_proxy"
    assert 0<=lab.token_score(pair(),lab.STRATEGIES["Aggressive"])<=100

def test_trailing_stop_after_positive_move():
    b=lab.fresh()["books"]["Balanced"]
    b["enabled"]=True
    cfg=lab.STRATEGIES["Balanced"]
    assert lab.enter(b,cfg,TOKEN,"TEST",100,4950000,1)
    assert lab.mark(b,cfg,TOKEN,6050000,2) is None
    t=lab.mark(b,cfg,TOKEN,5400000,3)
    assert t["reason"]=="trailing" and t["pnl"]==350000

def test_no_mixing_old_experiments(tmp_path,monkeypatch):
    import json
    legacy=tmp_path/"old.json"
    old=lab.fresh()
    old["books"]["Prudent"]["enabled"]=True
    old["books"]["Prudent"]["cash"]=42
    legacy.write_text(json.dumps(old))
    monkeypatch.setattr(lab,"LEGACY_PATH",legacy)
    monkeypatch.setattr(lab,"PATH",tmp_path/"new.json")
    new=lab.load()
    assert new["books"]["Prudent"]["cash"]==lab.START
    assert new["books"]["Prudent"]["enabled"] and new["scans"]==0
    assert json.loads(legacy.read_text())["books"]["Prudent"]["cash"]==42
