"""Conservative read-only SPL mint screening; not a rug-pull guarantee."""
from config import settings
import logging
import aiohttp
LOG=logging.getLogger(__name__)

SPL = "TokenkegQfeZyiNwAJbNbGKPFXCWuBvf9Ss623VQ5DA"
MAX_SINGLE_SHARE = 0.30
MAX_TOP10_SHARE = 0.75

def assess(account, largest):
    try:
        if account["owner"] != SPL:
            return False, "unsupported token program"
        parsed = account["data"]["parsed"]
        info = parsed["info"]
        if parsed["type"] != "mint" or info["isInitialized"] is not True:
            return False, "invalid mint"
        if info["mintAuthority"] is not None or info["freezeAuthority"] is not None:
            return False, "active mint/freeze authority"
        supply = int(info["supply"])
        amounts = sorted((int(row["amount"]) for row in largest), reverse=True)
        if supply <= 0 or not amounts or min(amounts) < 0 or sum(amounts) > supply:
            return False, "invalid supply distribution"
        if amounts[0] / supply > MAX_SINGLE_SHARE:
            return False, "single token account concentration"
        if sum(amounts[:10]) / supply > MAX_TOP10_SHARE:
            return False, "top ten token account concentration"
        return True, "passed basic SPL screen"
    except (KeyError, TypeError, ValueError, ZeroDivisionError, OverflowError):
        return False, "missing or invalid RPC data"

async def rpc(session, method, params):
    async with session.post(settings.solana_rpc_url, json={
        "jsonrpc": "2.0", "id": 1, "method": method, "params": params
    }) as response:
        response.raise_for_status()
        data = await response.json()
        if "error" in data:
            raise ValueError("RPC rejected request")
        return data["result"]["value"]

async def screen(session, mint):
    try:
        account = await rpc(session, "getAccountInfo", [mint, {"encoding":"jsonParsed","commitment":"confirmed"}])
        largest = await rpc(session, "getTokenLargestAccounts", [mint, {"commitment":"confirmed"}])
        return assess(account, largest)
    except aiohttp.ClientResponseError as exc:
        return False, f"RPC HTTP {exc.status}"
    except Exception as exc:
        return False, f"RPC unavailable ({type(exc).__name__})"


async def rpc_probe(session):
    # Stable known mint; read-only. Verify the actual required method.
    try:
        rows=await rpc(session,"getTokenLargestAccounts",
                       ["EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v",{"commitment":"confirmed"}])
        return "PASS" if isinstance(rows,list) and rows else "FAIL (empty or invalid result)"
    except aiohttp.ClientResponseError as exc:
        return f"FAIL (HTTP {exc.status})"
    except Exception as exc:
        return f"FAIL ({type(exc).__name__})"
