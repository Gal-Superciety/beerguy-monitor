import pytest
from services import paper_risk as r

def mint(extensions=None,authority=None):
    info=dict(isInitialized=True,mintAuthority=authority,freezeAuthority=None,supply="1000000")
    if extensions is not None: info["extensions"]=[{"extension":x} for x in extensions]
    return {"owner":r.TOKEN2022,"data":{"parsed":{"type":"mint","info":info}}}

def test_token2022_metadata_only():
    assert r.assess(mint(["metadataPointer","tokenMetadata"]),[{"amount":"100000"}]*5)[0]
    assert not r.assess(mint(["metadataPointer","tokenMetadata"]),[{"amount":"400000"}])[0]

@pytest.mark.parametrize("ext",["transferHook","permanentDelegate","transferFeeConfig","defaultAccountState","nonTransferable","pausable","unknown"])
def test_token2022_rejects_non_metadata_extensions(ext):
    assert not r.mint_check(mint(["metadataPointer",ext]))[0]

def test_missing_extensions_and_authority():
    assert not r.mint_check(mint())[0]
    assert not r.mint_check(mint(["tokenMetadata"],"active"))[0]

@pytest.mark.asyncio
async def test_screen_accepts_metadata_only_token2022(monkeypatch):
    async def rpc(*args): return mint(["metadataPointer","tokenMetadata"])
    async def largest(*args): return [{"amount":"100000"}]*5,"standard"
    monkeypatch.setattr(r,"rpc",rpc)
    monkeypatch.setattr(r,"largest_for",largest)
    assert (await r.screen(None,"m"))[0]
