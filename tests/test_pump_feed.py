from services import pump_feed as p

A="11111111111111111111111111111112"
B="11111111111111111111111111111113"

def test_stream_validated_deduped_mature(monkeypatch):
    from collections import OrderedDict
    monkeypatch.setattr(p,"events",OrderedDict())
    monkeypatch.setattr(p,"status",dict(connected=False,received=0,last_event=0))
    assert not p.ingest({"mint":A,"txType":"buy"},1000)
    assert not p.ingest({"mint":"bad","txType":"create"},1000)
    assert p.ingest({"mint":A,"txType":"create"},1000)
    assert not p.ingest({"mint":A,"txType":"create"},1001)
    assert p.ingest({"mint":B,"txType":"migration"},1001)
    assert p.candidates(1100)==[B]
    assert p.candidates(1400)==[B,A]
    assert p.candidates(100000)==[]
