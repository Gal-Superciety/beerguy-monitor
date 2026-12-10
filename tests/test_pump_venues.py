from services import strategy_lab as lab

def leg(a,b,label):
    return {"swapInfo":{"inputMint":a,"outputMint":b,"label":label}}

def test_pump_venue_aliases():
    assert lab.pump_venue("pumpfun")=="Pump.fun"
    assert lab.pump_venue("pump.fun")=="Pump.fun"
    assert lab.pump_venue("pumpswap")=="PumpSwap"
    assert lab.pump_venue("Pump.fun Amm")=="PumpSwap"
    assert lab.pump_venue("raydium") is None

def test_route_pump_with_sol_bridge():
    assert lab.route_venue({"routePlan":[leg(lab.USDC,lab.SOL,"Raydium"),leg(lab.SOL,"meme","Pump.fun")]}, "meme")=="Pump.fun"
    assert lab.route_venue({"routePlan":[leg("meme",lab.SOL,"Pump.fun Amm"),leg(lab.SOL,lab.USDC,"Orca")]}, "meme")=="PumpSwap"

def test_reject_other_meme_venue_or_mixed():
    assert lab.route_venue({"routePlan":[leg(lab.SOL,"meme","Raydium")]}, "meme") is None
    assert lab.route_venue({"routePlan":[leg(lab.SOL,"meme","Pump.fun"),leg(lab.SOL,"meme","Raydium")]}, "meme") is None
    assert lab.route_venue({"routePlan":[leg(lab.SOL,"meme","Pump.fun"),leg("other",lab.SOL,"Orca")]}, "meme") is None
    assert lab.route_venue({"routePlan":[{}]}, "meme") is None
