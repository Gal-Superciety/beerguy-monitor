from services.paper_trading import fresh, eligible, apply_scan, net_value, equity

NOW = 1800000000
MINT = "11111111111111111111111111111112"

def pair(mark=1, liquidity=25000):
    return dict(chainId="solana", pairAddress="pair1", baseToken=dict(address=MINT,symbol="TEST"),
                priceUsd=str(mark), liquidity=dict(usd=liquidity),
                pairCreatedAt=(NOW-600)*1000, txns=dict(m5=dict(buys=30,sells=10)),
                volume=dict(m5=5000),priceChange=dict(m5=10))

def test_default_paused():
    s = fresh()
    assert not apply_scan(s,[MINT],[pair()],NOW,{MINT})
    assert s["cash"] == 50

def test_entry_cost_exit_and_no_reentry():
    s = fresh()
    s["enabled"] = True
    assert len(apply_scan(s,[MINT],[pair()],NOW,{MINT})) == 1
    assert s["cash"] == 45
    assert net_value(s["positions"][MINT],1) < 5
    assert len(apply_scan(s,[MINT],[pair(1.4)],NOW+45,{MINT})) == 1
    assert len(s["trades"]) == 1
    assert s["trades"][0]["pnl"] > 0
    assert not s["positions"]
    assert equity(s) > 50

def test_stop_and_pause():
    s = fresh()
    s["enabled"] = True
    apply_scan(s,[MINT],[pair()],NOW,{MINT})
    s["enabled"] = False
    apply_scan(s,[MINT],[pair(.8)],NOW+45,{MINT})
    assert s["trades"][0]["reason"] == "stop"
    assert s["cash"] < 50

def test_missing_price_not_fabricated():
    s = fresh()
    s["enabled"] = True
    apply_scan(s,[MINT],[pair()],NOW,{MINT})
    apply_scan(s,[MINT],[],NOW+180)
    assert MINT in s["positions"]
    assert not s["trades"]

def test_low_liquidity_rejected():
    assert not eligible(pair(liquidity=100),NOW)


def test_unapproved_token_rejected():
    s = fresh()
    s["enabled"] = True
    assert not apply_scan(s,[MINT],[pair()],NOW,set())
    assert s["cash"] == 50

from services.paper_risk import assess, SPL

def account(mint_authority=None, freeze_authority=None):
    return dict(owner=SPL,data=dict(parsed=dict(type="mint",info=dict(
        isInitialized=True,mintAuthority=mint_authority,
        freezeAuthority=freeze_authority,supply="1000000"))))

def test_risk_accept():
    assert assess(account(),[dict(amount="100000")]*5)[0]

def test_risk_authority():
    assert not assess(account(mint_authority="active"),[dict(amount="100000")])[0]
    assert not assess(account(freeze_authority="active"),[dict(amount="100000")])[0]

def test_risk_concentration():
    assert not assess(account(),[dict(amount="310000")])[0]
    assert not assess(account(),[dict(amount="80000")]*10)[0]

def test_risk_missing():
    assert not assess(None,[])[0]
