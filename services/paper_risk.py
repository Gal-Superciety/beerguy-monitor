"""Conservative read-only SPL mint screening; not a rug-pull guarantee."""
from config import settings
import logging
import aiohttp
LOG=logging.getLogger(__name__)

SPL = "TokenkegQfeZyiNwAJbNbGKPFXCWuBvf9Ss623VQ5DA"
TOKEN2022 = "TokenzQdBNbLqP5VEhdkAS6EPFLC1PHnBqCXEpPxuEb"
ALLOWED_EXTENSIONS = {"metadataPointer", "tokenMetadata"}
MAX_SINGLE_SHARE = 0.30
MAX_TOP10_SHARE = 0.75

def mint_check(account):
    if not isinstance(account,dict):
        return False,"missing mint account"
    owner=account.get("owner")
    if owner not in (SPL,TOKEN2022):
        return False,"unsupported token program"
    try:
        parsed=account["data"]["parsed"]
        info=parsed["info"]
        if parsed["type"]!="mint" or info["isInitialized"] is not True:
            return False,"invalid mint"
        if info["mintAuthority"] is not None or info["freezeAuthority"] is not None:
            return False,"active mint/freeze authority"
        if owner==TOKEN2022:
            extensions=info.get("extensions")
            if not isinstance(extensions,list):
                return False,"Token-2022 extensions missing"
            names=set()
            for item in extensions:
                if not isinstance(item,dict) or item.get("extension") not in ALLOWED_EXTENSIONS:
                    return False,"Token-2022 unsupported extension"
                name=item["extension"]
                if name in names: return False,"duplicate extension"
                names.add(name)
        return True,"mint checks passed"
    except (KeyError,TypeError,ValueError):
        return False,"missing or invalid mint data"

def assess(account, largest):
    try:
        ok,reason=mint_check(account)
        if not ok: return False,reason
        info=account["data"]["parsed"]["info"]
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

class RPCError(ValueError):
    def __init__(self,code):
        self.code=code if type(code) is int else 0
        super().__init__(f"JSON-RPC {self.code}")

async def rpc_result(session,method,params):
    async with session.post(settings.solana_rpc_url, json={
        "jsonrpc":"2.0","id":1,"method":method,"params":params
    }, timeout=aiohttp.ClientTimeout(total=8)) as response:
        response.raise_for_status()
        data=await response.json()
        if "error" in data:
            error=data["error"]
            raise RPCError(error.get("code") if isinstance(error,dict) else 0)
        return data["result"]

async def rpc(session,method,params):
    return (await rpc_result(session,method,params))["value"]

async def das_largest(session,mint,supply):
    # Bound usage and reject any partial or inconsistent enumeration.
    rows={}
    for page in range(1,4):
        result=await rpc_result(session,"getTokenAccounts",
            {"mint":mint,"page":page,"limit":1000,"options":{"showZeroBalance":False}})
        accounts=result["token_accounts"]
        if not isinstance(accounts,list) or len(accounts)>1000:
            raise ValueError("Invalid DAS accounts")
        for a in accounts:
            address=a["address"]
            amount=a["amount"]
            if a["mint"]!=mint or not isinstance(address,str) or not address or address in rows or type(amount) is not int or amount<0:
                raise ValueError("Inconsistent DAS accounts")
            rows[address]=amount
        if sum(rows.values())==supply and rows:
            return [{"amount":str(v)} for v in sorted(rows.values(),reverse=True)[:20]]
        if sum(rows.values())>supply or len(accounts)<1000:
            break
    raise ValueError("DAS distribution incomplete or supply mismatch")

async def largest_for(session,mint,account):
    try:
        rows=await rpc(session,"getTokenLargestAccounts",[mint,{"commitment":"confirmed"}])
        if not isinstance(rows,list) or not rows:
            raise ValueError("Missing largest accounts")
        return rows,"standard"
    except RPCError as exc:
        # Never try another method to circumvent authorization or throttling.
        if exc.code not in (-32601,-32602,-32000,-32004,-32010):
            raise
        LOG.info("Largest accounts RPC code %s; trying bounded DAS",exc.code)
        supply=int(account["data"]["parsed"]["info"]["supply"])
        if supply<=0: raise ValueError("Invalid supply")
        return await das_largest(session,mint,supply),"DAS"

def safe_error(exc):
    if isinstance(exc,RPCError): return f"JSON-RPC {exc.code}"
    if isinstance(exc,aiohttp.ClientResponseError): return f"HTTP {exc.status}"
    return type(exc).__name__

async def screen(session,mint):
    try:
        account=await rpc(session,"getAccountInfo",[mint,{"encoding":"jsonParsed","commitment":"confirmed"}])
        # Do not spend holder requests on unsupported programs or active authorities.
        ok,reason=mint_check(account)
        if not ok: return False,reason
        largest,method=await largest_for(session,mint,account)
        return assess(account,largest)
    except Exception as exc:
        return False,"RPC holder check failed ("+safe_error(exc)+")"

async def rpc_probe(session,mint=None):
    if not mint:
        return "PENDING (no Pump event mint available; retry after launches)"
    try:
        account=await rpc(session,"getAccountInfo",[mint,{"encoding":"jsonParsed","commitment":"confirmed"}])
        if not isinstance(account,dict):
            return "PENDING (mint not yet indexed)"
        try:
            rows,method=await largest_for(session,mint,account)
            valid=isinstance(rows,list) and bool(rows) and all(int(row["amount"])>=0 for row in rows)
            return "PASS ("+method+"; Pump mint)" if valid else "FAIL (invalid balances)"
        except Exception as exc:
            return "FAIL (mint info PASS; holders "+safe_error(exc)+")"
    except Exception as exc:
        return "FAIL (mint info "+safe_error(exc)+")"


async def creator_balance(session,mint,owner):
    """Observed creator-event wallet balance; decrease is not proof of a sale."""
    rows=await rpc(session,"getTokenAccountsByOwner",
                   [owner,{"mint":mint},{"encoding":"jsonParsed","commitment":"confirmed"}])
    if not isinstance(rows,list): raise ValueError("Invalid owner accounts")
    total=0
    addresses=set()
    for row in rows:
        address=row["pubkey"]
        if address in addresses: raise ValueError("Duplicate token account")
        addresses.add(address)
        info=row["account"]["data"]["parsed"]["info"]
        if info["owner"]!=owner or info["mint"]!=mint: raise ValueError("Invalid owner or mint")
        amount=int(info["tokenAmount"]["amount"])
        if amount<0: raise ValueError("Invalid balance")
        total+=amount
    return total
