import pytest
from services.paper_trading import discovery_mints,discover

A="11111111111111111111111111111112"
B="11111111111111111111111111111113"

def test_discovery_validates_chain_and_dedupes():
    assert discovery_mints([{"chainId":"solana","tokenAddress":A}]*2+[{"chainId":"eth","tokenAddress":B}])==[A]
    assert discovery_mints([{"relationships":{"base_token":{"data":{"id":"solana_"+B}}}}],True)==[B]

@pytest.mark.asyncio
async def test_discovery_preserves_positions_and_survives_partial_failure(monkeypatch):
    from services import paper_trading as p
    async def mock_get(session,path):
        if path==p.DISCOVERY_PATHS[0]: return [{"chainId":"solana","tokenAddress":B}]
        raise RuntimeError("unavailable")
    monkeypatch.setattr(p,"get",mock_get)
    mints,counts=await discover(object(),{"positions":{A:{}}})
    assert mints==[A,B]
    assert counts["profiles"]==1 and counts["new_pools"]==-1
