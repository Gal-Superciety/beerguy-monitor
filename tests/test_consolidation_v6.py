import copy
import pytest
from services import strategy_lab as lab

NOW=1800000000
MINT='11111111111111111111111111111112'

def upgraded(running=True):
    s=lab.fresh()
    s['books']['Anti-Dump']['enabled']=running
    lab.activate_entry_quality(s,NOW)
    lab.activate_trend(s,NOW)
    return s


def test_upgrade_preserves_every_existing_position_and_balance(tmp_path,monkeypatch):
    s=upgraded()
    old=s['books'][lab.TREND_NAME]
    assert lab.enter(old,lab.STRATEGIES[lab.TREND_NAME],MINT,'TREND',100,4800000,NOW)
    before=copy.deepcopy(s['books'])
    lab.activate_breakout(s,NOW+1)
    for name,b in before.items():
        if name==lab.TREND_NAME:
            b.update(archived=True,enabled=False)
        assert s['books'][name]==b
    assert s['books'][lab.BREAKOUT_NAME]['cash']==lab.START
    assert s['books'][lab.BREAKOUT_NAME]['enabled']
    assert not lab.enter(old,lab.STRATEGIES[lab.TREND_NAME],'other','OTHER',100,4800000,NOW+2)
    s['books'][lab.BREAKOUT_NAME]['cash']-=1
    saved=copy.deepcopy(s)
    lab.activate_entry_quality(s,NOW+3)
    lab.activate_trend(s,NOW+3)
    lab.activate_breakout(s,NOW+3)
    assert s==saved
    monkeypatch.setattr(lab,'PATH',tmp_path/'state.json')
    lab.save(s)
    assert lab.load()==s
    assert lab.snapshot(s,NOW+3)['experiment']=='consolidation-v6'


def test_paused_remains_paused():
    s=upgraded(False)
    lab.activate_breakout(s,NOW+1)
    assert not any(b['enabled'] for b in s['books'].values())


def market():
    p=dict(chainId='solana',dexId='pumpswap',pairAddress='pool',baseToken={'address':MINT},
           pairCreatedAt=(NOW-3600)*1000,priceUsd='1.06',liquidity={'usd':40000},
           txns={'m5':{'buys':30,'sells':10}},volume={'m5':2000},priceChange={'m5':6})
    h={'pool':[dict(at=NOW-240+i*60,price=pr,liquidity=40000,share=.65,volume=1000)
               for i,pr in enumerate([1.00,1.025,1.01,1.03])]}
    return p,h


def test_breakout_filters_and_frozen_stop():
    p,h=market()
    cfg=lab.STRATEGIES[lab.BREAKOUT_NAME]
    assert lab.strategy_rejection(lab.BREAKOUT_NAME,p,cfg,NOW,{},h) is None
    assert lab.breakout_confirmation(dict(p,priceUsd='1.20'),h,NOW)=='breakout_price'
    assert lab.breakout_confirmation(dict(p,volume={'m5':1000}),h,NOW)=='breakout_flow'
    assert lab.breakout_confirmation(dict(p,liquidity={'usd':30000}),h,NOW)=='breakout_liquidity'
    assert lab.breakout_confirmation(p,{},NOW)=='await_consolidation'
    assert lab.breakout_confirmation(dict(p,dexId='pumpfun'),h,NOW)=='await_migration'
    h['pool'].append(dict(at=NOW,price=99,liquidity=40000,share=.99,volume=5000))
    assert lab.breakout_confirmation(p,h,NOW) is None  # no look-ahead/current duplicate
    stop=lab.breakout_stop(p,h,NOW)
    assert -.14 <= stop <= -.08
    b=lab.new_book(); b['enabled']=True
    assert lab.enter(b,cfg,MINT,'TEST',100,4800000,NOW)
    b['positions'][MINT]['policy']['stop']=stop
    assert lab.mark(b,cfg,MINT,4500000,NOW+100) is None
    assert lab.mark(b,cfg,MINT,4300000,NOW+901)['reason']=='stop'
    assert lab.roundtrip_ok(lab.BREAKOUT_NAME,cfg,4800000)
    assert not lab.roundtrip_ok(lab.BREAKOUT_NAME,cfg,4750000)


@pytest.mark.asyncio
async def test_exit_monitor_shares_quote_and_closes_archived_book(monkeypatch):
    s=upgraded()
    for name in ('Low Cost Trading',lab.TREND_NAME):
        b=s['books'][name]
        assert lab.enter(b,lab.STRATEGIES[name],MINT,'TEST',100,4800000,NOW)
        b['positions'][MINT]['venue']='PumpSwap'
    lab.activate_breakout(s,NOW+1)
    calls=[]
    async def quote(session,mint,pos):
        calls.append((mint,pos['qty'])); return 6000000,'PumpSwap'
    monkeypatch.setattr(lab,'recover_exit_quote',quote)
    monkeypatch.setattr(lab.time,'time',lambda:NOW+10)
    events=await lab.monitor_exits(s,None)
    assert calls==[(MINT,100)]
    assert len(events)==2
    for n in ('Low Cost Trading',lab.TREND_NAME):
        b=s['books'][n]; assert not b['positions'] and b['cash']==50950000
    assert s['exit_telemetry_v6']['attempts']==2
    assert s['exit_telemetry_v6']['missing']==0


@pytest.mark.asyncio
async def test_missing_quote_blocks_new_entries_and_preserves_position(monkeypatch):
    s=upgraded(); lab.activate_breakout(s,NOW+1)
    b=s['books'][lab.BREAKOUT_NAME]
    assert lab.enter(b,lab.STRATEGIES[lab.BREAKOUT_NAME],MINT,'TEST',100,4800000,NOW)
    b['positions'][MINT]['venue']='PumpSwap'
    async def quote(*a,**kw): return None
    monkeypatch.setattr(lab,'recover_exit_quote',quote)
    monkeypatch.setattr(lab.time,'time',lambda:NOW+10)
    await lab.monitor_exits(s,None)
    assert MINT in b['positions'] and not b['trades'] and b['cash']==45000000
    assert not lab.all_fresh(s,NOW+10)
    assert s['exit_telemetry_v6']['missing']==1


@pytest.mark.asyncio
async def test_recovery_120m_does_not_change_balance(monkeypatch):
    s=upgraded(); lab.activate_breakout(s,NOW)
    b=s['books'][lab.BREAKOUT_NAME]; cfg=lab.STRATEGIES[lab.BREAKOUT_NAME]
    lab.enter(b,cfg,MINT,'TEST',100,4800000,NOW)
    trade=lab.mark(b,cfg,MINT,3800000,NOW+10)
    before=b['cash']
    async def quote(*a,**kw): return 5500000,'PumpSwap'
    monkeypatch.setattr(lab,'recover_exit_quote',quote)
    monkeypatch.setattr(lab.time,'time',lambda:NOW+7210)
    await lab.recovery_probe(s,None,NOW+7210)
    assert trade['recovery']['120']['pnl']==450000
    assert trade['recovery']['60']['status']=='missed'
    assert b['cash']==before
