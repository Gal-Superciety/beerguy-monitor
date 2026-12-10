from dataclasses import replace
import pytest
import main
from services import paper_trading as trading

def test_missing_admin_rejected():
    with pytest.raises(RuntimeError):
        replace(main.settings, telegram_bot_token="123456:example", admin_telegram_id=0).validate()

def test_only_trading_commands(monkeypatch):
    monkeypatch.setattr(main,"settings",replace(main.settings,telegram_bot_token="123456:example",admin_telegram_id=42))
    app=main.build_application()
    names=set().union(*(h.commands for group in app.handlers.values() for h in group))
    assert names == {"start","help","trade_start","trade_pause","status","positions","history"}
    assert len(app.job_queue.jobs()) == 1

def test_new_state_does_not_import_legacy(tmp_path, monkeypatch):
    (tmp_path/"paper_trading.json").write_text('{"cash":9999}')
    monkeypatch.setattr(trading,"PATH",tmp_path/"trading_v2.json")
    state=trading.load()
    assert state["cash"]==50 and not state["enabled"]
    assert state["trades"]==[] and state["positions"]=={}
