"""
Application entry-point: wires all subsystems together and runs as a daemon.

Architecture
────────────
┌──────────────────────────────────────────────────────────────────┐
│  StockMonitorApp                                                  │
│                                                                   │
│  MarketScheduler ──tick()──► monitor_cycle()                     │
│                                  │                                │
│                       StockDataFeed.get_current_data()           │
│                                  │                                │
│                       AlertEngine.evaluate()                     │
│                                  │                                │
│                       NotificationDispatcher.dispatch()          │
│                                                                   │
│  FastAPI  ──POST /webhook/tradingview──► NotificationDispatcher  │
└──────────────────────────────────────────────────────────────────┘
"""

import asyncio
import logging
import logging.handlers
import signal
import sys
import time
from pathlib import Path
from typing import Dict, List, Optional

import uvicorn

from . import custom_alerts, db, messages
from .alert_engine import AlertEngine
from .config import AppConfig, StockConfig, default_alerts, load_config
from .dashboard import (
    prune_price_cache,
    set_analyst,
    set_chat,
    set_data_feed,
    set_news_monitor,
    set_telegram_bot,
    update_price_cache,
)
from .data_feed import StockDataFeed, get_market_session, quote_is_current
from .earnings import EarningsMonitor
from .news_monitor import NewsMonitor
from .notifier import NotificationDispatcher
from .scheduler import MarketScheduler
from .store import (
    alert_store,
    custom_alert_store,
    portfolio_store,
    watchlist_store,
)
from .telegram_bot import TelegramCommandBot
from .version import build_label, record_startup
from .webhook_server import create_webhook_app

#: The pre-market news scan runs 30 minutes before the 09:30 ET opening bell.
NEWS_SCAN_TIME = (9, 0)


# ── Logging setup ─────────────────────────────────────────────────────────────

def setup_logging(level: str, log_file: str) -> None:
    Path(log_file).parent.mkdir(parents=True, exist_ok=True)

    fmt = logging.Formatter(
        "%(asctime)s [%(levelname)-8s] %(name)s: %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )

    root = logging.getLogger()
    root.setLevel(getattr(logging, level.upper(), logging.INFO))

    ch = logging.StreamHandler(sys.stdout)
    ch.setFormatter(fmt)
    root.addHandler(ch)

    fh = logging.handlers.RotatingFileHandler(
        log_file, maxBytes=10 * 1024 * 1024, backupCount=5, encoding="utf-8"
    )
    fh.setFormatter(fmt)
    root.addHandler(fh)

    # Quiet noisy third-party loggers
    for noisy in ("yfinance", "urllib3", "httpx", "asyncio"):
        logging.getLogger(noisy).setLevel(logging.WARNING)


# ── Application ───────────────────────────────────────────────────────────────

class StockMonitorApp:
    def __init__(self, config: AppConfig) -> None:
        self.config     = config
        self.data_feed  = StockDataFeed()
        # Share the feed with the dashboard so its analysis endpoint reuses
        # this instance instead of opening a second one.
        set_data_feed(self.data_feed)
        self.engine     = AlertEngine(config, self.data_feed)
        self.dispatcher = NotificationDispatcher(config.notifications)
        self.scheduler  = MarketScheduler(
            interval_seconds=config.monitoring.interval_seconds,
            include_extended_hours=config.monitoring.include_extended_hours,
        )
        # Tracks last regular-session price per symbol for since-close calculation
        self._regular_close: Dict[str, Optional[float]] = {}
        self._log = logging.getLogger(__name__)

        # ── Optional subsystems ───────────────────────────────────────────────
        self._analyst = None
        if config.ai.enabled and config.ai.api_key:
            from .ai_analyst import StockAnalyst
            self._analyst = StockAnalyst(api_key=config.ai.api_key, model=config.ai.model)
            # Share it with the dashboard so /api/portfolio/analyze can use it.
            set_analyst(self._analyst)
            # The chat runs on its own model constant rather than config.ai.model:
            # it attaches the portfolio as a mid-conversation system message, which
            # only some models accept, and silently degrading that to a pasted-in
            # user turn would be worse than pinning the model here.
            from .chat import PortfolioChat
            set_chat(PortfolioChat(api_key=config.ai.api_key))
            self._log.info(
                "AI analyst enabled (model=%s), portfolio chat enabled", config.ai.model
            )

        self._earnings: Optional[EarningsMonitor] = None
        if config.earnings.enabled:
            self._earnings = EarningsMonitor(
                symbols=[s.symbol for s in config.stocks],
                dispatcher=self.dispatcher,
                alert_days=config.earnings.alert_at_days,
            )
            h, m = map(int, config.earnings.check_time.split(":"))
            self.scheduler.add_daily_job(self._earnings.daily_check, hour=h, minute=m)
            self._log.info(
                "Earnings monitor enabled — daily check at %s ET", config.earnings.check_time
            )

        # Breaking news for held tickers, scanned once before the open. The
        # dashboard reads the same instance, so its tab serves the cached scan
        # instead of re-fetching every headline on each page load.
        self._news = NewsMonitor(portfolio_store)
        set_news_monitor(self._news)
        self.scheduler.add_daily_job(
            self._news.daily_scan, hour=NEWS_SCAN_TIME[0], minute=NEWS_SCAN_TIME[1]
        )

    # ── Watchlist ─────────────────────────────────────────────────────────────

    def watched_stocks(self) -> List[StockConfig]:
        """Symbols to poll, read fresh each cycle so dashboard edits take effect.

        The store falls back to config.yaml while it is empty; a symbol that
        exists in config keeps its tuned alert rules, and one added from the UI
        gets the defaults.
        """
        configured = {s.symbol: s for s in self.config.stocks}
        symbols = watchlist_store.all() or list(configured)
        return [
            configured.get(symbol) or StockConfig(symbol=symbol, alerts=default_alerts())
            for symbol in symbols
        ]

    # ── Core monitoring loop ──────────────────────────────────────────────────

    async def monitor_cycle(self) -> None:
        """Scheduler entry point. The work itself runs off the event loop.

        The poll is network-bound from end to end — yfinance quotes in,
        Telegram sends out, a database read for the watchlist — and awaiting it
        here froze the web server for the poll's full duration. When Yahoo is
        slow that is tens of seconds, during which /health cannot answer;
        Render gives the probe five seconds and then restarts the instance.
        """
        await asyncio.to_thread(self._run_cycle)

    def _run_cycle(self) -> None:
        # A database that was down at startup gets another chance here rather
        # than waiting for a redeploy. No-op once connected, and rate-limited
        # while not, so it neither costs requests nor keeps a healthy instance
        # from sleeping.
        db.ensure_connected()
        session   = get_market_session()
        stock_map = {sc.symbol: sc for sc in self.watched_stocks()}
        prune_price_cache(stock_map)

        # Symbols a user-written rule refers to have to be quoted too, even
        # when they are not on the watchlist — a rule about a stock nobody is
        # polling would simply never be evaluated.
        rules = custom_alert_store.all(include_disabled=False)
        rule_symbols = sorted({r.symbol for r in rules} - set(stock_map))

        # One request for the whole watchlist. Quoting each symbol separately
        # cost 26 requests a minute for thirteen symbols — 1,560 an hour, which
        # is what Yahoo started rate-limiting, and a throttled account then
        # fails to return the pre-market bars the dashboard is waiting for.
        quotes = self.data_feed.get_current_data_batch(
            list(stock_map) + rule_symbols
        )

        for symbol, stock_cfg in stock_map.items():
            try:
                data = quotes.get(symbol) or self.data_feed.get_current_data(symbol)
                if data is None:
                    self._log.warning("No data for %s — skipping", symbol)
                    continue

                # Track regular-session price for Telegram bot & alert engine
                if session == "regular":
                    self._regular_close[symbol] = data["price"]
                elif data.get("regular_close"):
                    self._regular_close[symbol] = data["regular_close"]

                self._log.info(
                    "%-6s  $%8.2f  %+.2f%%  sc=%s  vol=%10s  [%s]",
                    symbol,
                    data["price"],
                    data["change_pct"],
                    f"{data['since_close_pct']:+.2f}%" if data.get("since_close_pct") is not None else "N/A",
                    f"{data['volume']:,}",
                    session,
                )

                update_price_cache(data)

                # A quote priced from a previous session's bar is shown (the
                # dashboard has its own lag banner) but never alerted on: the
                # gap between last night's close and this morning's first
                # print is not a move, and reporting it as one is how "ANT
                # fell 3.76% in the last 10 minutes" reached the phone at
                # 07:56 ET. See data_feed.quote_is_current.
                if not quote_is_current(data):
                    self._log.warning(
                        "%s priced from a %s bar — skipping alert rules",
                        symbol, data.get("bar_time"),
                    )
                    continue

                for event in self.engine.evaluate(symbol, stock_cfg, data):
                    self.dispatcher.dispatch(event, session)
                    alert_store.add(
                        symbol=event.symbol,
                        alert_type=event.alert_type,
                        # Hebrew: this is read by a person, in the dashboard's
                        # alert table and in the bot's 🔔 התראות screen. The
                        # English one-liner stays in the log above.
                        message=messages.alert_summary(event),
                        severity=event.severity,
                    )

            except Exception as exc:
                self._log.error("Error monitoring %s: %s", symbol, exc, exc_info=True)

        self._run_custom_rules(rules, quotes, session)

    def _run_custom_rules(self, rules, quotes: Dict, session: str) -> None:
        """Evaluate the rules the user wrote in their own words.

        Kept apart from the configured alerts because the failure modes differ:
        one bad rule — a symbol that has stopped quoting, a moving average with
        no history — must not stop the others, and must not stop the built-in
        alerts that ran above it either.
        """
        for rule in rules:
            try:
                if rule.on_cooldown():
                    continue
                data = quotes.get(rule.symbol)
                if data is None:
                    data = self.data_feed.get_current_data(rule.symbol)
                if data is None:
                    self._log.warning(
                        "No data for %s — custom alert %s not evaluated",
                        rule.symbol, rule.id,
                    )
                    continue

                reason = custom_alerts.evaluate(rule, data, feed=self.data_feed)
                if not reason:
                    continue

                self.dispatcher.dispatch_custom(rule, reason, session)
                custom_alert_store.mark_fired(rule.id, disable=rule.once)
                alert_store.add(
                    symbol=rule.symbol,
                    alert_type=f"custom:{rule.kind}",
                    message=custom_alerts._plain(reason),
                    severity="INFO",
                )
            except Exception as exc:
                self._log.error(
                    "Error evaluating custom alert %s for %s: %s",
                    getattr(rule, "id", "?"), getattr(rule, "symbol", "?"), exc,
                    exc_info=True,
                )

    # ── Telegram ──────────────────────────────────────────────────────────────

    def build_telegram_bot(self) -> Optional[TelegramCommandBot]:
        """The command bot, plus its daily digest job. None when unconfigured.

        Separate from run() so the wiring — above all which jobs get scheduled
        — can be tested without starting a web server.
        """
        tg_cfg = self.config.notifications.telegram
        if not (tg_cfg.enabled and tg_cfg.bot_token):
            return None

        bot = TelegramCommandBot(
            bot_token=tg_cfg.bot_token,
            data_feed=self.data_feed,
            monitored_symbols=[s.symbol for s in self.watched_stocks()],
            regular_close_ref=self._regular_close,
            analyst=self._analyst,
            authorized_chat_id=tg_cfg.chat_id,
            # The same cache the dashboard's news tab reads, so asking the bot
            # for headlines costs nothing extra.
            news_monitor=self._news,
            # So the stock-management screen can show the rules each symbol is
            # actually watched under, tuned ones included.
            alert_rules={s.symbol: s.alerts for s in self.config.stocks},
        )

        if not tg_cfg.digest_time:
            return bot
        if not tg_cfg.chat_id:
            # Nothing to push to: the digest is unprompted, so it needs a
            # destination the user did not have to name in the moment.
            self._log.info("Daily digest disabled: TELEGRAM_CHAT_ID is not set")
            return bot
        try:
            hour, minute = (int(part) for part in tg_cfg.digest_time.split(":"))
        except ValueError:
            self._log.warning(
                "Ignoring digest_time %r — expected HH:MM", tg_cfg.digest_time
            )
            return bot

        self.scheduler.add_daily_job(bot.daily_digest, hour=hour, minute=minute)
        self._log.info("Daily Telegram digest at %s ET", tg_cfg.digest_time)
        return bot

    # ── Run ───────────────────────────────────────────────────────────────────

    async def run(self) -> None:
        self._log.info("=" * 60)
        self._log.info("Stock Monitor v1.0.0  starting up")
        self._log.info("Watching: %s", [s.symbol for s in self.watched_stocks()])
        self._log.info(
            "Notifications — telegram: %s  discord: %s  desktop: %s",
            self.config.notifications.telegram.enabled,
            self.config.notifications.discord.enabled,
            self.config.notifications.desktop.enabled,
        )
        self._log.info("=" * 60)

        self.scheduler.add_callback(self.monitor_cycle)

        # Built before the scheduler starts: MarketScheduler registers its
        # daily jobs at start(), and the digest is one of them.
        tg_bot = self.build_telegram_bot()

        self.scheduler.start()

        if tg_bot is not None:
            # Shared so /health and /api/diagnostics/telegram can report
            # whether it is still receiving updates.
            set_telegram_bot(tg_bot)
            asyncio.create_task(tg_bot.poll_loop())
            self._log.info("Telegram command bot active — send a ticker to your bot")

        webhook_app = create_webhook_app(
            self.dispatcher, self.config.tradingview_secret
        )
        uv_config = uvicorn.Config(
            app=webhook_app,
            host=self.config.server.host,
            port=self.config.server.port,
            log_level="warning",
            access_log=False,
        )
        server = uvicorn.Server(uv_config)

        self._log.info(
            "Webhook server: http://%s:%d",
            self.config.server.host,
            self.config.server.port,
        )
        self._log.info(
            "TradingView URL: http://<YOUR_PUBLIC_IP>:%d/webhook/tradingview",
            self.config.server.port,
        )
        self._log.info("API docs: http://127.0.0.1:%d/docs", self.config.server.port)

        # Graceful shutdown on SIGINT / SIGTERM
        loop = asyncio.get_event_loop()

        def _shutdown(sig_num: int, _frame) -> None:  # type: ignore[type-arg]
            self._log.info("Signal %d received — shutting down…", sig_num)
            self.scheduler.stop()
            server.should_exit = True

        signal.signal(signal.SIGINT,  _shutdown)
        signal.signal(signal.SIGTERM, _shutdown)

        await server.serve()
        self._log.info("Stock Monitor stopped.")


# ── Public runner ─────────────────────────────────────────────────────────────

#: Seconds of pre-serve startup work past which the host's health probe is at
#: risk. Render allows five, and every second spent before uvicorn binds is a
#: second the port is shut and a probe against it times out.
STARTUP_BUDGET = 5.0


def run_app(config_path: str = "config/config.yaml") -> None:
    log = logging.getLogger(__name__)
    timings: List[tuple] = []

    def phase(name: str, fn):
        """Run one startup step and record how long the port stayed closed.

        Everything here happens before uvicorn binds, so a slow step is
        indistinguishable from a dead service to anything probing the port —
        and "HTTP health check failed" arrives with no clue which step it was.
        Timing them turns the next occurrence into evidence.
        """
        started = time.monotonic()
        try:
            return fn()
        finally:
            timings.append((name, time.monotonic() - started))

    config = phase("config", lambda: load_config(config_path))
    setup_logging(config.logging.level, config.logging.file)
    # Warm the build identity before serving. It is lru_cached but the first
    # call may shell out to git, and the first caller must not be the host's
    # health probe — that request has a five-second budget.
    log.info("Build: %s", build_label())
    # Connect to PostgreSQL when DATABASE_URL is set; otherwise the stores stay
    # in memory and the monitor runs exactly as before. This is the slow step:
    # a free-tier database that has been idle cold-starts, and the schema
    # migration adds a round trip per column it has to add.
    phase("database", db.init_db)
    # First run only: copy config.yaml's symbols into the editable watchlist.
    # Once it holds anything, the user's edits are the source of truth.
    phase("watchlist", lambda: watchlist_store.seed([s.symbol for s in config.stocks]))
    app = phase("app", lambda: StockMonitorApp(config))

    total = sum(seconds for _, seconds in timings)
    detail = ", ".join(f"{name} {seconds:.2f}s" for name, seconds in timings)
    record_startup(total, {name: round(seconds, 2) for name, seconds in timings})
    if total >= STARTUP_BUDGET:
        log.warning(
            "Startup took %.2fs before the port opened (%s) — longer than the "
            "%.0fs health-check budget, so a probe in that window fails and the "
            "host may restart the instance.",
            total, detail, STARTUP_BUDGET,
        )
    else:
        log.info("Startup %.2fs before serving (%s)", total, detail)

    asyncio.run(app.run())
