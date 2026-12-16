"""The false pre-market alert, and the two guards against it.

What arrived on the phone at 07:56 ET:

    🔔 ANT — ירידה של 3.76%
    📉 ב-10 הדקות האחרונות: מ-$134.60 ל-$129.54
    🌅 טרום מסחר

No such move happened. Both quote paths read a two-day, five-minute,
pre/post series and take its newest non-empty bar, with no check that the bar
is from today — and they stamp it with ``datetime.now()``, because the
timestamp records when we asked, not when the price printed. For a thinly
traded symbol with no pre-market print yet, that bar is the *previous*
session's after-hours close. Two consecutive polls — one before today's first
print appears, one after — therefore carry prices from two different sessions,
ten minutes apart by the clock and a whole night apart in the market. The
engine subtracted them and called the overnight gap a ten-minute move.

Two guards, because they fail differently. The cycle refuses to run any alert
rule on a quote priced from an earlier session, which is the root fix. The
price-change rule additionally refuses to report a move whose two ends come
from bars much further apart than the window it is about to claim — which
also covers history recorded before the quote carried a bar time at all.
"""

from datetime import datetime, timedelta

import pandas as pd
import pytest
import pytz

from stock_monitor.alert_engine import AlertEngine, PricePoint, _bar_span_minutes
from stock_monitor.config import AlertConfig, AppConfig, StockConfig
from stock_monitor.data_feed import bar_date, quote_is_current

NYSE = pytz.timezone("America/New_York")


def _now():
    return datetime.now(NYSE)


def _bar(minutes_ago=0, days_ago=0):
    return pd.Timestamp(_now() - timedelta(days=days_ago, minutes=minutes_ago))


def _engine(alert):
    config = AppConfig(stocks=[StockConfig(symbol="ANT", alerts=[alert])])

    class Feed:
        def get_average_daily_volume(self, symbol):
            return 1_000_000

    return AlertEngine(config, Feed())


def _quote(price, bar_time=None, session="pre"):
    """A quote with the fields the monitor cycle reads, as the feed builds it."""
    return {"symbol": "ANT", "price": price, "volume": 0, "currency": "USD",
            "timestamp": _now(), "session": session, "bar_time": bar_time,
            "change_pct": 0.0, "prev_close": price, "since_close_pct": None,
            "open_price": None, "regular_close": None,
            "day_high": None, "day_low": None}


# ── Telling today's bar from last night's ─────────────────────────────────────

def test_a_bar_from_today_is_current():
    assert quote_is_current(_quote(129.54, _bar(minutes_ago=5))) is True


def test_a_bar_from_last_night_is_not():
    """The 2-day series' newest bar, when today has no print yet."""
    assert quote_is_current(_quote(134.60, _bar(days_ago=1))) is False


def test_a_quote_with_no_bar_counts_as_current():
    """The regular session prices from a live quote, not from a bar."""
    assert quote_is_current(_quote(129.54, None, session="regular")) is True


def test_a_naive_timestamp_cannot_be_placed_and_is_allowed_through():
    """Refusing it would mute alerts over a timezone-less test frame."""
    assert quote_is_current(_quote(129.54, datetime.now())) is True


def test_no_quote_at_all_is_not_current():
    assert quote_is_current(None) is False
    assert quote_is_current({}) is False


def test_the_bar_date_is_read_in_exchange_time():
    stamp = pd.Timestamp("2026-12-16T03:30:00", tz="UTC")   # 22:30 ET, the 15th
    assert bar_date(stamp) == datetime(2026, 12, 15).date()


def test_an_unreadable_bar_time_yields_no_date():
    assert bar_date("not a time") is None
    assert bar_date(None) is None


# ── The rule refuses to span two sessions ─────────────────────────────────────

def test_the_reported_alert_does_not_fire_again():
    """The exact shape of the false alert: $134.60 last night, $129.54 now."""
    alert = AlertConfig(type="price_change_pct", threshold_pct=3.0,
                        window_minutes=10, cooldown_minutes=0)
    engine = _engine(alert)
    stock = AppConfig(stocks=[StockConfig(symbol="ANT", alerts=[alert])]).stocks[0]

    engine.evaluate("ANT", stock, _quote(134.60, _bar(days_ago=1)))
    events = engine.evaluate("ANT", stock, _quote(129.54, _bar(minutes_ago=2)))

    assert events == [], "an overnight gap is not a ten-minute move"


def test_a_real_move_inside_the_window_still_fires():
    """The guard must not cost the alerts it exists to make trustworthy."""
    alert = AlertConfig(type="price_change_pct", threshold_pct=3.0,
                        window_minutes=10, cooldown_minutes=0)
    engine = _engine(alert)
    stock = AppConfig(stocks=[StockConfig(symbol="ANT", alerts=[alert])]).stocks[0]

    engine.evaluate("ANT", stock, _quote(134.60, _bar(minutes_ago=8)))
    events = engine.evaluate("ANT", stock, _quote(129.54, _bar(minutes_ago=1)))

    assert len(events) == 1
    assert "DOWN" in events[0].message


def test_a_move_with_no_bar_times_still_fires():
    """The regular session carries none, and used to work; it still must."""
    alert = AlertConfig(type="price_change_pct", threshold_pct=3.0,
                        window_minutes=10, cooldown_minutes=0)
    engine = _engine(alert)
    stock = AppConfig(stocks=[StockConfig(symbol="ANT", alerts=[alert])]).stocks[0]

    engine.evaluate("ANT", stock, _quote(100.0, None, session="regular"))
    events = engine.evaluate("ANT", stock, _quote(104.0, None, session="regular"))

    assert len(events) == 1


def test_one_end_without_a_bar_time_is_not_second_guessed():
    alert = AlertConfig(type="price_change_pct", threshold_pct=3.0,
                        window_minutes=10, cooldown_minutes=0)
    engine = _engine(alert)
    stock = AppConfig(stocks=[StockConfig(symbol="ANT", alerts=[alert])]).stocks[0]

    engine.evaluate("ANT", stock, _quote(100.0, None))
    events = engine.evaluate("ANT", stock, _quote(104.0, _bar(minutes_ago=1)))

    assert len(events) == 1


def test_the_rejection_is_logged_with_its_reason(caplog):
    alert = AlertConfig(type="price_change_pct", threshold_pct=3.0,
                        window_minutes=10, cooldown_minutes=0)
    engine = _engine(alert)
    stock = AppConfig(stocks=[StockConfig(symbol="ANT", alerts=[alert])]).stocks[0]

    engine.evaluate("ANT", stock, _quote(134.60, _bar(days_ago=1)))
    with caplog.at_level("INFO"):
        engine.evaluate("ANT", stock, _quote(129.54, _bar(minutes_ago=2)))

    assert any("different sessions" in r.getMessage() for r in caplog.records)


def test_a_rejected_comparison_does_not_burn_the_cooldown():
    """Otherwise a bad quote would silence the next half hour of real moves."""
    alert = AlertConfig(type="price_change_pct", threshold_pct=3.0,
                        window_minutes=10, cooldown_minutes=30)
    engine = _engine(alert)
    stock = AppConfig(stocks=[StockConfig(symbol="ANT", alerts=[alert])]).stocks[0]

    engine.evaluate("ANT", stock, _quote(134.60, _bar(days_ago=1)))
    engine.evaluate("ANT", stock, _quote(129.54, _bar(minutes_ago=2)))
    engine._history.clear()

    engine.evaluate("ANT", stock, _quote(100.0, _bar(minutes_ago=8)))
    events = engine.evaluate("ANT", stock, _quote(104.0, _bar(minutes_ago=1)))

    assert len(events) == 1, "a real move right after is still reported"


# ── The span itself ───────────────────────────────────────────────────────────

def test_the_span_is_measured_between_the_bars():
    first = PricePoint(_now(), 1.0, 0, _bar(minutes_ago=30))
    last = PricePoint(_now(), 1.0, 0, _bar(minutes_ago=0))

    assert _bar_span_minutes(first, last) == pytest.approx(30, abs=0.5)


def test_an_unknown_end_yields_no_span():
    known = PricePoint(_now(), 1.0, 0, _bar())
    assert _bar_span_minutes(known, PricePoint(_now(), 1.0, 0, None)) is None
    assert _bar_span_minutes(PricePoint(_now(), 1.0, 0, None), known) is None


def test_an_unreadable_bar_time_yields_no_span():
    bad = PricePoint(_now(), 1.0, 0, "yesterday-ish")
    assert _bar_span_minutes(bad, PricePoint(_now(), 1.0, 0, _bar())) is None


def test_a_window_measured_from_bar_edges_is_allowed_some_slack():
    """Five-minute bars make a ten-minute window legitimately a bit wider."""
    alert = AlertConfig(type="price_change_pct", threshold_pct=3.0,
                        window_minutes=10, cooldown_minutes=0)
    engine = _engine(alert)
    stock = AppConfig(stocks=[StockConfig(symbol="ANT", alerts=[alert])]).stocks[0]

    engine.evaluate("ANT", stock, _quote(100.0, _bar(minutes_ago=14)))
    events = engine.evaluate("ANT", stock, _quote(104.0, _bar(minutes_ago=1)))

    assert len(events) == 1


# ── The cycle skips the rules entirely ────────────────────────────────────────

def _app():
    from stock_monitor.config import AppConfig as Config
    from stock_monitor.main import StockMonitorApp

    app = StockMonitorApp(Config(stocks=[StockConfig(
        symbol="ANT",
        alerts=[AlertConfig(type="price_change_pct", threshold_pct=3.0,
                            window_minutes=10, cooldown_minutes=0)])]))
    sent = []
    app.dispatcher.dispatch = lambda event, session="regular": sent.append(event)
    return app, sent


def test_the_cycle_runs_no_rule_on_a_stale_quote(monkeypatch):
    app, sent = _app()
    quotes = {"ANT": _quote(134.60, _bar(days_ago=1))}
    monkeypatch.setattr(app.data_feed, "get_current_data_batch", lambda s: quotes)
    monkeypatch.setattr(app.data_feed, "get_current_data", lambda s: None)
    monkeypatch.setattr("stock_monitor.main.watchlist_store.all", lambda: ["ANT"])

    evaluated = []
    monkeypatch.setattr(app.engine, "evaluate",
                        lambda *args: evaluated.append(args) or [])
    app._run_cycle()

    assert evaluated == [], "the rules never saw it"
    assert sent == []


def test_the_cycle_still_shows_a_stale_quote_on_the_dashboard(monkeypatch):
    """It is shown — the tab has its own lag banner — it is just not alerted on."""
    app, _ = _app()
    cached = []
    monkeypatch.setattr("stock_monitor.main.update_price_cache", cached.append)
    monkeypatch.setattr(app.data_feed, "get_current_data_batch",
                        lambda s: {"ANT": _quote(134.60, _bar(days_ago=1))})
    monkeypatch.setattr(app.data_feed, "get_current_data", lambda s: None)
    monkeypatch.setattr("stock_monitor.main.watchlist_store.all", lambda: ["ANT"])

    app._run_cycle()

    assert len(cached) == 1


def test_the_cycle_says_in_the_log_why_it_skipped(monkeypatch, caplog):
    app, _ = _app()
    monkeypatch.setattr(app.data_feed, "get_current_data_batch",
                        lambda s: {"ANT": _quote(134.60, _bar(days_ago=1))})
    monkeypatch.setattr(app.data_feed, "get_current_data", lambda s: None)
    monkeypatch.setattr("stock_monitor.main.watchlist_store.all", lambda: ["ANT"])

    with caplog.at_level("WARNING"):
        app._run_cycle()

    assert any("skipping alert rules" in r.getMessage() for r in caplog.records)


def test_a_current_quote_reaches_the_rules(monkeypatch):
    app, _ = _app()
    monkeypatch.setattr(app.data_feed, "get_current_data_batch",
                        lambda s: {"ANT": _quote(129.54, _bar(minutes_ago=2))})
    monkeypatch.setattr(app.data_feed, "get_current_data", lambda s: None)
    monkeypatch.setattr("stock_monitor.main.watchlist_store.all", lambda: ["ANT"])

    evaluated = []
    monkeypatch.setattr(app.engine, "evaluate",
                        lambda *args: evaluated.append(args) or [])
    app._run_cycle()

    assert len(evaluated) == 1
