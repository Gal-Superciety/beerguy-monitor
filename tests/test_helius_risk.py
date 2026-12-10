import pytest
from services import paper_risk as r
@pytest.mark.asyncio
async def test_das_exact_supply(monkeypatch):
    async def response(session,method,params):
        return {"token_accounts":[{"address":"a","mint":"m","amount":60},{"address":"b","mint":"m","amount":40}]}
    monkeypatch.setattr(r,"rpc_result",response)
    assert await r.das_largest(None,"m",100)==[{"amount":"60"},{"amount":"40"}]
    with pytest.raises(ValueError):
        await r.das_largest(None,"m",101)
@pytest.mark.asyncio
async def test_rpc_code_no_secrets(monkeypatch):
    async def failure(*args):
        raise r.RPCError(-32001)
    monkeypatch.setattr(r,"rpc",failure)
    assert await r.rpc_probe(None,"m")=="FAIL (mint info JSON-RPC -32001)"
@pytest.mark.asyncio
async def test_no_fallback_on_auth(monkeypatch):
    async def failure(*args):
        raise r.RPCError(-32001)
    monkeypatch.setattr(r,"rpc",failure)
    with pytest.raises(r.RPCError):
        await r.largest_for(None,"m",{})
@pytest.mark.asyncio
async def test_das_rejects_duplicate(monkeypatch):
    async def response(*args):
        return {"token_accounts":[{"address":"a","mint":"m","amount":50}]*2}
    monkeypatch.setattr(r,"rpc_result",response)
    with pytest.raises(ValueError):
        await r.das_largest(None,"m",100)
