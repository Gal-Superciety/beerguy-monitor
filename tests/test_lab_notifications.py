import copy
from datetime import datetime
from zoneinfo import ZoneInfo

from services import lab_notifications as alerts
from services import strategy_lab as lab


def at(day=19, hour=12, minute=0, month=12):
    return datetime(2026,month,day,hour,minute,tzinfo=ZoneInfo('Europe/Berlin')).timestamp()


def state(now=None):
    now=now or at()
    s=lab.fresh()
    s['books']['Anti-Dump']['enabled']=True
    s['started']=s['last_scan']=now
    lab.activate_entry_quality(s,now)
    lab.activate_trend(s,now)
    lab.activate_breakout(s,now)
    alerts.ensure(s,now)
    return s


def claim(s,now,keep_scanner_fresh=True):
    if keep_scanner_fresh:
        s['last_scan']=now
    return alerts.claim_notification(s,lab.snapshot(s,now),now)


def test_daily_once_persisted_after_restart(tmp_path,monkeypatch):
    s=state()
    assert claim(s,at()) is None
    assert claim(s,at(20,8,59)) is None
    s['scans']=50
    b=s['books']['Low Cost Trading']
    cfg=lab.STRATEGIES['Low Cost Trading']
    assert lab.enter(b,cfg,'mint','TEST',100,4800000,at(19,13))
    assert lab.mark(b,cfg,'mint',5600000,at(19,13,5))['pnl']==550000
    out=claim(s,at(20,9))
    assert out['kind']=='daily' and '50 | erori 0' in out['text']
    assert 'Intrări 1 | închise 1 | câștigătoare 1 | P/L realizat +0.55 USDC' in out['text']
    monkeypatch.setattr(lab,'PATH',tmp_path/'state.json')
    lab.save(s)
    assert claim(lab.load(),at(20,9,1)) is None
    assert claim(s,at(21,9))['kind']=='daily'


def test_summer_timezone_and_install_before_report():
    now=at(10,8,58,month=7)
    s=state(now)
    assert alerts.local_time(now).tzname()=='CEST'
    assert claim(s,now) is None
    assert claim(s,at(10,9,month=7))['kind']=='daily'


def test_short_outage_silent_long_outage_once_and_recovery_silent():
    now=at()
    s=state(now)
    b=s['books']['Low Cost Trading']
    cfg=lab.STRATEGIES['Low Cost Trading']
    lab.enter(b,cfg,'mint','TEST',100,4800000,now)
    lab.mark(b,cfg,'mint',None,now+3)
    assert claim(s,now+30) is None
    first=claim(s,now+120)
    assert first['kind']=='critical' and 'TEST' in first['text']
    assert claim(s,now+600) is None
    # Restored quote and another flapping outage do not spam.
    lab.mark(b,cfg,'mint',5000000,now+601)
    assert claim(s,now+601) is None
    lab.mark(b,cfg,'mint',None,now+605)
    assert claim(s,now+800) is None
    assert claim(s,now+alerts.CRITICAL_COOLDOWN+120)['kind']=='critical'
    assert claim(s,now+alerts.CRITICAL_COOLDOWN+121) is None


def test_historical_halts_not_sent_new_halts_grouped():
    s=state()
    # New halts triggered after migration.
    for name in ('Anti-Dump','Low Cost Trading'):
        s['books'][name].update(halted=True,enabled=False)
    out=claim(s,at()+1)
    assert out['kind']=='critical'
    assert 'Anti-Dump' in out['text'] and 'Low Cost Trading' in out['text']
    assert claim(s,at()+2) is None
    # Repeated start/ensure keeps the dedup markers.
    assert alerts.ensure(s,at()+3)['notified_halts'].count('Anti-Dump')==1


def test_scanner_stale_alert_only_while_active():
    s=state()
    assert claim(s,at()+299,False) is None
    first=claim(s,at()+301,False)
    assert first['kind']=='critical' and 'Scannerul' in first['text']
    assert claim(s,at()+900,False) is None
    for b in s['books'].values(): b['enabled']=False
    assert claim(s,at(20,9),False) is None


def test_modes_and_no_backlog():
    s=state()
    alerts.select_mode(s,'off',at())
    s['books']['Anti-Dump'].update(halted=True,enabled=False)
    assert claim(s,at(20,9)) is None
    alerts.select_mode(s,'critical',at(20,10))
    assert claim(s,at(20,10))['kind']=='critical'
    assert claim(s,at(21,9)) is None
    alerts.select_mode(s,'daily',at(21,10))
    assert claim(s,at(21,10)) is None
    assert claim(s,at(22,9))['kind']=='daily'


def test_manual_digest_is_read_only_after_init_and_unknown_not_loss():
    s=state()
    b=s['books']['Low Cost Trading']
    cfg=lab.STRATEGIES['Low Cost Trading']
    lab.enter(b,cfg,'mint','TEST',100,4800000,at())
    lab.mark(b,cfg,'mint',None,at()+1)
    before=copy.deepcopy(s)
    out=alerts.digest(s,lab.snapshot(s,at()+2),at()+2)
    assert 'Portofolii active: necunoscut' in out and 'evaluări necunoscute 1' in out
    assert s==before
    summary=alerts.operational_summary(lab.snapshot(s,at()+2))
    assert 'mint' not in str(summary) and 'TEST' not in str(summary)
    assert next(r for r in summary['strategies'] if r['name']=='Low Cost Trading')['equity'] is None


def test_critical_and_daily_combined_into_one_message():
    s=state()
    s['books']['Anti-Dump'].update(halted=True,enabled=False)
    out=claim(s,at(20,9))
    assert out['kind']=='critical+daily'
    assert 'ALERTĂ CRITICĂ' in out['text'] and 'RAPORT' in out['text']
    assert claim(s,at(20,9,1)) is None


def test_previous_halted_books_and_restart_do_not_create_false_alarms():
    s=state()
    del s['notifications']
    s['books']['Balanced'].update(halted=True,enabled=False)
    s['last_scan']=at()-600
    alerts.ensure(s,at())
    assert claim(s,at()+10,False) is None
    assert 'Balanced' in s['notifications']['notified_halts']


def test_missed_day_does_not_send_before_nine_local():
    s=state(at(19,12))
    assert claim(s,at(22,8,59)) is None
    assert claim(s,at(22,9))['kind']=='daily'


def fake_jobs(monkeypatch, initial):
    from types import SimpleNamespace
    saved = copy.deepcopy(initial)
    def load(): return copy.deepcopy(saved)
    def save(s):
        saved.clear(); saved.update(copy.deepcopy(s))
    monkeypatch.setattr(lab,'load',load)
    monkeypatch.setattr(lab,'save',save)
    jobs={}
    app=SimpleNamespace(add_handler=lambda handler:None,
        job_queue=SimpleNamespace(run_repeating=lambda fn,**kw:jobs.update({kw['name']:fn})))
    lab.register_lab(app)
    return jobs,saved


import pytest

@pytest.mark.asyncio
async def test_failed_telegram_delivery_does_not_repeat_claim(monkeypatch):
    from types import SimpleNamespace
    s=state()
    now=at(20,9)
    s['last_scan']=now
    jobs,saved=fake_jobs(monkeypatch,s)
    monkeypatch.setattr(lab.time,'time',lambda:now)
    attempts=[]
    async def send(*args,**kwargs):
        attempts.append(args)
        raise TimeoutError('ambiguous delivery')
    context=SimpleNamespace(bot=SimpleNamespace(send_message=send))
    await jobs['paper_notifications'](context)
    assert len(attempts)==1 and saved['notifications']['delivery_failures']==1
    await jobs['paper_notifications'](context)
    assert len(attempts)==1


@pytest.mark.asyncio
async def test_regular_trade_or_quote_events_never_send_individual_alerts(monkeypatch):
    from types import SimpleNamespace
    s=state()
    jobs,saved=fake_jobs(monkeypatch,s)
    async def fake_monitor(*args):
        return ['LOW BUY example','LOW SELL example','QUOTE UNAVAILABLE','QUOTE RESTORED']
    monkeypatch.setattr(lab,'monitor_exits',fake_monitor)
    async def send(*args,**kw): pytest.fail('Unexpected individual notification')
    await jobs['strategy_lab_exits'](SimpleNamespace(bot=SimpleNamespace(send_message=send)))
