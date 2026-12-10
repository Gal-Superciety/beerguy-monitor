from datetime import datetime, timezone
import pytest
from services.trade_flow import summarize
MINT="11111111111111111111111111111112"
SOL="So11111111111111111111111111111111111111112"
NOW=1800000000

def trade(i,sell,amount,age=20):
    return {"id":str(i),"attributes":{"block_timestamp":datetime.fromtimestamp(NOW-age,timezone.utc).isoformat(),
        "from_token_address":MINT if sell else SOL,"to_token_address":SOL if sell else MINT,"volume_in_usd":str(amount)}}

def test_big_sell_and_pressure():
    result=summarize([trade(1,True,1000),trade(2,False,100),trade(1,True,1000),trade(3,True,2000,180)],MINT,20000,NOW)
    assert result["count"]==2
    assert result["sells"]==1000
    assert set(result["flags"])=={"large_indexed_sell","sell_volume_pressure"}

def test_unknown_direction_rejected():
    row=trade(1,True,1000)
    row["attributes"]["from_token_address"]="wrong"
    with pytest.raises(ValueError): summarize([row],MINT,20000,NOW)

def test_empty_not_a_safe_signal():
    assert summarize([],MINT,20000,NOW)["count"]==0
