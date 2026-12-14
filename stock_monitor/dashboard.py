"""
Web dashboard — served at http://localhost:8080/

Shows live stock prices, recent alerts, the personal portfolio (manually
entered positions with entry price), ATR volatility and sector-concentration
risk tabs, and allocation pie charts.
"""

import json
import logging
from datetime import datetime, timezone
from typing import Dict, List, Optional

import pandas as pd
from fastapi import APIRouter, Body, HTTPException
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import (
    HTMLResponse,
    JSONResponse,
    Response,
    StreamingResponse,
)

from . import ai_analyst, chat, email_notifier, excel_export, fundamentals, fx, news
# Re-exported, not just used: tests and the watchlist route both refer to
# dashboard.symbol_is_known, and it is a question about the data feed.
from .data_feed import symbol_is_known
from .portfolio_risk import PortfolioRiskAnalyzer
from .store import (
    ClosedPosition,
    Holding,
    HoldingError,
    alert_store,
    closed_position_store,
    portfolio_store,
    watchlist_store,
)

logger = logging.getLogger(__name__)

router = APIRouter()

_risk_analyzer = PortfolioRiskAnalyzer(portfolio_store)

#: Shown wherever an AI feature is reached without a key configured.
_AI_DISABLED = "ניתוח AI אינו מופעל — הגדר ANTHROPIC_API_KEY ו-ai.enabled: true"

# The AI analyst is built by main.py only when a key is configured, and the
# data feed is owned by the running app, so both reach the dashboard through
# this registry rather than being constructed a second time here.
_analyst = None
_data_feed = None


def set_analyst(analyst) -> None:
    global _analyst
    _analyst = analyst


def get_analyst():
    return _analyst


def set_data_feed(feed) -> None:
    global _data_feed
    _data_feed = feed
    # The analyzer needs it too, for the pre/post-market columns.
    _risk_analyzer.set_data_feed(feed)


def get_data_feed():
    """The app's feed when running as a daemon; a standalone one otherwise."""
    global _data_feed
    if _data_feed is None:
        from .data_feed import StockDataFeed

        set_data_feed(StockDataFeed())
    return _data_feed


_telegram_bot = None


def set_telegram_bot(bot) -> None:
    """Share the running bot, so its polling health can be reported.

    The bot runs as a background task with no route of its own; without this,
    "is it still receiving updates?" has no answer from outside the process.
    """
    global _telegram_bot
    _telegram_bot = bot


def get_telegram_bot():
    return _telegram_bot


_news_monitor = None


def set_news_monitor(monitor) -> None:
    global _news_monitor
    _news_monitor = monitor


def get_news_monitor():
    global _news_monitor
    if _news_monitor is None:
        from .news_monitor import NewsMonitor

        _news_monitor = NewsMonitor(portfolio_store)
    return _news_monitor

# ── Shared live-price cache (written by monitor_cycle, read by dashboard) ────
_price_cache: Dict[str, dict] = {}


def prune_price_cache(symbols) -> None:
    """Drop cached quotes for symbols no longer watched.

    Without this a symbol removed from the watchlist would keep showing its
    last price on the live tab forever, since nothing else ever evicts it.
    """
    keep = {str(s).upper() for s in symbols}
    for symbol in [s for s in _price_cache if s not in keep]:
        _price_cache.pop(symbol, None)


def update_price_cache(data: dict) -> None:
    _price_cache[data["symbol"]] = {
        "symbol":          data["symbol"],
        "price":           data["price"],
        "change_pct":      data["change_pct"],
        "from_open_pct":   data.get("from_open_pct"),
        "since_close_pct": data.get("since_close_pct"),
        "volume":          data["volume"],
        "day_high":        data.get("day_high"),
        "day_low":         data.get("day_low"),
        "session":         data["session"],
        # Without this the live tab prints every price with a $. A Tel Aviv
        # quote is in agorot, so Teva at 10,500 rendered as $10,500 — off by a
        # factor of roughly four hundred, and the only clue was that the number
        # looked absurd.
        "currency":        data.get("currency", ""),
        "updated":         datetime.now().strftime("%H:%M:%S"),
    }


# ── API ───────────────────────────────────────────────────────────────────────

@router.get("/api/status")
async def api_status():
    return JSONResponse({
        "stocks": list(_price_cache.values()),
        "alerts": [
            {
                "timestamp":  a.timestamp,
                "symbol":     a.symbol,
                "alert_type": a.alert_type,
                "message":    a.message,
                "severity":   a.severity,
            }
            for a in alert_store.recent(50)
        ],
        "server_time": datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC"),
    })


# ── Portfolio API ─────────────────────────────────────────────────────────────

@router.get("/api/holdings")
async def api_list_holdings():
    return JSONResponse([h.as_dict() for h in portfolio_store.all()])


@router.post("/api/holdings")
async def api_upsert_holding(payload: dict = Body(...)):
    """Create or update a position. Saving an existing ticker edits it."""
    try:
        holding = Holding.create(
            ticker=payload.get("ticker", ""),
            quantity=payload.get("quantity"),
            entry_price=payload.get("entry_price"),
            sector=payload.get("sector"),
            asset_type=payload.get("asset_type"),
            purchase_date=payload.get("purchase_date"),
        )
    except HoldingError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    portfolio_store.upsert(holding)
    return JSONResponse(holding.as_dict(), status_code=201)


@router.post("/api/holdings/{ticker}/add")
async def api_add_to_holding(ticker: str, payload: dict = Body(...)):
    """Buy more of a position you already hold.

    Separate from the upsert on purpose: that one replaces, which is right for
    correcting a mistake and wrong for topping up. Here the caller sends only
    what they bought and the weighted average is computed for them.
    """
    holding = portfolio_store.get(ticker)
    if holding is None:
        raise HTTPException(status_code=404, detail="הפוזיציה לא נמצאה")

    try:
        updated = holding.add_shares(
            quantity=payload.get("quantity"),
            price=payload.get("price"),
            purchase_date=payload.get("purchase_date"),
        )
    except HoldingError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc

    portfolio_store.upsert(updated)
    return JSONResponse(
        {
            "holding": updated.as_dict(),
            "previous": {"quantity": holding.quantity, "entry_price": holding.entry_price},
        },
        status_code=201,
    )


@router.delete("/api/holdings/{ticker}")
async def api_delete_holding(ticker: str):
    if not portfolio_store.delete(ticker):
        raise HTTPException(status_code=404, detail="הפוזיציה לא נמצאה")
    return JSONResponse({"status": "deleted", "ticker": ticker.strip().upper()})


# ── Trade journal ─────────────────────────────────────────────────────────────

@router.post("/api/holdings/{ticker}/sell")
async def api_sell_holding(ticker: str, payload: dict = Body(...)):
    """Record a sale. Selling the whole quantity closes the position.

    A partial sale reduces the remaining holding and still writes a journal
    entry for the portion sold, so averaging out is recorded trade by trade.
    """
    holding = portfolio_store.get(ticker)
    if holding is None:
        raise HTTPException(status_code=404, detail="הפוזיציה לא נמצאה")

    # ATR and sector are captured now: after the position is gone there is no
    # way to reconstruct how volatile the stock was while it was held.
    atr_pct = sector = None
    currency = ""
    try:
        get_data_feed()   # makes sure the analyzer can price the position
        snapshot = await run_in_threadpool(_risk_analyzer.collect_positions)
        current = next((p for p in snapshot if p["ticker"] == holding.ticker), None)
        if current:
            atr_pct, sector = current.get("atr_pct"), current.get("sector")
            currency = current.get("currency") or ""
    except Exception as exc:
        logger.warning("Could not snapshot risk data for %s: %s", holding.ticker, exc)
    if not currency and holding.ticker.upper().endswith(".TA"):
        # The snapshot is best-effort, and a Tel Aviv sale recorded without a
        # currency would enter the journal with agorot figures labelled as
        # dollars — permanently, since the journal is the historical record.
        currency = fx.AGOROT

    try:
        closed = ClosedPosition.from_sale(
            holding=holding,
            quantity_sold=payload.get("quantity"),
            exit_price=payload.get("exit_price"),
            sold_date=payload.get("sold_date"),
            atr_pct=atr_pct,
            sector=sector,
            currency=currency,
        )
    except HoldingError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc

    closed_position_store.add(closed)

    remaining = holding.quantity - closed.quantity
    if remaining > 1e-9:
        portfolio_store.upsert(
            Holding(
                ticker=holding.ticker,
                quantity=remaining,
                entry_price=holding.entry_price,
                sector=holding.sector,
                asset_type=holding.asset_type,
                purchase_date=holding.purchase_date,
            )
        )
    else:
        portfolio_store.delete(holding.ticker)

    return JSONResponse(
        {"closed": closed.as_dict(), "remaining_quantity": round(max(remaining, 0.0), 6)},
        status_code=201,
    )


def journal_summary(entries: List[dict]) -> dict:
    """Totals across closed trades.

    The profit total is in dollars and only dollars. ``pnl_value`` on each
    entry is in that trade's own currency, so summing it directly would add
    agorot to dollars — a number with no meaning that would nonetheless look
    like a plausible profit. An entry whose sale-day rate was never captured
    contributes nothing and is named in ``unconverted`` instead, because
    quietly dropping it makes the total wrong in a way nobody can see.
    """
    wins = [e for e in entries if e["pnl_pct"] > 0]
    with_days = [e["holding_days"] for e in entries if e["holding_days"] is not None]
    return {
        "count": len(entries),
        "total_pnl": round(
            sum(e["pnl_value_usd"] for e in entries if e.get("pnl_value_usd") is not None), 2
        ),
        "unconverted": sorted(
            {e["ticker"] for e in entries if e.get("pnl_value_usd") is None}
        ),
        "win_rate_pct": round(len(wins) / len(entries) * 100.0, 1) if entries else 0.0,
        "avg_holding_days": round(sum(with_days) / len(with_days)) if with_days else None,
    }


@router.get("/api/journal")
async def api_journal():
    entries = [e.as_dict() for e in closed_position_store.all()]
    return JSONResponse({
        "entries": entries,
        "summary": journal_summary(entries),
    })


@router.post("/api/journal/{entry_id}/analyze")
async def api_analyze_closed_position(entry_id: int):
    """Have Claude grade a closed trade; the result is stored, not recomputed."""
    analyst = get_analyst()
    if analyst is None:
        raise HTTPException(
            status_code=503,
            detail=_AI_DISABLED,
        )
    entry = closed_position_store.get(entry_id)
    if entry is None:
        raise HTTPException(status_code=404, detail="הרשומה לא נמצאה")

    try:
        review = await run_in_threadpool(analyst.review_closed_position, entry.as_dict())
    except Exception as exc:
        logger.error("Closed-position review failed for %s: %s", entry_id, exc, exc_info=True)
        raise HTTPException(status_code=502, detail="שגיאה בניתוח העסקה") from exc

    updated = closed_position_store.update_fields(
        entry_id, rating=review["rating"], ai_analysis=review["explanation"]
    )
    return JSONResponse((updated or entry).as_dict())


@router.patch("/api/journal/{entry_id}")
async def api_update_journal_entry(entry_id: int, payload: dict = Body(...)):
    """Save the user's own note."""
    if "personal_note" not in payload:
        raise HTTPException(status_code=422, detail="ניתן לעדכן רק את חוות הדעת האישית")
    note = payload["personal_note"]
    note = str(note).strip() if note is not None else None
    updated = closed_position_store.update_fields(entry_id, personal_note=note or None)
    if updated is None:
        raise HTTPException(status_code=404, detail="הרשומה לא נמצאה")
    return JSONResponse(updated.as_dict())


@router.put("/api/journal/{entry_id}")
async def api_revise_journal_entry(entry_id: int, payload: dict = Body(...)):
    """Correct the figures of a recorded sale.

    The app holds one averaged entry price per ticker, so shares sold out of a
    second account — bought at a different basis — are recorded against the
    blend rather than against what those particular shares cost. Only the
    person who made the trade knows that, which is why this exists.

    PUT rather than PATCH: the note endpoint patches one field as given, while
    this restates the trade and recomputes everything that follows from it.
    """
    changes = {
        field: payload[field]
        for field in ClosedPosition.REVISABLE
        if field in payload
    }
    if not changes:
        raise HTTPException(
            status_code=422,
            detail=f"לא נשלח שדה לעדכון (אפשריים: {', '.join(ClosedPosition.REVISABLE)})",
        )
    try:
        updated = closed_position_store.revise(entry_id, **changes)
    except (HoldingError, ValueError) as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    if updated is None:
        raise HTTPException(status_code=404, detail="הרשומה לא נמצאה")
    return JSONResponse(updated.as_dict())


@router.post("/api/analyze/{ticker}")
async def api_analyze_ticker(ticker: str):
    """AI analysis of a single stock, personalized to the held position.

    When the ticker is in the portfolio the recommendation is tailored to the
    user's entry price; otherwise it is a general assessment.
    """
    analyst = get_analyst()
    if analyst is None:
        raise HTTPException(
            status_code=503,
            detail=_AI_DISABLED,
        )
    try:
        symbol = Holding.create(ticker, 1, 1).ticker   # reuse ticker validation
    except HoldingError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc

    holding = portfolio_store.get(symbol)

    def _fetch_and_analyze() -> str:
        data = get_data_feed().get_current_data(symbol) or {}
        return analyst.analyze(symbol, data, holding=holding)

    try:
        analysis = await run_in_threadpool(_fetch_and_analyze)
    except Exception as exc:
        logger.error("Analysis failed for %s: %s", symbol, exc, exc_info=True)
        raise HTTPException(status_code=502, detail=f"שגיאה בניתוח {symbol}") from exc
    return JSONResponse({"ticker": symbol, "analysis": analysis})


@router.post("/api/portfolio/analyze")
async def api_analyze_portfolio():
    """Whole-portfolio AI analysis, on demand.

    POST rather than GET because each call spends Anthropic tokens — this must
    never be triggered by a browser prefetch or a refresh.
    """
    analyst = get_analyst()
    if analyst is None:
        raise HTTPException(
            status_code=503,
            detail=_AI_DISABLED,
        )
    try:
        report = await run_in_threadpool(_risk_analyzer.full_report)
        analysis = await run_in_threadpool(analyst.analyze_portfolio, report)
    except Exception as exc:
        logger.error("Portfolio analysis failed: %s", exc, exc_info=True)
        raise HTTPException(status_code=502, detail="שגיאה בניתוח התיק") from exc
    return JSONResponse({"analysis": analysis})


@router.get("/api/storage")
async def api_storage():
    """Whether saved data is being read, and what is in it.

    Exists because losing the database is deliberately silent — the monitor
    keeps polling and alerting without it. What that looks like on screen is a
    portfolio with no positions and a watchlist rebuilt from config.yaml, which
    is indistinguishable from having lost everything. Nothing here reads or
    returns the connection string.
    """
    from . import db

    # Retry before reporting. The recorded error is from the last connection
    # attempt, and until this existed that meant startup — so after fixing the
    # cause (a restored quota, a corrected URL) this endpoint kept replaying
    # the original failure and looked like the fix had not worked.
    await run_in_threadpool(db.ensure_connected)
    status = db.status()
    return JSONResponse({
        **status,
        "holdings": len(portfolio_store.all()),
        "watchlist": len(watchlist_store.all()),
        "closed_positions": len(closed_position_store.all()),
        # Saved rows are still on the database when it is unreachable; only
        # this process cannot see them. Saying so is the difference between a
        # scare and a fix.
        "note": (
            "הנתונים השמורים אינם נקראים — הם עדיין קיימים במסד הנתונים, "
            "אך השרת אינו מחובר אליו כרגע."
            if not status["enabled"] else "מחובר — הנתונים נקראים ונשמרים."
        ),
    })


@router.get("/api/portfolio")
async def api_portfolio():
    """Positions, ATR/sector risk reports and allocation weights.

    Runs in a worker thread: it performs blocking yfinance calls per holding.
    """
    from . import db

    try:
        get_data_feed()   # attaches the feed that supplies pre/post-market data
        report = await run_in_threadpool(_risk_analyzer.full_report)
        # Carried on the report so an empty table can explain itself. Without
        # it "no positions" and "cannot read your positions" render identically.
        report["storage_ok"] = db.is_enabled()
        return JSONResponse(report)
    except Exception as exc:
        logger.error("Portfolio report failed: %s", exc, exc_info=True)
        # The exception class goes to the browser too. A bare "שגיאה" left both
        # the user and the logs-less browser with nothing to act on; the type
        # name carries no secrets and is often the whole diagnosis.
        raise HTTPException(
            status_code=502,
            detail=f"שגיאה בשליפת נתוני התיק ({exc.__class__.__name__})",
        ) from exc


# ── Watchlist ─────────────────────────────────────────────────────────────────

@router.get("/api/watchlist")
async def api_watchlist():
    return JSONResponse({"symbols": watchlist_store.all()})


@router.post("/api/watchlist")
async def api_add_watchlist(payload: dict = Body(...)):
    try:
        symbol = watchlist_store.normalize(payload.get("symbol", ""))
    except HoldingError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc

    known = await run_in_threadpool(symbol_is_known, symbol)
    if known is False:
        raise HTTPException(
            status_code=422,
            detail=f"לא נמצאו נתונים עבור {symbol} — בדקו את הכתיב. "
                   f"מניות בבורסה בתל אביב מסתיימות ב-‎.TA (לדוגמה TEVA.TA)",
        )

    symbol = watchlist_store.add(symbol)
    return JSONResponse(
        {"symbols": watchlist_store.all(), "added": symbol,
         # None from the check means the source was unreachable, so the symbol
         # was taken on trust; the UI says so rather than implying it was
         # verified.
         "verified": known is True},
        status_code=201,
    )


@router.delete("/api/watchlist/{symbol}")
async def api_remove_watchlist(symbol: str):
    if not watchlist_store.remove(symbol):
        raise HTTPException(status_code=404, detail="הסמל לא נמצא ברשימת המעקב")
    return JSONResponse({"symbols": watchlist_store.all()})


# ── Breaking news ─────────────────────────────────────────────────────────────

@router.get("/api/news")
async def api_news(max_age_minutes: int = 60):
    """Recent headlines for held tickers, from the pre-market scan cache.

    ``max_age_minutes=0`` forces a fresh scan — that is the "סריקה מחדש"
    button. The default serves the cache so opening the tab is instant.
    """
    monitor = get_news_monitor()
    try:
        return JSONResponse(
            await run_in_threadpool(monitor.snapshot, max(max_age_minutes, 0))
        )
    except Exception as exc:
        logger.error("News snapshot failed: %s", exc, exc_info=True)
        raise HTTPException(status_code=502, detail="שגיאה בשליפת החדשות") from exc


@router.get("/api/diagnostics/telegram")
async def api_telegram_diagnostics():
    """Whether the bot is receiving updates, and the reason it is not.

    The two causes worth naming are neither quiet nor transient: HTTP 409
    means a second copy of the bot is polling the same token and the two are
    stealing each other's updates, and 401 means the token was revoked. The
    bot token is redacted out of anything reported here.
    """
    bot = get_telegram_bot()
    if bot is None:
        return JSONResponse({
            "configured": False,
            "reason": "הבוט לא פעיל בתהליך הזה — בדוק TELEGRAM_BOT_TOKEN "
                      "ו-notifications.telegram.enabled.",
        })
    return JSONResponse({"configured": True, **bot.status()})


@router.get("/api/diagnostics/email")
async def api_email_diagnostics():
    """Whether alert mail could be sent, and which settings are still missing.

    Never includes the password — only whether one is present. Mail is the one
    channel whose failure is invisible from the app itself, since nothing comes
    back from a mail server that refused a login hours ago.
    """
    return JSONResponse(email_notifier.status())


@router.post("/api/diagnostics/email/test")
async def api_email_test(payload: dict = Body(default=None)):
    """Send one test mail now and report what happened.

    POST rather than GET because it has an effect in the world: a GET that
    sends mail would fire on every link preview and every crawler. The bot's
    "✉️ שלח מייל בדיקה" button is the same call.
    """
    recipient = (payload or {}).get("to")
    return JSONResponse(
        await run_in_threadpool(email_notifier.send_test, recipient)
    )


@router.get("/api/diagnostics/fundamentals")
async def api_fundamentals_diagnostics(ticker: str = "AAPL"):
    """Which Yahoo endpoint is answering for multiples on *this* host, right now.

    The analyses were reporting "אין נתון" for every multiple, and from the
    outside that is indistinguishable from a company that has none. This names
    the endpoint behind each figure and says whether the probe ticker — which
    always has a P/E — came back complete.
    """
    return JSONResponse(await run_in_threadpool(fundamentals.status, ticker.upper()))


@router.get("/api/diagnostics/news")
async def api_news_diagnostics():
    """Which news source is answering on *this* host, and which yfinance it runs.

    The news outage of October 2026 was invisible from the outside: the feed
    returned 200 with an empty list, and the only way to tell a broken source
    from a quiet day was to read the deployed library's version. This says both
    in one request, so the next time headlines stop arriving the answer takes a
    minute instead of a week.
    """
    return JSONResponse(await run_in_threadpool(news.status))


# ── Excel export ──────────────────────────────────────────────────────────────

@router.get("/api/portfolio/export")
async def api_export_portfolio():
    """The portfolio and the trade journal as a downloadable .xlsx.

    Built from the same report the dashboard renders, so the sheet cannot drift
    from the screen. Runs in a worker thread: the report does blocking network
    work and the workbook is assembled in memory.
    """
    def _build() -> bytes:
        get_data_feed()
        report = _risk_analyzer.full_report()
        entries = [e.as_dict() for e in closed_position_store.all()]
        journal = {"entries": entries, "summary": journal_summary(entries)}
        return excel_export.build_workbook(report, journal)

    try:
        content = await run_in_threadpool(_build)
    except Exception as exc:
        logger.error("Excel export failed: %s", exc, exc_info=True)
        raise HTTPException(
            status_code=502, detail=f"יצירת קובץ האקסל נכשלה ({exc.__class__.__name__})"
        ) from exc

    name = excel_export.filename()
    return Response(
        content=content,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f'attachment; filename="{name}"'},
    )


# ── Portfolio chat ────────────────────────────────────────────────────────────

_chat = None


def set_chat(chat) -> None:
    global _chat
    _chat = chat


def get_chat():
    return _chat


def _chat_snapshot() -> str:
    """The portfolio state to hand the model for this turn.

    Blocking — every call prices the whole portfolio — so callers run it in a
    worker thread. A failure here is not fatal: the conversation is still worth
    having without the numbers, as long as the model is told they are missing
    rather than left to assume the portfolio is empty.
    """
    try:
        report = _risk_analyzer.full_report()
    except Exception as exc:
        logger.warning("chat snapshot failed: %s", exc.__class__.__name__)
        return (
            "לא ניתן לקרוא את מצב התיק כרגע "
            f"({exc.__class__.__name__}). אל תסיק מסקנות על מספרים שאין לך."
        )
    entries = [e.as_dict() for e in closed_position_store.all()]
    return chat.build_snapshot(
        report, {"entries": entries, "summary": journal_summary(entries)}
    )


@router.get("/api/chat")
async def api_chat_history():
    conversation = get_chat()
    return JSONResponse({
        "enabled": conversation is not None,
        "messages": conversation.history() if conversation else [],
    })


@router.delete("/api/chat")
async def api_chat_clear():
    conversation = get_chat()
    if conversation is None:
        raise HTTPException(status_code=503, detail=_AI_DISABLED)
    conversation.clear()
    return JSONResponse({"messages": []})


@router.post("/api/chat")
async def api_chat_send(payload: dict = Body(...)):
    """Send one message and stream the reply back.

    Server-sent events rather than a single JSON response: a question about the
    whole portfolio can take the better part of a minute, and a box that stays
    empty that long is indistinguishable from one that is broken — a mistake
    this dashboard has made before.
    """
    conversation = get_chat()
    if conversation is None:
        raise HTTPException(status_code=503, detail=_AI_DISABLED)

    message = str(payload.get("message") or "").strip()
    if not message:
        raise HTTPException(status_code=422, detail="לא נשלחה הודעה")
    if len(message) > 4000:
        raise HTTPException(status_code=422, detail="ההודעה ארוכה מדי (עד 4000 תווים)")

    get_data_feed()
    snapshot = await run_in_threadpool(_chat_snapshot)

    def _events():
        """Sync generator — starlette iterates it on a worker thread."""
        try:
            for fragment in conversation.stream_reply(message, snapshot):
                yield _sse({"text": fragment})
        except Exception as exc:
            logger.error("chat failed: %s", exc, exc_info=True)
            # The error rides the stream rather than a status code: by the time
            # it happens the response has already begun, so there is no code
            # left to set. The client shows it in place of the reply.
            yield _sse({"error": ai_analyst.friendly_error(exc)})
        yield _sse({"done": True})

    return StreamingResponse(
        _events(),
        media_type="text/event-stream",
        # Buffering a stream defeats the point of streaming it; some proxies
        # do so unless told otherwise.
        headers={"X-Accel-Buffering": "no", "Cache-Control": "no-store"},
    )


def _sse(payload: dict) -> str:
    return f"data: {json.dumps(payload, ensure_ascii=False, allow_nan=False)}\n\n"


# ── Diagnostics ───────────────────────────────────────────────────────────────

#: Liquid, always-traded control symbol. If the pre-market series is missing for
#: this too, the cause is the host or Yahoo — not the ticker being asked about.
CONTROL_TICKER = "SPY"
_CONTROL_FALLBACK = "QQQ"

#: Yahoo answers the same API from two edges. They are not always in the same
#: state, so both get asked — if one carries today's bars and the other does
#: not, the fix is a hostname.
CHART_HOSTS = ("query1.finance.yahoo.com", "query2.finance.yahoo.com")

_CHART_URL = "https://{host}/v8/finance/chart/{symbol}"


def raw_chart_probe(symbol: str, host: str = CHART_HOSTS[0]) -> dict:
    """Hit Yahoo's chart endpoint directly, bypassing yfinance.

    yfinance sits between us and Yahoo: it picks the transport, parses the
    response and can drop bars on its own. When the intraday series comes back
    without today's pre-market, this says which side of that boundary the data
    goes missing on — a 200 whose payload already lacks today's timestamps is
    Yahoo withholding, while a payload that has them is yfinance losing them.
    """
    url = _CHART_URL.format(host=host, symbol=symbol)
    params = {"range": "2d", "interval": "5m", "includePrePost": "true"}
    out: Dict[str, object] = {"url": url}

    # curl_cffi is what yfinance itself uses; plain requests is refused by
    # Yahoo often enough that a failure there would say nothing.
    try:
        from curl_cffi import requests as http

        out["transport"] = "curl_cffi"
        response = http.get(url, params=params, timeout=15, impersonate="chrome")
    except ImportError:
        import requests as http  # type: ignore[no-redef]

        out["transport"] = "requests"
        response = http.get(url, params=params, timeout=15)

    out["status"] = getattr(response, "status_code", None)

    # Yahoo answers through a CDN. A cached response that is hours old explains
    # a feed that lags by a trading day far better than any theory about
    # extended-hours data being withheld, and `age` says so outright.
    headers = getattr(response, "headers", None) or {}
    out["cache"] = {
        name: headers.get(name)
        for name in ("age", "date", "x-cache", "cf-cache-status", "cache-control")
        if headers.get(name) is not None
    }

    payload = response.json()

    result = (payload.get("chart") or {}).get("result") or []
    if not result:
        out["error"] = str((payload.get("chart") or {}).get("error"))
        return out

    block = result[0]
    meta = block.get("meta") or {}
    out["meta_session"] = ((meta.get("currentTradingPeriod") or {}).get("pre") or {}).get("start")
    out["regular_market_price"] = meta.get("regularMarketPrice")
    out["meta_range"] = meta.get("range")

    from .data_feed import NYSE_TZ

    stamps = block.get("timestamp") or []
    today = datetime.now(NYSE_TZ).date()
    dates = [datetime.fromtimestamp(t, NYSE_TZ) for t in stamps]
    out["bars"] = len(dates)
    out["newest"] = dates[-1].isoformat(timespec="minutes") if dates else None
    out["bars_today"] = sum(1 for d in dates if d.date() == today)
    # Bars before 09:30 ET today are, by definition, pre-market ones.
    out["premarket_bars_today"] = sum(
        1 for d in dates
        if d.date() == today and (d.hour, d.minute) < (9, 30)
    )
    return out


@router.get("/api/diagnostics/{ticker}")
async def api_diagnostics(ticker: str, period: str = "1mo"):
    """What each Yahoo endpoint actually returns for one ticker, right now.

    Price problems here are environment-specific: the deployed host gets
    different answers from Yahoo than a laptop does, and neither the logs nor
    the dashboard show which of the three sources disagrees. This puts the raw
    bar dates side by side so the question is settled with data instead of
    guesswork. Read-only, one ticker, on demand — and behind the dashboard
    password like every other API route.
    """
    try:
        symbol = Holding.create(ticker, 1, 1).ticker
    except HoldingError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc

    def _probe() -> dict:
        import yfinance as yf

        from .data_feed import get_market_session

        out: Dict[str, object] = {
            "ticker": symbol,
            "server_utc": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "market_session": get_market_session(),
            "yfinance_version": getattr(yf, "__version__", "unknown"),
        }

        def _tail(frame, source: str) -> None:
            """Last five bars as (date, close), or why there are none."""
            try:
                if frame is None or getattr(frame, "empty", True):
                    out[source] = "empty"
                    return
                if "Close" not in frame.columns:
                    out[source] = f"no Close column: {list(frame.columns)[:6]}"
                    return
                closes = frame["Close"].tail(5)
                stamp = (lambda i: str(i)) if source.startswith("intraday") else (
                    lambda i: str(i.date() if hasattr(i, "date") else i))
                out[source] = [
                    [stamp(idx),
                     None if pd.isna(v) else round(float(v), 2)]
                    for idx, v in closes.items()
                ]
                out[f"{source}_index_tz"] = str(getattr(frame.index, "tz", None))
            except Exception as exc:
                out[source] = f"{exc.__class__.__name__}: {exc}"

        try:
            batch = yf.download([symbol], period=period, auto_adjust=True,
                                progress=False, group_by="ticker", threads=False)
            if batch is not None and not batch.empty and hasattr(batch.columns, "levels"):
                batch = batch[symbol] if symbol in batch.columns.get_level_values(0) else batch
            _tail(batch, "download")
        except Exception as exc:
            out["download"] = f"{exc.__class__.__name__}: {exc}"

        try:
            _tail(yf.Ticker(symbol).history(period=period, auto_adjust=True), "history")
        except Exception as exc:
            out["history"] = f"{exc.__class__.__name__}: {exc}"

        # The intraday series is what the portfolio prices from during a
        # session. Several ranges are probed side by side because the range
        # itself turned out to decide whether Yahoo returns the current
        # partial day at all — asking for 5d silently dropped today's bars,
        # and the earlier version of this probe used 5d too, so it confirmed
        # the bug instead of exposing it.
        from .data_feed import INTRADAY_PERIOD, NYSE_TZ

        today = str(datetime.now(NYSE_TZ).date())
        for span in ("1d", "2d", "5d"):
            key = f"intraday_{span}"
            try:
                frame = yf.download([symbol], period=span, interval="5m",
                                    prepost=True, auto_adjust=True,
                                    progress=False, group_by="ticker", threads=False)
                if (frame is not None and not frame.empty
                        and hasattr(frame.columns, "levels")
                        and symbol in frame.columns.get_level_values(0)):
                    frame = frame[symbol]
                _tail(frame, key)
                bars = out.get(key)
                out[f"{key}_newest"] = bars[-1][0] if isinstance(bars, list) and bars else None
                out[f"{key}_has_today"] = bool(
                    isinstance(bars, list) and bars and today in bars[-1][0]
                )
            except Exception as exc:
                out[key] = f"{exc.__class__.__name__}: {exc}"

        out["period_in_use"] = INTRADAY_PERIOD

        # Same intraday question, asked of a control symbol. One ticker missing
        # today's bars can be the ticker; SPY missing them cannot.
        control = _CONTROL_FALLBACK if symbol == CONTROL_TICKER else CONTROL_TICKER
        out["control_ticker"] = control
        try:
            frame = yf.download([control], period=INTRADAY_PERIOD, interval="5m",
                                prepost=True, auto_adjust=True,
                                progress=False, group_by="ticker", threads=False)
            if (frame is not None and not frame.empty
                    and hasattr(frame.columns, "levels")
                    and control in frame.columns.get_level_values(0)):
                frame = frame[control]
            _tail(frame, "control_intraday")
            bars = out.get("control_intraday")
            out["control_intraday_newest"] = (
                bars[-1][0] if isinstance(bars, list) and bars else None
            )
            out["control_intraday_has_today"] = bool(
                isinstance(bars, list) and bars and today in bars[-1][0]
            )
        except Exception as exc:
            out["control_intraday"] = f"{exc.__class__.__name__}: {exc}"

        # And the same question asked of Yahoo directly, with yfinance out of
        # the path entirely — once per edge, since they can disagree.
        for host in CHART_HOSTS:
            key = f"raw_chart_{host.split('.')[0]}"
            try:
                out[key] = raw_chart_probe(symbol, host)
            except Exception as exc:
                out[key] = f"{exc.__class__.__name__}: {exc}"

        # The replacement source. A wrong key or an exhausted quota fails the
        # same way a working one does at the portfolio level — no live price,
        # fall back to Yahoo — so it needs somewhere to say which it is.
        from . import tiingo

        if not tiingo.is_configured():
            out["tiingo"] = "not configured (set TIINGO_API_KEY)"
        else:
            try:
                quote = tiingo.get_quotes([symbol]).get(symbol)
                out["tiingo"] = (
                    {"price": quote["price"], "as_of": str(quote["as_of"]),
                     "regular_close": quote["regular_close"],
                     "has_today": quote["as_of"] == datetime.now(NYSE_TZ).date()}
                    if quote else "configured, but no quote returned for this ticker"
                )
            except Exception as exc:
                out["tiingo"] = f"{exc.__class__.__name__}: {exc}"

        # The quote-summary endpoint. Worth asking separately because it is not
        # the chart backend and not reached the same way: different host path,
        # cookie+crumb auth, and it carries preMarketPrice/marketState as
        # fields rather than as bars. fast_info and the intraday series both
        # come from the chart endpoint, so their agreeing that today is missing
        # says nothing about this one.
        try:
            info = yf.Ticker(symbol).info or {}
            out["quote_summary"] = {
                name: info.get(name)
                for name in ("marketState", "regularMarketPrice", "regularMarketTime",
                             "preMarketPrice", "preMarketTime", "preMarketChangePercent",
                             "postMarketPrice", "postMarketTime", "regularMarketVolume",
                             "exchangeTimezoneName", "quoteSourceName")
            }
            stamp = info.get("regularMarketTime")
            if isinstance(stamp, (int, float)):
                out["quote_summary"]["regularMarketTime_et"] = str(
                    datetime.fromtimestamp(stamp, NYSE_TZ)
                )
        except Exception as exc:
            out["quote_summary"] = f"{exc.__class__.__name__}: {exc}"

        try:
            fast = yf.Ticker(symbol).fast_info
            out["fast_info"] = {
                name: getattr(fast, name, None)
                for name in ("last_price", "previous_close", "last_volume")
            }
        except Exception as exc:
            out["fast_info"] = f"{exc.__class__.__name__}: {exc}"

        return out

    try:
        return JSONResponse(await run_in_threadpool(_probe))
    except Exception as exc:
        logger.error("Diagnostics failed for %s: %s", symbol, exc, exc_info=True)
        raise HTTPException(
            status_code=502, detail=f"אבחון נכשל ({exc.__class__.__name__})"
        ) from exc


# ── Dashboard HTML ────────────────────────────────────────────────────────────

@router.get("/", response_class=HTMLResponse)
async def dashboard():
    return HTMLResponse(content=_HTML)


_HTML = """<!DOCTYPE html>
<html lang="he" dir="rtl">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Stock Monitor</title>
<script src="https://cdn.jsdelivr.net/npm/chart.js@4.4.4/dist/chart.umd.min.js"></script>
<style>
  /* ── Design tokens ─────────────────────────────────────────────────────────
     Two themes from one set of names, so every rule below is written once. The
     dark set is the default because that is what the page has always been and
     what a screen full of red and green numbers reads best against; the light
     set follows the operating system when it asks for it.

     Deliberately not pure black and not pure white: a lifted charcoal and a
     tinted off-white are easier to sit in front of for an hour, which is what
     this page is for. */
  :root {
    color-scheme: dark;
    --bg: #0c1017;
    --surface: #141a23;
    --raised: #1b222d;
    --border: #26303f;
    --border-soft: #1e2836;
    --text: #e9eef6;
    --muted: #8fa0b4;
    --blue: #5b9dff;
    --blue-strong: #3b82f6;
    --green: #34d399;
    --red: #f87171;
    --yellow: #fbbf24;
    --tint: 255 255 255;
    --shadow: 0 1px 2px rgb(0 0 0 / .3), 0 8px 24px -12px rgb(0 0 0 / .5);
    --shadow-lift: 0 2px 4px rgb(0 0 0 / .3), 0 16px 40px -16px rgb(0 0 0 / .6);
    --radius: 14px;
    --radius-sm: 9px;
  }
  @media (prefers-color-scheme: light) {
    :root {
      color-scheme: light;
      --bg: #f4f7fb;
      --surface: #ffffff;
      --raised: #f7f9fc;
      --border: #dfe6ef;
      --border-soft: #eaeff5;
      --text: #101826;
      --muted: #5d6b7f;
      --blue: #2563eb;
      --blue-strong: #1d4ed8;
      --green: #047857;
      --red: #dc2626;
      --yellow: #b45309;
      --tint: 15 23 42;
      --shadow: 0 1px 2px rgb(16 24 38 / .04), 0 8px 24px -14px rgb(16 24 38 / .18);
      --shadow-lift: 0 2px 6px rgb(16 24 38 / .06), 0 18px 44px -18px rgb(16 24 38 / .25);
    }
  }

  * { box-sizing: border-box; margin: 0; padding: 0; }
  /* A stack rather than a web font: every face here ships with the operating
     system, so Hebrew renders in the same typeface the rest of the machine
     uses and the page has nothing to wait on before it can draw text. */
  body {
    background: var(--bg); color: var(--text);
    font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", system-ui,
                 "Noto Sans Hebrew", "Arial Hebrew", Arial, sans-serif;
    font-size: 15px; line-height: 1.5;
    -webkit-font-smoothing: antialiased;
  }
  /* Every number on this page is meant to be compared with the one above it,
     so digits get a fixed advance width and columns line up. */
  .price, .summary b, .entry-stats b, .split-legend b, .preview b,
  td, th, .chip, #portfolio-total { font-variant-numeric: tabular-nums; }

  ::selection { background: color-mix(in srgb, var(--blue) 32%, transparent); }
  :focus-visible {
    outline: 2px solid var(--blue); outline-offset: 2px; border-radius: 4px;
  }
  ::-webkit-scrollbar { width: 11px; height: 11px; }
  ::-webkit-scrollbar-track { background: transparent; }
  ::-webkit-scrollbar-thumb {
    background: color-mix(in srgb, var(--muted) 32%, transparent);
    border-radius: 99px; border: 3px solid transparent; background-clip: content-box;
  }
  ::-webkit-scrollbar-thumb:hover { background-color: var(--muted); }

  header {
    background: color-mix(in srgb, var(--surface) 88%, transparent);
    backdrop-filter: blur(12px);
    border-bottom: 1px solid var(--border-soft);
    padding: 14px 28px; display: flex; align-items: center; gap: 14px;
    position: sticky; top: 0; z-index: 50;
  }
  header h1 { font-size: 1.06rem; font-weight: 650; letter-spacing: -0.01em; }
  #session-badge {
    padding: 3px 11px; border-radius: 99px; font-size: 0.74rem; font-weight: 600;
    background: color-mix(in srgb, var(--blue) 16%, transparent);
    color: var(--blue);
    border: 1px solid color-mix(in srgb, var(--blue) 34%, transparent);
  }
  #server-time { margin-inline-start: auto; color: var(--muted); font-size: 0.78rem; }
  #refresh-indicator {
    width: 8px; height: 8px; border-radius: 50%; background: var(--green);
    box-shadow: 0 0 0 3px color-mix(in srgb, var(--green) 18%, transparent);
    transition: background .3s ease, box-shadow .3s ease;
  }
  /* 1320, not 1200: the portfolio table carries eleven columns plus the row
     actions and needed the extra width to fit without a horizontal scroll. */
  main { padding: 26px; display: grid; gap: 22px; max-width: 1320px; margin: 0 auto; }

  .card {
    background: var(--surface); border: 1px solid var(--border-soft);
    border-radius: var(--radius); overflow: hidden; box-shadow: var(--shadow);
  }
  /* No uppercase and no letter-spacing: Hebrew has neither a capital form nor
     any tolerance for tracking — spacing its letters apart is the typographic
     equivalent of s p e l l i n g   o u t   a   w o r d. A card title is a
     heading, so it gets a heading's weight and colour instead of small grey
     caps pretending to be one. */
  .card-title {
    padding: 15px 20px; font-size: 0.95rem; font-weight: 640; color: var(--text);
    border-bottom: 1px solid var(--border-soft);
    display: flex; align-items: center; gap: 8px; flex-wrap: wrap;
  }
  .card-title .muted-hint { font-size: 0.8rem; }

  /* The card clips overflow, so a wide table has to scroll inside its own
     wrapper — otherwise the last columns (the row actions) are cut off on a
     narrow window or a phone. */
  #stocks-wrap, #alerts-wrap, #holdings-wrap, #atr-wrap, #sector-wrap { overflow-x: auto; }
  /* max-content, not 100%: the row-action buttons cannot wrap, so a table
     pinned to the container width has them clipped instead of scrolled. */
  #holdings-wrap table { width: max-content; min-width: 100%; }
  #holdings-wrap td, #holdings-wrap th { padding-inline: 14px; }
  /* Icons rather than labels: with eleven columns the words pushed the actions
     off-screen. Each button carries a title, so hovering still explains it. */
  .row-actions { white-space: nowrap; }
  .row-actions .btn {
    padding: 6px; margin-inline-start: 3px; line-height: 0;
    color: var(--muted); background: transparent; border-color: transparent;
  }
  .row-actions .btn:hover { color: var(--text); background: var(--raised); border-color: var(--border); }
  .row-actions .btn.danger:hover { color: var(--red); border-color: color-mix(in srgb, var(--red) 40%, transparent); }
  .row-actions svg { width: 16px; height: 16px; display: block; }
  /* The page is RTL, but most of what it shows is not: tickers, prices and
     percentages are Latin/numeric. Picking each element's direction from its
     own first strong character makes "45 ימים" read RTL while "-$134.00" and
     "AMZN" read LTR. Without it a leading currency sign or minus is treated as
     neutral and lands on the wrong end of the number.
     Table *cells* are excluded: they hold several elements whose order must
     follow the page, so the first row-action button stays rightmost. Header
     cells are single strings with no such ordering, and need it — "ATR%"
     otherwise renders as "%ATR". */
  th, .chip, .entry-stats b, .summary b, .news-meta, .split-legend span,
  #portfolio-total {
    unicode-bidi: plaintext;
  }
  /* Always LTR, never auto-detected: a timestamp ending in "UTC" has its only
     strong character at the end, which flips the whole string. */
  #server-time, #build-label, .alert-ts { direction: ltr; unicode-bidi: isolate; }
  /* Ticker and amount fields are typed left-to-right whatever the page does. */
  input[type="number"], input[type="date"], #f-ticker, #w-symbol {
    direction: ltr; text-align: left;
  }

  table { width: 100%; border-collapse: collapse; }
  th {
    padding: 11px 20px; text-align: start; font-size: 0.76rem; color: var(--muted);
    font-weight: 600; border-bottom: 1px solid var(--border-soft);
    background: var(--raised); position: sticky; top: 0; z-index: 1;
    white-space: nowrap;
  }
  td {
    padding: 13px 20px; font-size: 0.88rem;
    border-bottom: 1px solid var(--border-soft);
  }
  tr:last-child td { border-bottom: none; }
  tbody tr { transition: background .12s ease; }
  tbody tr:hover td { background: rgb(var(--tint) / .035); }

  .symbol { font-weight: 700; color: var(--blue); letter-spacing: .01em; }
  .price  { font-weight: 650; font-size: 0.94rem; }
  .up     { color: var(--green); }
  .down   { color: var(--red); }
  .flat   { color: var(--muted); }
  .volume { color: var(--muted); font-size: 0.8rem; }
  .session-tag {
    display: inline-block; padding: 3px 9px; border-radius: 99px;
    font-size: 0.71rem; font-weight: 600;
  }
  .session-regular { background: color-mix(in srgb, var(--green) 15%, transparent); color: var(--green); }
  .session-pre     { background: color-mix(in srgb, var(--yellow) 15%, transparent); color: var(--yellow); }
  .session-after   { background: color-mix(in srgb, var(--blue) 15%, transparent); color: var(--blue); }
  .session-closed  { background: rgb(var(--tint) / .07); color: var(--muted); }

  .alert-row td { font-size: 0.85rem; }
  .sev-INFO     { color: var(--blue); }
  .sev-WARNING  { color: var(--yellow); }
  .sev-CRITICAL { color: var(--red); }
  .alert-msg { color: var(--text); }
  .alert-ts  { color: var(--muted); font-size: 0.78rem; white-space: nowrap; }

  #no-stocks, #no-alerts { padding: 40px; text-align: center; color: var(--muted); font-size: 0.9rem; }

  .progress-bar {
    height: 2px; background: transparent; position: fixed; top: 0; left: 0;
    width: 100%; z-index: 999;
  }
  #progress {
    height: 100%; width: 0%; transition: width linear;
    background: linear-gradient(90deg, var(--blue), var(--green));
  }

  /* ── Tabs ──────────────────────────────────────────────────────────────────
     Pills rather than a hairline underline: the underline made the active tab
     hard to find at a glance among seven, and gave the row nothing to sit on. */
  .tabs {
    display: flex; gap: 4px; flex-wrap: wrap; padding: 5px;
    background: var(--surface); border: 1px solid var(--border-soft);
    border-radius: 99px; box-shadow: var(--shadow);
  }
  .tab {
    padding: 8px 16px; cursor: pointer; border: none; background: none;
    color: var(--muted); font-size: 0.87rem; font-weight: 550; font-family: inherit;
    border-radius: 99px; transition: color .15s ease, background .15s ease;
  }
  .tab:hover { color: var(--text); background: rgb(var(--tint) / .05); }
  .tab.active {
    color: #fff; background: var(--blue-strong);
    box-shadow: 0 2px 10px -2px color-mix(in srgb, var(--blue-strong) 60%, transparent);
  }
  .panel { display: none; }
  .panel.active { display: grid; gap: 22px; }

  /* ── Buttons ───────────────────────────────────────────────────────────── */
  button.btn {
    background: var(--raised); color: var(--text); border: 1px solid var(--border);
    padding: 7px 13px; border-radius: var(--radius-sm); cursor: pointer;
    font-size: 0.82rem; font-weight: 550; font-family: inherit;
    margin-inline-start: 5px;
    transition: background .15s ease, border-color .15s ease, transform .06s ease;
  }
  button.btn:hover { background: color-mix(in srgb, var(--text) 8%, var(--raised)); }
  button.btn:active { transform: translateY(1px); }
  button.btn:disabled { opacity: .5; cursor: not-allowed; }
  button.btn.primary {
    background: var(--blue-strong); border-color: var(--blue-strong); color: #fff;
    box-shadow: 0 2px 10px -3px color-mix(in srgb, var(--blue-strong) 70%, transparent);
  }
  button.btn.primary:hover { background: var(--blue); border-color: var(--blue); }
  .card-actions {
    padding: 13px 20px; border-bottom: 1px solid var(--border-soft);
    display: flex; align-items: center; gap: 8px; flex-wrap: wrap;
  }

  /* ── Risk banners ──────────────────────────────────────────────────────── */
  .banner {
    padding: 13px 16px; font-size: 0.87rem; border-radius: var(--radius-sm);
    line-height: 1.6;
  }
  .banner.ok {
    background: color-mix(in srgb, var(--green) 10%, transparent);
    border: 1px solid color-mix(in srgb, var(--green) 32%, transparent); color: var(--green);
  }
  .banner.warn {
    background: color-mix(in srgb, var(--red) 10%, transparent);
    border: 1px solid color-mix(in srgb, var(--red) 32%, transparent); color: var(--red);
  }
  .banner code {
    background: rgb(var(--tint) / .09); padding: 1px 6px; border-radius: 5px;
    font-size: 0.92em;
  }

  /* ── Charts ────────────────────────────────────────────────────────────── */
  .charts { display: grid; grid-template-columns: 1fr 1fr; gap: 22px; }
  @media (max-width: 780px) { .charts { grid-template-columns: 1fr; } }
  .chart-box { padding: 20px; height: 320px; position: relative; }

  /* ── Modal ─────────────────────────────────────────────────────────────── */
  .modal-overlay {
    display: none; position: fixed; inset: 0;
    background: rgb(3 6 12 / .68); backdrop-filter: blur(3px);
    align-items: center; justify-content: center; z-index: 1000; padding: 20px;
  }
  .modal-overlay.open { display: flex; }
  .modal {
    background: var(--surface); border: 1px solid var(--border);
    border-radius: var(--radius); padding: 24px; width: 340px;
    max-height: 90vh; overflow-y: auto; box-shadow: var(--shadow-lift);
  }
  .modal h3 { font-size: 1.02rem; font-weight: 640; margin-bottom: 16px; }
  .modal label {
    display: block; font-size: 0.78rem; color: var(--muted); font-weight: 550;
    margin: 12px 0 5px;
  }
  .modal input, .modal select, .modal textarea {
    width: 100%; padding: 9px 11px; border-radius: var(--radius-sm);
    border: 1px solid var(--border); background: var(--bg); color: var(--text);
    font-size: 0.9rem; font-family: inherit;
    transition: border-color .15s ease, box-shadow .15s ease;
  }
  .modal input:focus, .modal select:focus, .modal textarea:focus {
    outline: none; border-color: var(--blue);
    box-shadow: 0 0 0 3px color-mix(in srgb, var(--blue) 20%, transparent);
  }
  .modal input:disabled { color: var(--muted); background: var(--raised); }
  .muted-hint { color: var(--muted); font-weight: 400; }
  .sector-cell {
    cursor: pointer; border-bottom: 1px dashed var(--border);
    transition: color .15s ease, border-color .15s ease;
  }
  .sector-cell:hover { color: var(--blue); border-bottom-color: var(--blue); }
  .sector-cell.unknown { color: var(--yellow); }
  .index-detail { color: var(--muted); font-size: 0.78rem; margin-top: 10px; }
  .split-legend { display: flex; gap: 20px; font-size: 0.82rem; flex-wrap: wrap; }
  .dot {
    display: inline-block; width: 9px; height: 9px; border-radius: 50%;
    margin-inline-end: 7px;
  }
  .modal-actions { display: flex; gap: 8px; margin-top: 20px; }
  .modal-actions .btn { flex: 1; margin-inline-start: 0; text-align: center; }
  .form-error, .error { color: var(--red); font-size: 0.79rem; margin-top: 8px; min-height: 15px; }
  .empty { padding: 44px 20px; text-align: center; color: var(--muted); font-size: 0.9rem; }
  .analysis-text { padding: 20px; white-space: pre-wrap; line-height: 1.75; font-size: 0.9rem; }
  #build-label { color: var(--muted); font-size: 0.72rem; }

  /* ── Watchlist chips ───────────────────────────────────────────────────── */
  .chips { display: flex; flex-wrap: wrap; gap: 8px; padding: 16px 20px; }
  .chip {
    display: inline-flex; align-items: center; gap: 7px; padding: 5px 12px;
    border-radius: 99px;
    background: color-mix(in srgb, var(--blue) 12%, transparent);
    border: 1px solid color-mix(in srgb, var(--blue) 30%, transparent);
    color: var(--blue); font-size: 0.82rem; font-weight: 600;
    transition: background .15s ease;
  }
  .chip:hover { background: color-mix(in srgb, var(--blue) 20%, transparent); }
  .chip button {
    background: none; border: none; color: currentColor; cursor: pointer;
    font-size: 1rem; line-height: 1; padding: 0; font-family: inherit; opacity: .55;
    transition: opacity .15s ease, color .15s ease;
  }
  .chip button:hover { opacity: 1; color: var(--red); }
  .inline-form { display: flex; gap: 8px; padding: 0 20px 16px; flex-wrap: wrap; }
  .inline-form input {
    padding: 7px 11px; border-radius: var(--radius-sm); border: 1px solid var(--border);
    background: var(--bg); color: var(--text); font-size: 0.85rem;
    font-family: inherit; width: 150px;
  }
  .inline-form input:focus {
    outline: none; border-color: var(--blue);
    box-shadow: 0 0 0 3px color-mix(in srgb, var(--blue) 20%, transparent);
  }

  /* ── Trade journal ─────────────────────────────────────────────────────── */
  .summary {
    display: flex; flex-wrap: wrap; gap: 12px; padding: 18px 20px;
  }
  .summary div {
    font-size: 0.79rem; color: var(--muted); flex: 1; min-width: 130px;
    background: var(--raised); border: 1px solid var(--border-soft);
    border-radius: var(--radius-sm); padding: 12px 14px;
  }
  .summary b {
    display: block; font-size: 1.32rem; color: var(--text);
    font-weight: 650; margin-top: 4px; letter-spacing: -0.02em;
  }
  .journal { display: grid; gap: 16px; }
  .entry {
    background: var(--surface); border: 1px solid var(--border-soft);
    border-radius: var(--radius); box-shadow: var(--shadow); overflow: hidden;
  }
  .entry-head {
    display: flex; align-items: center; gap: 10px; flex-wrap: wrap;
    padding: 15px 20px; border-bottom: 1px solid var(--border-soft);
  }
  .entry-head .grow { flex: 1; }
  .light {
    display: inline-block; width: 11px; height: 11px; border-radius: 50%;
    flex-shrink: 0;
  }
  .light-green  { background: var(--green); box-shadow: 0 0 0 3px color-mix(in srgb, var(--green) 22%, transparent); }
  .light-orange { background: var(--yellow); box-shadow: 0 0 0 3px color-mix(in srgb, var(--yellow) 22%, transparent); }
  .light-red    { background: var(--red); box-shadow: 0 0 0 3px color-mix(in srgb, var(--red) 22%, transparent); }
  .light-none   { background: var(--border); }
  .badge {
    padding: 3px 9px; border-radius: 99px; font-size: 0.71rem; font-weight: 600;
    background: color-mix(in srgb, var(--yellow) 15%, transparent); color: var(--yellow);
  }
  .entry-stats {
    display: grid; grid-template-columns: repeat(auto-fit, minmax(115px, 1fr));
    gap: 14px; padding: 16px 20px; border-bottom: 1px solid var(--border-soft);
  }
  .entry-stats span { font-size: 0.75rem; color: var(--muted); display: block; }
  .entry-stats b { font-size: 0.96rem; font-weight: 620; }
  .entry-section { padding: 16px 20px; border-bottom: 1px solid var(--border-soft); }
  .entry-section:last-child { border-bottom: none; }
  /* Same reasoning as .card-title: no caps, no tracking, because Hebrew has
     neither. */
  .entry-section h4 {
    font-size: 0.84rem; color: var(--text); margin-bottom: 9px; font-weight: 620;
    display: flex; align-items: center; gap: 7px;
  }
  .entry-section .body { white-space: pre-wrap; line-height: 1.75; font-size: 0.88rem; }
  textarea.note {
    width: 100%; min-height: 72px; padding: 10px 12px; border-radius: var(--radius-sm);
    border: 1px solid var(--border); background: var(--bg); color: var(--text);
    font-size: 0.88rem; font-family: inherit; resize: vertical; line-height: 1.6;
    transition: border-color .15s ease, box-shadow .15s ease;
  }
  textarea.note:focus {
    outline: none; border-color: var(--blue);
    box-shadow: 0 0 0 3px color-mix(in srgb, var(--blue) 20%, transparent);
  }
  .save-hint { font-size: 0.76rem; color: var(--green); margin-inline-start: 8px; }

  /* ── News ──────────────────────────────────────────────────────────────── */
  .news-item {
    padding: 15px 20px; border-bottom: 1px solid var(--border-soft);
    transition: background .12s ease;
  }
  .news-item:hover { background: rgb(var(--tint) / .03); }
  .news-item:last-child { border-bottom: none; }
  .news-item a {
    color: var(--text); text-decoration: none; font-size: 0.91rem;
    line-height: 1.55; font-weight: 550;
  }
  .news-item a:hover { color: var(--blue); }
  .news-meta { color: var(--muted); font-size: 0.76rem; margin-top: 5px; }
  .news-fresh { color: var(--yellow); font-weight: 600; }
  .ext-price { font-size: 0.78rem; }

  /* ── Portfolio chat ────────────────────────────────────────────────────────
     The log scrolls, the composer does not: the input stays reachable however
     long the conversation gets. */
  .chat-card { display: flex; flex-direction: column; }
  .chat-log {
    padding: 20px; min-height: 260px; max-height: 55vh; overflow-y: auto;
    display: flex; flex-direction: column; gap: 14px;
  }
  .chat-msg {
    max-width: 78%; padding: 11px 15px; border-radius: 16px; line-height: 1.65;
    font-size: 0.89rem; box-shadow: var(--shadow);
  }
  /* The user's own words sit on the start edge, the reply opposite — logical
     properties, so the sides follow the page direction rather than fighting it. */
  .chat-msg.user {
    align-self: flex-start; background: var(--blue-strong); color: #fff;
    border-start-start-radius: 5px;
  }
  .chat-msg.assistant {
    align-self: flex-end; background: var(--raised);
    border: 1px solid var(--border-soft); border-start-end-radius: 5px;
  }
  .chat-msg.error { align-self: flex-end; border-color: var(--red); color: var(--red); }
  /* Model replies arrive as plain text with real newlines in them.
     Deliberately not direction-detected per element, unlike the table cells: it
     picks paragraph direction from the first strong character, and a Hebrew
     reply very often opens with a Latin ticker ("ORCU היא 30% מהתיק"). That
     one word would flip the whole sentence to LTR. Inheriting the page's
     direction is right, and the bidi algorithm still places the ticker
     correctly inside it. */
  .chat-msg .body { white-space: pre-wrap; }
  .chat-empty {
    color: var(--muted); text-align: center; padding: 40px 16px;
    line-height: 1.7; font-size: 0.89rem;
  }
  .chat-composer {
    display: flex; gap: 10px; padding: 14px 20px;
    border-top: 1px solid var(--border-soft); align-items: flex-end;
  }
  .chat-composer textarea {
    flex: 1; resize: vertical; min-height: 46px; font: inherit;
    background: var(--bg); color: var(--text); line-height: 1.6;
    border: 1px solid var(--border); border-radius: var(--radius-sm); padding: 11px 13px;
    transition: border-color .15s ease, box-shadow .15s ease;
  }
  .chat-composer textarea:focus {
    outline: none; border-color: var(--blue);
    box-shadow: 0 0 0 3px color-mix(in srgb, var(--blue) 20%, transparent);
  }
  .chat-buttons { display: flex; flex-direction: column; gap: 6px; }
  .chat-buttons .btn { margin-inline-start: 0; }
  .chat-note {
    padding: 0 20px 16px; color: var(--muted); font-size: 0.77rem; line-height: 1.6;
  }
  /* Marks the reply that is still being written, so a pause reads as the model
     thinking rather than as the page having stopped. */
  .chat-msg.streaming .body::after {
    content: '▍'; color: var(--muted); animation: chat-blink 1s steps(2) infinite;
  }
  @keyframes chat-blink { 50% { opacity: 0; } }

  /* Under the price rather than beside it: as its own column the as-of date
     pushed the row actions off the edge. */
  .price-date { font-size: 0.72rem; margin-top: 3px; white-space: nowrap; }
  /* The currency a price is quoted in. Muted and small: it qualifies the
     number without competing with it, but agorot vs shekels is a factor of a
     hundred, so it can never be dropped. */
  .unit { font-size: 0.72rem; color: var(--muted); }
  /* The averaged result, shown before committing: the arithmetic is the whole
     point of the dialog, so it should be visible rather than taken on trust. */
  .preview {
    margin-top: 16px; padding: 12px 14px; border-radius: var(--radius-sm);
    background: color-mix(in srgb, var(--blue) 9%, transparent);
    border: 1px solid color-mix(in srgb, var(--blue) 26%, transparent);
    font-size: 0.84rem; line-height: 1.7; min-height: 42px;
  }

  /* ── Narrow screens ────────────────────────────────────────────────────── */
  @media (max-width: 640px) {
    header { padding: 12px 16px; }
    main { padding: 16px; gap: 16px; }
    .tabs { border-radius: var(--radius); }
    .card-title, .card-actions, .entry-head, .entry-stats, .entry-section { padding-inline: 16px; }
    th, td { padding-inline: 14px; }
    .chat-msg { max-width: 92%; }
    #server-time { font-size: 0.72rem; }
  }
</style>
</head>
<body>
<div class="progress-bar"><div id="progress"></div></div>

<header>
  <div id="refresh-indicator"></div>
  <h1>Stock Monitor</h1>
  <span id="session-badge">—</span>
  <span id="build-label"></span>
  <span id="server-time">Loading…</span>
</header>

<main>
  <div class="tabs">
    <button class="tab active" data-panel="live">מעקב חי</button>
    <button class="tab" data-panel="portfolio">התיק שלי</button>
    <button class="tab" data-panel="chat">שיחה על התיק</button>
    <button class="tab" data-panel="journal">יומן מסחר</button>
    <button class="tab" data-panel="news">חדשות מתפרצות</button>
    <button class="tab" data-panel="atr">חשיפת תנודתיות (ATR)</button>
    <button class="tab" data-panel="sector">פיזור סקטוריאלי</button>
  </div>

  <!-- ═══ Live monitoring (original view) ═══ -->
  <div id="panel-live" class="panel active">
    <div class="card">
      <div class="card-title">מניות במעקב</div>
      <div id="watchlist-chips" class="chips"><span class="volume">טוען…</span></div>
      <div class="inline-form">
        <input id="w-symbol" placeholder="טיקר חדש" maxlength="16" autocomplete="off">
        <button class="btn primary" onclick="addWatch()">+ הוספה למעקב</button>
        <span id="w-error" class="down" style="font-size:.78rem;align-self:center"></span>
      </div>
    </div>

    <div class="card">
      <div class="card-title">Live Prices</div>
      <div id="stocks-wrap">
        <div id="no-stocks">Waiting for first data poll (up to 60 seconds)…</div>
      </div>
    </div>

    <div class="card">
      <div class="card-title">Recent Alerts</div>
      <div id="alerts-wrap">
        <div id="no-alerts">No alerts yet.</div>
      </div>
    </div>
  </div>

  <!-- ═══ Portfolio ═══ -->
  <div id="panel-portfolio" class="panel">
    <div class="card">
      <div class="card-title">הפוזיציות שלי</div>
      <div class="card-actions">
        <button class="btn primary" onclick="openModal()">+ הוספת פוזיציה</button>
        <button class="btn" onclick="analyzePortfolio()">ניתוח AI של התיק</button>
        <button class="btn" onclick="loadPortfolio()">רענון</button>
        <button class="btn" onclick="exportExcel(this)" title="הורדת התיק ויומן המסחר כקובץ Excel">הורדת אקסל</button>
        <span id="portfolio-total" class="volume" style="margin-inline-start:12px"></span>
      </div>
      <div id="holdings-wrap"><div class="empty">טוען…</div></div>
    </div>

    <div class="card" id="analysis-card" style="display:none">
      <div class="card-title" id="analysis-title">ניתוח AI</div>
      <div id="analysis-body" class="analysis-text">—</div>
    </div>

    <div class="charts">
      <div class="card">
        <div class="card-title">חלוקה לפי סקטורים</div>
        <div class="chart-box"><canvas id="sectorChart"></canvas></div>
      </div>
      <div class="card">
        <div class="card-title">מדדים מול מניות בודדות</div>
        <div class="chart-box"><canvas id="indexChart"></canvas></div>
        <div style="padding:0 18px 16px">
          <div class="split-legend" id="split-legend"></div>
          <div id="index-detail" class="index-detail"></div>
        </div>
      </div>
    </div>
  </div>

  <!-- ═══ Portfolio chat ═══ -->
  <div id="panel-chat" class="panel">
    <div class="card chat-card">
      <div class="card-title">
        שיחה על התיק
        <span class="muted-hint">— התיק נקרא מחדש בכל הודעה, כך שהתשובות מבוססות על המחירים הנוכחיים</span>
      </div>
      <div id="chat-log" class="chat-log"></div>
      <div class="chat-composer">
        <textarea id="chat-input" rows="2" placeholder="לדוגמה: ORCU תפסה 30% מהתיק — כדאי לצמצם?"
                  onkeydown="chatKey(event)"></textarea>
        <div class="chat-buttons">
          <button class="btn primary" id="chat-send" onclick="sendChat()">שליחה</button>
          <button class="btn" onclick="clearChat()" title="מוחק את היסטוריית השיחה">ניקוי</button>
        </div>
      </div>
      <div class="chat-note">
        תמיכה בקבלת החלטות — לא ייעוץ השקעות. השיחה נשמרת בזיכרון בלבד ונמחקת בהפעלה מחדש של השרת.
      </div>
    </div>
  </div>

  <!-- ═══ Trade journal ═══ -->
  <div id="panel-journal" class="panel">
    <div class="card">
      <div class="card-title">סיכום יומן המסחר</div>
      <div class="summary" id="journal-summary"><div class="volume">טוען…</div></div>
      <div class="card-actions" style="border-top:1px solid var(--border);border-bottom:none">
        <button class="btn" onclick="loadJournal()">רענון</button>
      </div>
    </div>
    <div id="journal-wrap" class="journal"></div>
  </div>

  <!-- ═══ Breaking news ═══ -->
  <div id="panel-news" class="panel">
    <div class="card">
      <div class="card-title">חדשות על מניות בתיק</div>
      <div class="card-actions">
        <button class="btn" onclick="loadNews(true)">סריקה מחדש</button>
        <span id="news-scanned" class="volume" style="margin-inline-start:12px"></span>
      </div>
      <div id="news-wrap"><div class="empty">טוען…</div></div>
    </div>
  </div>

  <!-- ═══ ATR volatility ═══ -->
  <div id="panel-atr" class="panel">
    <div id="atr-banner" class="banner ok">טוען…</div>
    <div class="card">
      <div class="card-title">מניות בתנודתיות גבוהה</div>
      <div id="atr-wrap"><div class="empty">—</div></div>
    </div>
  </div>

  <!-- ═══ Sector diversification ═══ -->
  <div id="panel-sector" class="panel">
    <div id="sector-banner" class="banner ok">טוען…</div>
    <div class="card">
      <div class="card-title">משקלים לפי סקטור</div>
      <div id="sector-wrap"><div class="empty">—</div></div>
    </div>
  </div>
</main>

<!-- ═══ Add / edit position modal ═══ -->
<div class="modal-overlay" id="modal">
  <div class="modal">
    <h3 id="modal-title">הזנת פוזיציה</h3>
    <label for="f-ticker">טיקר</label>
    <input id="f-ticker" placeholder="לדוגמה: AMZN, POLI.TA" maxlength="16" autocomplete="off"
           oninput="updateCurrencyHint()">
    <label for="f-qty">כמות מניות</label>
    <input id="f-qty" type="number" min="0.0001" step="any" placeholder="לדוגמה: 10">
    <label for="f-price">מחיר כניסה (למניה) <span class="muted-hint" id="f-price-unit"></span></label>
    <input id="f-price" type="number" min="0.0001" step="any" placeholder="לדוגמה: 187.50">
    <label for="f-date">תאריך קנייה <span class="muted-hint">(אופציונלי — מחשב זמן החזקה)</span></label>
    <input id="f-date" type="date">
    <label for="f-sector">סקטור <span class="muted-hint">(אופציונלי — ממלא אוטומטית אם ריק)</span></label>
    <input id="f-sector" list="sector-options" maxlength="64" placeholder="לדוגמה: Technology" autocomplete="off">
    <datalist id="sector-options">
      <option value="Technology"><option value="Healthcare"><option value="Financial Services">
      <option value="Consumer Cyclical"><option value="Consumer Defensive"><option value="Energy">
      <option value="Basic Materials"><option value="Industrials"><option value="Utilities">
      <option value="Real Estate"><option value="Communication Services">
    </datalist>
    <label for="f-asset-type">סוג נכס</label>
    <select id="f-asset-type">
      <option value="">זיהוי אוטומטי</option>
      <option value="stock">מניה בודדת</option>
      <option value="etf">מדד / קרן סל</option>
    </select>
    <div class="form-error" id="f-error"></div>
    <div class="modal-actions">
      <button class="btn primary" onclick="saveHolding()">שמירה</button>
      <button class="btn" onclick="closeModal()">ביטול</button>
    </div>
  </div>
</div>

<!-- ═══ Add-to-position modal ═══ -->
<!-- ═══ Correct a recorded sale ═══ -->
<div class="modal-overlay" id="revise-modal">
  <div class="modal">
    <h3 id="revise-title">תיקון עסקה</h3>
    <div class="volume" id="revise-hint" style="font-size:.8rem;margin-bottom:6px"></div>
    <label for="r-qty">כמות שנמכרה</label>
    <input id="r-qty" type="number" min="0.0001" step="any">
    <label for="r-entry">מחיר כניסה <span class="muted-hint" id="r-unit"></span></label>
    <input id="r-entry" type="number" min="0.0001" step="any">
    <label for="r-exit">מחיר יציאה <span class="muted-hint" id="r-unit-exit"></span></label>
    <input id="r-exit" type="number" min="0.0001" step="any">
    <label for="r-bought">תאריך רכישה</label>
    <input id="r-bought" type="date">
    <label for="r-sold">תאריך מכירה</label>
    <input id="r-sold" type="date">
    <div class="preview" id="revise-preview">—</div>
    <div class="error" id="r-error"></div>
    <div class="modal-actions">
      <button class="btn" onclick="closeRevise()">ביטול</button>
      <button class="btn primary" onclick="confirmRevise()">שמירה</button>
    </div>
  </div>
</div>

<div class="modal-overlay" id="add-modal">
  <div class="modal">
    <h3 id="add-title">הוספה לפוזיציה</h3>
    <div class="volume" id="add-current" style="font-size:.8rem;margin-bottom:6px"></div>
    <label for="a-qty">כמה מניות קנית</label>
    <input id="a-qty" type="number" min="0.0001" step="any" placeholder="לדוגמה: 3">
    <label for="a-price">באיזה מחיר (למניה)</label>
    <input id="a-price" type="number" min="0.0001" step="any" placeholder="לדוגמה: 392.00">
    <label for="a-date">תאריך הקנייה <span class="muted-hint">(רק אם לא נרשם קודם)</span></label>
    <input id="a-date" type="date">
    <div class="preview" id="add-preview">—</div>
    <div class="form-error" id="a-error"></div>
    <div class="modal-actions">
      <button class="btn primary" onclick="confirmAdd()">הוספה</button>
      <button class="btn" onclick="closeAdd()">ביטול</button>
    </div>
  </div>
</div>

<!-- ═══ Sell modal ═══ -->
<div class="modal-overlay" id="sell-modal">
  <div class="modal">
    <h3 id="sell-title">מכירת פוזיציה</h3>
    <label>כמות למכירה <span class="muted-hint" id="sell-held"></span></label>
    <input id="s-qty" type="number" min="0.0001" step="any">
    <div style="margin-top:6px">
      <button class="btn" onclick="fillSell(1)">הכל</button>
      <button class="btn" onclick="fillSell(0.5)">50%</button>
      <button class="btn" onclick="fillSell(0.25)">25%</button>
    </div>
    <label for="s-price">מחיר מכירה (למניה)</label>
    <input id="s-price" type="number" min="0.0001" step="any">
    <label for="s-date">תאריך המכירה</label>
    <input id="s-date" type="date">
    <div class="form-error" id="s-error"></div>
    <div class="modal-actions">
      <button class="btn primary" onclick="confirmSell()">רישום מכירה</button>
      <button class="btn" onclick="closeSell()">ביטול</button>
    </div>
  </div>
</div>

<script>
const INTERVAL = 60000;
let nextRefresh = Date.now() + INTERVAL;

function fmt(n) {
  if (n >= 1e9) return (n/1e9).toFixed(1)+'B';
  if (n >= 1e6) return (n/1e6).toFixed(1)+'M';
  if (n >= 1e3) return (n/1e3).toFixed(0)+'K';
  return n.toString();
}

function sessionClass(s) { return 'session-'+s; }
function sessionLabel(s) {
  return {pre:'Pre-Market', regular:'Regular', after:'After-Hours', closed:'Closed'}[s] || s;
}

/* The session field is the *New York* session. For a Tel Aviv listing that
   says nothing true — the screenshot that prompted this showed Teva tagged
   "Pre-Market" at 12:45 ET, by which time TASE had been shut for hours. Rather
   than assert Tel Aviv hours this code has no way to verify, the row is
   labelled with its exchange and the "עודכן" column carries freshness. */
function sessionCell(s) {
  const code = String(s.currency || '').toUpperCase();
  if (code === 'ILA' || code === 'ILS') {
    return `<span class="session-tag session-closed" ` +
           `title="שעות המסחר בת״א שונות מניו יורק — הסשן האמריקאי לא חל כאן">ת״א</span>`;
  }
  return `<span class="session-tag ${sessionClass(s.session)}">${sessionLabel(s.session)}</span>`;
}

function pctCell(val) {
  if (val == null) return '<span class="flat">—</span>';
  const cls  = val > 0 ? 'up' : val < 0 ? 'down' : 'flat';
  const sign = val >= 0 ? '+' : '';
  return `<bdi class="${cls}">${sign}${val.toFixed(2)}%</bdi>`;
}

function renderStocks(stocks) {
  if (!stocks.length) return;
  const html = `<table>
    <thead><tr>
      <th>סמל</th><th>מחיר</th>
      <th>שינוי יומי</th>
      <th>מסגירה</th>
      <th>נפח</th><th>גבוה / נמוך</th><th>סשן</th><th>עודכן</th>
    </tr></thead>
    <tbody>${stocks.map(s => {
      const scVal = s.since_close_pct != null ? s.since_close_pct : s.from_open_pct;
      // Every figure in the row is a price, so every one takes the symbol's
      // own currency. A hardcoded $ here is what made Teva read as $10,500.
      const hi = s.day_high != null ? nativeMoney(s.day_high, s.currency) : '—';
      const lo = s.day_low  != null ? nativeMoney(s.day_low, s.currency)  : '—';
      return `<tr>
        <td><span class="symbol">${s.symbol}</span></td>
        <td><span class="price">${nativeMoney(s.price, s.currency)}</span></td>
        <td>${pctCell(s.change_pct)}</td>
        <td>${pctCell(scVal)}</td>
        <td><span class="volume">${fmt(s.volume)}</span></td>
        <td><span class="volume">${hi} / ${lo}</span></td>
        <td>${sessionCell(s)}</td>
        <td><span class="volume">${s.updated}</span></td>
      </tr>`;
    }).join('')}</tbody>
  </table>`;
  document.getElementById('stocks-wrap').innerHTML = html;
}

function renderAlerts(alerts) {
  if (!alerts.length) { document.getElementById('alerts-wrap').innerHTML = '<div id="no-alerts">No alerts yet.</div>'; return; }
  const html = `<table>
    <thead><tr><th>Time</th><th>Symbol</th><th>Type</th><th>Message</th></tr></thead>
    <tbody>${alerts.map(a => `<tr class="alert-row">
      <td class="alert-ts">${a.timestamp}</td>
      <td><span class="symbol">${a.symbol}</span></td>
      <td><span class="sev-${a.severity}">${a.severity}</span></td>
      <td class="alert-msg">${a.message}</td>
    </tr>`).join('')}</tbody>
  </table>`;
  document.getElementById('alerts-wrap').innerHTML = html;
}

async function refresh() {
  document.getElementById('refresh-indicator').style.background = '#d29922';
  try {
    const r = await fetch('/api/status');
    const data = await r.json();
    renderStocks(data.stocks);
    renderAlerts(data.alerts);
    document.getElementById('server-time').textContent = data.server_time;
    const session = data.stocks[0]?.session || 'closed';
    const badge = document.getElementById('session-badge');
    badge.textContent = sessionLabel(session);
    badge.className = '';
    badge.style.cssText = '';
    const colors = {regular:'#3fb950',pre:'#d29922',after:'#58a6ff',closed:'#8b949e'};
    badge.style.cssText = `padding:3px 10px;border-radius:20px;font-size:.75rem;font-weight:600;
      background:${colors[session]}22;color:${colors[session]};border:1px solid ${colors[session]}`;
    document.getElementById('refresh-indicator').style.background = '#3fb950';
  } catch(e) {
    document.getElementById('refresh-indicator').style.background = '#f85149';
  }
  nextRefresh = Date.now() + INTERVAL;
}

function tickProgress() {
  const pct = Math.max(0, ((INTERVAL - (nextRefresh - Date.now())) / INTERVAL) * 100);
  document.getElementById('progress').style.width = pct + '%';
  requestAnimationFrame(tickProgress);
}

/* ═══════════════════ Portfolio ═══════════════════ */

const CHART_COLORS = ['#58a6ff','#bc8cff','#3fb950','#d29922','#f85149',
                      '#39c5cf','#db61a2','#a5d6ff','#ff9f45','#8b949e'];
let sectorChart = null, indexChart = null, currentPositions = [];

/* Inline SVG rather than emoji for the row actions.
   Emoji are rendered by the operating system, so the same button was a flat
   glyph on one machine and a full-colour cartoon on another, at whatever size
   and baseline the font felt like — five of them in a row read as a toolbar
   assembled by accident. These inherit currentColor and the button's size, so
   they match the rest of the interface and the hover state reaches them. */
const ICONS = {
  /* A sparkle, not a brain: at sixteen pixels an outlined brain is an
     unreadable tangle of strokes, while the sparkle is the convention for
     "ask the model" and survives being that small. */
  sparkle: '<path d="M12 3.5 13.7 8.3 18.5 10 13.7 11.7 12 16.5 10.3 11.7 5.5 10 10.3 8.3Z"/>' +
           '<path d="M18 15.5 18.7 17.3 20.5 18 18.7 18.7 18 20.5 17.3 18.7 15.5 18 17.3 17.3Z"/>',
  plus: '<path d="M12 5v14M5 12h14"/>',
  cash: '<rect x="2.5" y="6.5" width="19" height="11" rx="2"/><circle cx="12" cy="12" r="2.4"/>' +
        '<path d="M6 12h.01M18 12h.01"/>',
  pencil: '<path d="M4 20h4L19 9a2.1 2.1 0 0 0-3-3L5 17Z"/><path d="M15 6l3 3"/>',
  trash: '<path d="M3.5 6.5h17M9 6.5V4.5h6v2M6 6.5l1 13.5h10l1-13.5"/>',
};
const icon = (name) => '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" ' +
  'stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">' +
  (ICONS[name] || '') + '</svg>';

const esc = (s) => String(s).replace(/[&<>"']/g,
  (c) => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
/* Losses read as -$134.00, never $-134.00. */
const money = (n) => n == null ? '—' : '<bdi>' + (n < 0 ? '-$' : '$') +
  Math.abs(Number(n)).toLocaleString('en-US', {minimumFractionDigits: 2, maximumFractionDigits: 2}) +
  '</bdi>';

/* A price in the currency it is quoted in.
   Tel Aviv equities are quoted in agorot, so a share at 3,450 is worth ₪34.50.
   Printing that with a $ would be wrong by a factor of 360; printing it with a
   ₪ would still be wrong by 100. The unit is therefore always spelled out. */
const nativeMoney = (n, currency) => {
  if (n == null) return '—';
  const code = String(currency || '').toUpperCase();
  const abs = Math.abs(Number(n)).toLocaleString('en-US',
    {minimumFractionDigits: 2, maximumFractionDigits: 2});
  const sign = n < 0 ? '-' : '';
  if (code === 'ILA') return `<bdi>${sign}${abs}</bdi> <span class="unit">אג׳</span>`;
  if (code === 'ILS') return `<bdi>${sign}₪${abs}</bdi>`;
  return `<bdi>${sign}$${abs}</bdi>`;
};

/* A sum of money, as opposed to a quoted price.
   Prices keep the unit they are quoted in, because that is what a broker
   screen shows and the whole point is being able to check one against the
   other. A profit or a loss is not a quote — "you lost 113,355.74 agorot" is
   a true sentence nobody can read. Amounts therefore go to shekels, which is
   also what the holdings table already shows under each position's value. */
const moneyAmount = (n, currency) => {
  if (n == null) return '—';
  const code = String(currency || '').toUpperCase();
  if (code === 'ILA') return nativeMoney(n / 100, 'ILS');
  return nativeMoney(n, code);
};

/* The page is laid out LTR, so a Hebrew word after a number comes out reversed
   unless the run is explicitly marked. */
const days = (n) => n == null ? '—'
  : n === 0 ? 'היום'
  : `${n} ימים`;

async function api(path, options = {}) {
  const res = await fetch(path, {headers: {'Content-Type': 'application/json'}, ...options});
  if (!res.ok) {
    let detail = res.statusText;
    try { detail = (await res.json()).detail || detail; } catch (_) {}
    throw new Error(detail);
  }
  return res.status === 204 ? null : res.json();
}

/* ── Tabs ── */
let newsLoaded = false;
let chatLoaded = false;

function showTab(name) {
  document.querySelectorAll('.tab').forEach((t) =>
    t.classList.toggle('active', t.dataset.panel === name));
  document.querySelectorAll('.panel').forEach((p) =>
    p.classList.toggle('active', p.id === 'panel-' + name));

  // Charts need a visible canvas to size correctly.
  if (name === 'portfolio' && sectorChart) {
    sectorChart.resize(); indexChart && indexChart.resize();
  }
  // The news scan hits yfinance once per holding, so it waits until the tab is
  // actually opened instead of slowing down every page load.
  if (name === 'news' && !newsLoaded) { newsLoaded = true; loadNews(false); }
  // Loaded once on first open — the history lives on the server, so reloading
  // it on every tab switch would discard the scroll position for nothing.
  if (name === 'chat' && !chatLoaded) { chatLoaded = true; loadChat(); }
}

document.querySelectorAll('.tab').forEach((tab) => {
  tab.addEventListener('click', () => showTab(tab.dataset.panel));
});

/* ── Modal (add + edit share one form) ── */
function openModal(existing) {
  const tickerEl = document.getElementById('f-ticker');
  document.getElementById('f-error').textContent = '';
  if (existing) {
    document.getElementById('modal-title').textContent = 'עריכת פוזיציה — ' + existing.ticker;
    tickerEl.value = existing.ticker;
    tickerEl.disabled = true;
    document.getElementById('f-qty').value = existing.quantity;
    document.getElementById('f-price').value = existing.entry_price;
    document.getElementById('f-date').value = existing.purchase_date || '';
    // Only a manually set sector is pre-filled; an auto-detected one stays
    // blank so saving does not silently freeze today's yfinance answer.
    document.getElementById('f-sector').value = existing.sector_is_manual ? existing.sector : '';
    document.getElementById('f-asset-type').value = existing.asset_type_is_manual ? existing.asset_type : '';
  } else {
    document.getElementById('modal-title').textContent = 'הזנת פוזיציה';
    tickerEl.value = ''; tickerEl.disabled = false;
    document.getElementById('f-qty').value = '';
    document.getElementById('f-price').value = '';
    document.getElementById('f-date').value = '';
    document.getElementById('f-sector').value = '';
    document.getElementById('f-asset-type').value = '';
  }
  // Editing pre-fills the ticker without an input event, so the unit hint has
  // to be refreshed explicitly or an edit of a TASE row shows no unit at all.
  updateCurrencyHint();
  document.getElementById('modal').classList.add('open');
}
function closeModal() { document.getElementById('modal').classList.remove('open'); }

function editHolding(ticker) {
  const position = currentPositions.find((p) => p.ticker === ticker);
  if (position) openModal(position);
}

async function saveHolding() {
  const ticker = document.getElementById('f-ticker').value.trim().toUpperCase();
  const quantity = parseFloat(document.getElementById('f-qty').value);
  const entry_price = parseFloat(document.getElementById('f-price').value);
  const purchase_date = document.getElementById('f-date').value || null;
  const sector = document.getElementById('f-sector').value.trim() || null;
  const asset_type = document.getElementById('f-asset-type').value || null;
  const errEl = document.getElementById('f-error');
  errEl.textContent = '';
  if (!ticker) { errEl.textContent = 'יש להזין טיקר'; return; }
  if (!Number.isFinite(quantity) || quantity <= 0) { errEl.textContent = 'כמות חייבת להיות מספר חיובי'; return; }
  if (!Number.isFinite(entry_price) || entry_price <= 0) { errEl.textContent = 'מחיר כניסה חייב להיות מספר חיובי'; return; }
  try {
    await api('/api/holdings', {
      method: 'POST',
      body: JSON.stringify({ticker, quantity, entry_price, purchase_date, sector, asset_type}),
    });
    closeModal();
    loadPortfolio();
  } catch (e) { errEl.textContent = e.message; }
}

async function deleteHolding(ticker) {
  if (!confirm('למחוק את הפוזיציה ב-' + ticker + '?')) return;
  try {
    await api('/api/holdings/' + encodeURIComponent(ticker), {method: 'DELETE'});
    loadPortfolio();
  } catch (e) { alert(e.message); }
}

/* ── Rendering ── */
/* Held but unpriceable. Saying so beats a position quietly disappearing from
   the table, which reads as data loss. */
/* The feed is behind the market clock, across every holding.
   price_is_stale can't catch this: it ranks each holding against the freshest
   bar in the portfolio, so a feed that is uniformly a day late looks perfectly
   consistent and the table quietly shows old prices as if they were current. */
function staleFeedNote(data) {
  const lag = data.feed_lag_days;
  if (!lag) return '';
  const when = data.latest_bar_date ? ` המחיר האחרון שהתקבל הוא מ-${esc(data.latest_bar_date)}.` : '';
  const much = lag === 1 ? 'מסחר אחד' : `${lag} ימי מסחר`;
  return `<div class="banner warn" style="margin:14px 18px">` +
    `⚠️ <b>המחירים אינם מעודכנים.</b> ספק הנתונים (Yahoo) מפגר ביום ${much} ` +
    `ואינו מחזיר מחירים עבור הסשן הנוכחי.${when} ` +
    `הנתונים בטבלה נכונים לתאריך הזה — לא לעכשיו. השווי והרווח/הפסד מחושבים לפיהם.</div>`;
}

function skippedNote(data) {
  const skipped = data.skipped_tickers;
  if (!skipped || !skipped.length) return '';
  const reason = data.skip_reason ? ` (${esc(data.skip_reason)})` : '';
  // Every holding failing means the data source is refusing us, not that the
  // tickers are bad — say so, otherwise it reads as a portfolio problem.
  const all = !data.positions.length;
  const lead = all
    ? `⚠️ ספק הנתונים (Yahoo) לא מחזיר מחירים כרגע${reason}. ` +
      `הפוזיציות שמורות ולא אבדו — נסו שוב בעוד מספר דקות.`
    : `⚠️ לא ניתן לשלוף מחיר עבור ${skipped.map(esc).join(', ')}${reason} — ` +
      `הפוזיציות קיימות אך אינן נכללות בחישובים כרגע.`;
  return `<div class="banner warn" style="margin:14px 18px">${lead}</div>`;
}

function renderHoldings(data) {
  const wrap = document.getElementById('holdings-wrap');
  if (!data.positions.length) {
    // An empty table has two very different causes and they used to look the
    // same. "You have no positions" and "your positions cannot be read right
    // now" call for opposite reactions, so the second one says so plainly
    // rather than inviting the user to re-enter data that already exists.
    wrap.innerHTML = data.storage_ok === false
      ? `<div class="banner warn" style="margin:14px 18px">⚠️ <b>אין חיבור למסד הנתונים.</b> ` +
        `הפוזיציות השמורות שלכם קיימות ולא אבדו — השרת פשוט לא קורא אותן כרגע, ` +
        `ורשימת המעקב חזרה לברירת המחדל מקובץ ההגדרות. ` +
        `אל תזינו מחדש פוזיציות: הן ידרסו את השמורות כשהחיבור יחזור. ` +
        `פרטים ב-<code>/api/storage</code>.</div>`
      : (skippedNote(data) ||
         '<div class="empty">אין פוזיציות — הוסיפו דרך "הוספת פוזיציה"</div>');
    document.getElementById('portfolio-total').textContent = '';
    return;
  }
  const pnlCls = data.total_pnl_value >= 0 ? 'up' : 'down';
  // Read off price_date, the same field the rows use — the header claimed
  // "live prices" from price_source while every row underneath showed a date.
  const live = data.positions.filter((p) => !p.price_date).length;
  const asOf = live === data.positions.length && live
    ? ` · <span class="volume">מחירים חיים</span>`
    : data.latest_bar_date
      // Grey reads as a footnote. When the feed is behind the market this is
      // the headline, so it takes the colour the losses take.
      ? ` · <span class="${data.feed_lag_days ? 'down' : 'volume'}">` +
        `מחירים מ-${esc(data.latest_bar_date)}</span>` : '';
  // Named explicitly, because with an Israeli position in the portfolio the
  // total moves on days nothing was traded and the rate is the only reason.
  const fx = data.has_foreign && data.fx_rate
    ? ` · <span class="volume">שער דולר/שקל: <bdi>${data.fx_rate.toFixed(3)}</bdi></span>` : '';
  document.getElementById('portfolio-total').innerHTML =
    `שווי תיק: <b>${money(data.total_value)}</b> · ` +
    `רווח/הפסד כולל: <span class="${pnlCls}">${money(data.total_pnl_value)}</span>` + asOf + fx;

  wrap.innerHTML = staleFeedNote(data) + skippedNote(data) + `<table>
    <thead><tr>
      <th>סמל</th><th>כמות</th><th>מחיר כניסה</th><th>מחיר נוכחי</th>
      <th>פרי / פוסט</th><th>שווי</th><th>רווח/הפסד</th><th>ימי החזקה</th>
      <th>ATR%</th><th>סקטור</th><th></th>
    </tr></thead>
    <tbody>${data.positions.map((p) => `<tr>
      <td><span class="symbol">${esc(p.ticker)}</span></td>
      <td>${p.quantity}</td>
      <td><span class="price">${nativeMoney(p.entry_price, p.currency)}</span></td>
      <td><span class="price">${nativeMoney(p.current_price, p.currency)}</span>${priceDateCell(p)}</td>
      <td>${extendedCell(p)}</td>
      <td>${money(p.market_value)}${nativeValueCell(p)}</td>
      <td>${pctCell(p.pnl_pct)} <span class="volume">(${money(p.pnl_value)})</span></td>
      <td><span class="volume">${days(p.holding_days)}</span></td>
      <td><span class="volume">${p.atr_pct == null ? '—' : p.atr_pct.toFixed(2) + '%'}</span></td>
      <td>
        <span class="sector-cell ${p.sector === 'Unknown' ? 'unknown' : ''}"
              onclick="editHolding('${esc(p.ticker)}')"
              title="לחץ לעריכת הסקטור">${esc(p.sector)}${p.sector_is_manual ? ' ✎' : ''}</span>
      </td>
      <td class="row-actions">
        <button class="btn" onclick="analyzeTicker('${esc(p.ticker)}')" title="ניתוח AI של המניה">${icon('sparkle')}</button>
        <button class="btn" onclick="openAdd('${esc(p.ticker)}')" title="קניית מניות נוספות">${icon('plus')}</button>
        <button class="btn" onclick="openSell('${esc(p.ticker)}')" title="רישום מכירה">${icon('cash')}</button>
        <button class="btn" onclick="editHolding('${esc(p.ticker)}')" title="עריכת הפוזיציה">${icon('pencil')}</button>
        <button class="btn danger" onclick="deleteHolding('${esc(p.ticker)}')" title="מחיקת הפוזיציה">${icon('trash')}</button>
      </td></tr>`).join('')}</tbody>
  </table>`;
}

/* Which unit the entry price should be typed in.
   Tel Aviv is quoted in agorot, and a broker screen shows 3,450 for a share
   worth ₪34.50. Typing 34.50 here would understate the position a hundredfold
   and there is nothing downstream that could detect it — the number is
   plausible on its own. So the form says which unit it wants, before the
   mistake rather than after. */
function updateCurrencyHint() {
  const el = document.getElementById('f-price-unit');
  if (!el) return;
  const ticker = (document.getElementById('f-ticker').value || '').toUpperCase();
  el.textContent = ticker.endsWith('.TA')
    ? '(באגורות — כפי שמוצג במסך המסחר, לדוגמה 3450)' : '';
}

/* Shekel value under the dollar one, for Israeli positions only.
   The dollar figure is what the totals add up, but it moves with the exchange
   rate as well as the share price — so the shekel amount stays visible, or a
   position appears to have gained on a day it did not move. */
function nativeValueCell(p) {
  const code = String(p.currency || '').toUpperCase();
  if (code !== 'ILA' && code !== 'ILS') return '';
  if (p.native_market_value == null) return '';
  const shekels = code === 'ILA' ? p.native_market_value / 100 : p.native_market_value;
  return `<div class="price-date volume" title="שווי במטבע המקור">` +
    `<bdi>₪${shekels.toLocaleString('en-US', {minimumFractionDigits: 2, maximumFractionDigits: 2})}</bdi></div>`;
}

/* Which session the close came from. A price with no date attached is taken
   for today's, which is how a stale quote goes unnoticed. */
function priceDateCell(p) {
  // The date wins over the source label. A quote whose last print is from an
  // earlier session carries that date; only a genuinely live one says so, or
  // an unchanging number reads as a live price and the tab looks frozen.
  if (!p.price_date) {
    return p.price_source === 'quote'
      ? `<div class="price-date up" title="מחיר מנקודת הציטוט החי של Yahoo">מחיר חי</div>`
      : '';
  }
  const cls = p.price_is_stale ? 'down' : 'volume';
  const mark = p.price_is_stale ? '⚠️ ' : '';
  return `<div class="price-date ${cls}" title="${p.price_is_stale
    ? 'מחיר מסשן קודם — לא עודכן בסשן האחרון' : 'סגירת המסחר האחרונה'}">` +
    `${mark}${esc(p.price_date)}</div>`;
}

/* Pre/post-market price. Outside those sessions the regular price already on
   the row is the whole story, so the cell stays empty rather than repeating it. */
function extendedCell(p) {
  if (p.session !== 'pre' && p.session !== 'after') return '<span class="flat">—</span>';
  // No badge without a price from today: most names do not print for hours
  // after 04:00, and a "Pre" tag on yesterday's number claims a live quote
  // that does not exist — which is what made the tab look frozen.
  if (p.extended_price == null) {
    return `<span class="volume">טרם נסחר</span>`;
  }
  const label = p.session === 'pre' ? 'Pre' : 'After';
  return `<span class="session-tag session-${p.session}">${label}</span>` +
         `<span class="ext-price"> ${nativeMoney(p.extended_price, p.currency)} ` +
         `${pctCell(p.extended_change_pct)}</span>`;
}


function renderPie(canvasId, existing, entries, colors) {
  const ctx = document.getElementById(canvasId);
  if (existing) existing.destroy();
  if (!entries.length) return null;
  // Chart.js comes from a CDN. If it is blocked the tables must still render,
  // so a missing library degrades to "no chart" instead of throwing.
  if (typeof Chart === 'undefined') {
    ctx.style.display = 'none';
    const fallbackId = canvasId + '-fallback';
    if (!document.getElementById(fallbackId)) {
      ctx.insertAdjacentHTML('afterend',
        `<div id="${fallbackId}" class="empty">הגרפים לא נטענו (Chart.js לא זמין)</div>`);
    }
    return null;
  }
  return new Chart(ctx, {
    type: 'doughnut',
    data: {
      labels: entries.map((e) => e.label),
      datasets: [{
        data: entries.map((e) => e.weight_pct),
        backgroundColor: colors || CHART_COLORS,
        borderColor: '#161b22',
        borderWidth: 2,
      }],
    },
    options: {
      responsive: true, maintainAspectRatio: false,
      plugins: {
        legend: {position: 'bottom', labels: {color: '#e6edf3', boxWidth: 12, font: {size: 11}}},
        tooltip: {callbacks: {label: (c) => `${c.label}: ${c.parsed.toFixed(2)}%`}},
      },
    },
  });
}

/* Exactly two slices: money held through index funds / ETFs versus money in
   individual stocks. Index *membership* (which stock sits in which index) is
   listed as text below — as a pie it produced a dozen overlapping slices that
   obscured this split, which is the number that actually matters. */
const ETF_COLOR = '#bc8cff';
const STOCK_COLOR = '#58a6ff';

function renderAssetSplit(split, byIndex) {
  const legend = document.getElementById('split-legend');
  const detail = document.getElementById('index-detail');
  if (!split || (split.etf_pct === 0 && split.stock_pct === 0)) {
    legend.innerHTML = ''; detail.innerHTML = '';
    if (indexChart) { indexChart.destroy(); indexChart = null; }
    return;
  }

  indexChart = renderPie('indexChart', indexChart, [
    {label: 'מדדים / קרנות סל', weight_pct: split.etf_pct},
    {label: 'מניות בודדות',     weight_pct: split.stock_pct},
  ], [ETF_COLOR, STOCK_COLOR]);

  legend.innerHTML =
    `<span><i class="dot" style="background:${ETF_COLOR}"></i>מדדים / קרנות סל: ` +
    `<b>${split.etf_pct.toFixed(1)}%</b> <span class="volume">(${money(split.etf_value)})</span></span>` +
    `<span><i class="dot" style="background:${STOCK_COLOR}"></i>מניות בודדות: ` +
    `<b>${split.stock_pct.toFixed(1)}%</b> <span class="volume">(${money(split.stock_value)})</span></span>`;

  detail.innerHTML = (byIndex && byIndex.length)
    ? 'חשיפה למדדים: ' + byIndex.map((i) => `${esc(i.label)} ${i.weight_pct.toFixed(0)}%`).join(' · ')
    : '';
}

function renderRisk(data) {
  const vol = data.volatility, sec = data.sector;

  const atrBanner = document.getElementById('atr-banner');
  atrBanner.className = 'banner ' + (vol.alert ? 'warn' : 'ok');
  atrBanner.textContent = vol.alert
    ? `⚠️ ${vol.exposure_pct.toFixed(2)}% משווי התיק במניות בתנודתיות גבוהה (סף: ${vol.threshold_pct}%)`
    : `✅ חשיפה לתנודתיות: ${vol.exposure_pct.toFixed(2)}% מהתיק — מתחת לסף ${vol.threshold_pct}%`;
  document.getElementById('atr-wrap').innerHTML = vol.high_volatility_positions.length
    ? `<table><thead><tr><th>סמל</th><th>ATR % ממחיר</th><th>שווי פוזיציה</th></tr></thead>
       <tbody>${vol.high_volatility_positions.map((p) => `<tr>
         <td><span class="symbol">${esc(p.ticker)}</span></td>
         <td><span class="down">${p.atr_pct.toFixed(2)}%</span></td>
         <td>${money(p.market_value)}</td></tr>`).join('')}</tbody></table>`
    : '<div class="empty">אין מניות מעל סף ה-ATR</div>';

  const secBanner = document.getElementById('sector-banner');
  secBanner.className = 'banner ' + (sec.alert ? 'warn' : 'ok');
  secBanner.textContent = sec.alert
    ? `⚠️ ריכוזיות יתר: ${sec.concentrated_sectors.map((s) => s.sector + ' (' + s.weight_pct.toFixed(1) + '%)').join(', ')} — סף: ${sec.threshold_pct}%`
    : `✅ אין סקטור מעל סף הריכוזיות (${sec.threshold_pct}%)`;
  document.getElementById('sector-wrap').innerHTML = sec.sectors.length
    ? `<table><thead><tr><th>סקטור</th><th>שווי</th><th>משקל בתיק</th></tr></thead>
       <tbody>${sec.sectors.map((s) => `<tr>
         <td>${esc(s.sector)}</td><td>${money(s.market_value)}</td>
         <td>${s.weight_pct.toFixed(2)}%</td></tr>`).join('')}</tbody></table>`
    : '<div class="empty">אין נתונים</div>';
}

async function loadPortfolio() {
  let data;
  // Only the fetch is guarded. Folding the rendering into the same try meant a
  // chart failure reported itself as a data error and wiped the position table.
  try {
    data = await api('/api/portfolio');
  } catch (e) {
    document.getElementById('holdings-wrap').innerHTML =
      `<div class="empty" style="color:var(--red)">שגיאה: ${esc(e.message)}</div>`;
    return;
  }
  currentPositions = data.positions;
  renderHoldings(data);
  renderRisk(data);
  sectorChart = renderPie('sectorChart', sectorChart, data.allocation.by_sector);
  renderAssetSplit(data.allocation.by_asset_type, data.allocation.by_index);
}

/* ── AI analysis: one stock, or the whole portfolio ── */
async function runAnalysis(title, path, pending) {
  const card = document.getElementById('analysis-card');
  const body = document.getElementById('analysis-body');
  document.getElementById('analysis-title').textContent = title;
  card.style.display = 'block';
  body.textContent = pending;
  card.scrollIntoView({behavior: 'smooth', block: 'nearest'});
  try {
    const data = await api(path, {method: 'POST'});
    body.textContent = data.analysis;
  } catch (e) {
    body.innerHTML = `<span class="down">שגיאה: ${esc(e.message)}</span>`;
  }
}

function analyzePortfolio() {
  return runAnalysis('ניתוח AI — התיק כמכלול', '/api/portfolio/analyze',
                     'מנתח את התיק… (עשוי לקחת עד דקה)');
}

/* Downloads the workbook. Built as a blob rather than a plain link so a failed
   request surfaces its error instead of navigating away to a broken page —
   and so the download inherits the page's auth headers. */
async function exportExcel(button) {
  // The button is passed in rather than read off the global `event`, which is
  // deprecated and undefined outside a direct handler call.
  const label = button ? button.textContent : '';
  if (button) { button.disabled = true; button.textContent = 'מכין…'; }
  try {
    const res = await fetch('/api/portfolio/export');
    if (!res.ok) {
      let detail = res.statusText;
      try { detail = (await res.json()).detail || detail; } catch (_) {}
      throw new Error(detail);
    }
    const blob = await res.blob();
    const url = URL.createObjectURL(blob);
    const link = document.createElement('a');
    link.href = url;
    link.download = (res.headers.get('Content-Disposition') || '')
      .match(/filename="?([^"]+)"?/)?.[1] || 'portfolio.xlsx';
    document.body.appendChild(link);
    link.click();
    link.remove();
    URL.revokeObjectURL(url);
  } catch (e) {
    alert('הורדת האקסל נכשלה: ' + e.message);
  } finally {
    if (button) { button.disabled = false; button.textContent = label; }
  }
}

function analyzeTicker(ticker) {
  return runAnalysis(`ניתוח AI — ${ticker}`, '/api/analyze/' + encodeURIComponent(ticker),
                     `מנתח את ${ticker}… (עשוי לקחת עד דקה)`);
}

/* ═══════════════════ Adding to a position ═══════════════════ */

let addTarget = null;

function openAdd(ticker) {
  const position = currentPositions.find((p) => p.ticker === ticker);
  if (!position) return;
  addTarget = position;
  document.getElementById('add-title').textContent = 'הוספה לפוזיציה — ' + ticker;
  document.getElementById('add-current').innerHTML =
    `מוחזק כעת: <b>${position.quantity}</b> מניות במחיר ממוצע ` +
    `<b>${nativeMoney(position.entry_price, position.currency)}</b>`;
  document.getElementById('a-qty').value = '';
  document.getElementById('a-price').value = position.current_price ?? '';
  // The date field only appears when the position has no recorded open date;
  // otherwise the original stands, because holding time runs from the first buy.
  const dateField = document.getElementById('a-date');
  const dateLabel = document.querySelector('#add-modal label[for="a-date"]');
  const showDate = !position.purchase_date;
  dateField.value = '';
  dateField.style.display = showDate ? 'block' : 'none';
  dateLabel.style.display = showDate ? 'block' : 'none';
  document.getElementById('a-error').textContent = '';
  updateAddPreview();
  document.getElementById('add-modal').classList.add('open');
}

function closeAdd() { document.getElementById('add-modal').classList.remove('open'); }

/* Shows the weighted average before it is committed — this dialog exists so
   the user does not have to do this sum, so it should show its work. */
function updateAddPreview() {
  const box = document.getElementById('add-preview');
  if (!addTarget) { box.textContent = '—'; return; }
  const qty = parseFloat(document.getElementById('a-qty').value);
  const price = parseFloat(document.getElementById('a-price').value);
  if (!Number.isFinite(qty) || qty <= 0 || !Number.isFinite(price) || price <= 0) {
    box.innerHTML = '<span class="volume">הזינו כמות ומחיר כדי לראות את הממוצע החדש</span>';
    return;
  }
  const total = addTarget.quantity + qty;
  const avg = (addTarget.quantity * addTarget.entry_price + qty * price) / total;
  const dir = avg > addTarget.entry_price ? 'down' : 'up';   // a higher basis is worse
  // All three figures are in the position's own currency: the prices being
  // averaged came from there, and converting only the cost line would put two
  // different units in one preview.
  const cur = addTarget.currency;
  box.innerHTML =
    `כמות אחרי ההוספה: <b>${parseFloat(total.toFixed(6))}</b><br>` +
    `מחיר ממוצע חדש: <b class="${dir}">${nativeMoney(avg, cur)}</b> ` +
    `<span class="volume">(היה ${nativeMoney(addTarget.entry_price, cur)})</span><br>` +
    `<span class="volume">עלות ההוספה: ${moneyAmount(qty * price, cur)}</span>`;
}

['a-qty', 'a-price'].forEach((id) =>
  document.getElementById(id).addEventListener('input', updateAddPreview));

async function confirmAdd() {
  if (!addTarget) return;
  const quantity = parseFloat(document.getElementById('a-qty').value);
  const price = parseFloat(document.getElementById('a-price').value);
  const purchase_date = document.getElementById('a-date').value || null;
  const errEl = document.getElementById('a-error');
  errEl.textContent = '';
  if (!Number.isFinite(quantity) || quantity <= 0) { errEl.textContent = 'כמות חייבת להיות מספר חיובי'; return; }
  if (!Number.isFinite(price) || price <= 0) { errEl.textContent = 'מחיר חייב להיות מספר חיובי'; return; }
  try {
    await api('/api/holdings/' + encodeURIComponent(addTarget.ticker) + '/add', {
      method: 'POST',
      body: JSON.stringify({quantity, price, purchase_date}),
    });
    closeAdd();
    loadPortfolio();
  } catch (e) { errEl.textContent = e.message; }
}

/* ═══════════════════ Selling a position ═══════════════════ */

let sellTarget = null;

function openSell(ticker) {
  const position = currentPositions.find((p) => p.ticker === ticker);
  if (!position) return;
  sellTarget = position;
  document.getElementById('sell-title').textContent = 'מכירת פוזיציה — ' + ticker;
  document.getElementById('sell-held').textContent = `(מוחזק: ${position.quantity})`;
  document.getElementById('s-qty').value = position.quantity;
  // Defaulting to the live price makes the common case — "I just sold at
  // market" — a two-click operation, and it is still editable.
  document.getElementById('s-price').value = position.current_price ?? '';
  document.getElementById('s-date').value = new Date().toISOString().slice(0, 10);
  document.getElementById('s-error').textContent = '';
  document.getElementById('sell-modal').classList.add('open');
}

function closeSell() { document.getElementById('sell-modal').classList.remove('open'); }

function fillSell(fraction) {
  if (!sellTarget) return;
  const qty = sellTarget.quantity * fraction;
  // Trim floating-point noise from e.g. 0.1 * 3 without truncating real
  // fractional-share quantities.
  document.getElementById('s-qty').value = parseFloat(qty.toFixed(6));
}

async function confirmSell() {
  if (!sellTarget) return;
  const quantity = parseFloat(document.getElementById('s-qty').value);
  const exit_price = parseFloat(document.getElementById('s-price').value);
  const sold_date = document.getElementById('s-date').value || null;
  const errEl = document.getElementById('s-error');
  errEl.textContent = '';
  if (!Number.isFinite(quantity) || quantity <= 0) { errEl.textContent = 'כמות חייבת להיות מספר חיובי'; return; }
  if (quantity > sellTarget.quantity + 1e-9) { errEl.textContent = 'לא ניתן למכור יותר מהכמות המוחזקת'; return; }
  if (!Number.isFinite(exit_price) || exit_price <= 0) { errEl.textContent = 'מחיר מכירה חייב להיות מספר חיובי'; return; }
  try {
    await api('/api/holdings/' + encodeURIComponent(sellTarget.ticker) + '/sell', {
      method: 'POST',
      body: JSON.stringify({quantity, exit_price, sold_date}),
    });
    closeSell();
    loadPortfolio();
    loadJournal();
    showTab('journal');
  } catch (e) { errEl.textContent = e.message; }
}

/* ═══════════════════ Trade journal ═══════════════════ */

const RATING_LABEL = {green: 'החלטה טובה', orange: 'בינונית', red: 'טעונה שיפור'};

/* The rendered entries, kept so the edit dialog can prefill from the same data
   the page is showing rather than fetching one entry again. */
let journalEntries = [];

function renderJournal(data) {
  journalEntries = data.entries || [];
  const s = data.summary;
  const pnlCls = s.total_pnl >= 0 ? 'up' : 'down';
  // A trade whose sale-day rate was never captured is left out of the total.
  // Naming it is the difference between a total that is incomplete and one
  // that is wrong — the number alone cannot tell you which it is.
  const gap = (s.unconverted && s.unconverted.length)
    ? ` <span class="volume" title="ללא שער המרה מיום המכירה — לא נכלל בסכום">` +
      `(ללא ${s.unconverted.map(esc).join(', ')})</span>` : '';
  document.getElementById('journal-summary').innerHTML =
    `<div>עסקאות סגורות<b>${s.count}</b></div>` +
    `<div>רווח/הפסד מצטבר<b class="${pnlCls}">${money(s.total_pnl)}${gap}</b></div>` +
    `<div>אחוז עסקאות רווחיות<b>${s.win_rate_pct.toFixed(1)}%</b></div>` +
    `<div>זמן החזקה ממוצע<b>${days(s.avg_holding_days)}</b></div>`;

  const wrap = document.getElementById('journal-wrap');
  if (!data.entries.length) {
    wrap.innerHTML = '<div class="card"><div class="empty">' +
      'עדיין לא נרשמו מכירות — לחצו "מכירה" על פוזיציה בתיק כדי לפתוח את היומן</div></div>';
    return;
  }
  wrap.innerHTML = data.entries.map(renderEntry).join('');
}

function renderEntry(e) {
  const pnlCls = e.pnl_pct >= 0 ? 'up' : 'down';
  const lightCls = e.rating ? 'light-' + e.rating : 'light-none';
  const lightText = e.rating ? RATING_LABEL[e.rating] : 'טרם נותח';
  const partial = e.is_partial
    ? `<span class="badge">מכירה חלקית · ${(e.fraction_sold * 100).toFixed(0)}%</span>` : '';

  const analysis = e.ai_analysis
    ? `<div class="body">${esc(e.ai_analysis)}</div>`
    : `<div class="volume">טרם נותח. הניתוח נשמר במסד הנתונים ומורץ פעם אחת בלבד.</div>`;

  return `<div class="entry">
    <div class="entry-head">
      <span class="light ${lightCls}" title="${lightText}"></span>
      <span class="symbol">${esc(e.ticker)}</span>
      ${partial}
      <span class="grow volume">נמכר ב-${esc(e.sold_date)}</span>
      <button class="btn" onclick="editEntry(${e.id})" title="תיקון נתוני העסקה">עריכה</button>
      <button class="btn" onclick="analyzeEntry(${e.id})">
        ${e.ai_analysis ? 'ניתוח מחדש' : 'נתח עסקה'}
      </button>
    </div>

    <div class="entry-stats">
      <div><span>כמות</span><b>${e.quantity}</b></div>
      <!-- No arrow in the Hebrew label: arrows are bidi-mirrored, so the glyph
           flips against the reading flow. The values below are an isolated LTR
           run, where the arrow is unambiguous. -->
      <div><span>כניסה / יציאה</span><b>${nativeMoney(e.entry_price, e.currency)} → ${nativeMoney(e.exit_price, e.currency)}</b></div>
      <div><span>תשואה</span><b class="${pnlCls}">${e.pnl_pct >= 0 ? '+' : ''}${e.pnl_pct.toFixed(2)}%</b></div>
      <!-- Both figures for a foreign trade: what it made in its own currency,
           and what that was worth in dollars at the rate on the day it closed. -->
      <div><span>רווח/הפסד</span><b class="${pnlCls}">${moneyAmount(e.pnl_value, e.currency)}${
        e.currency && e.pnl_value_usd != null ? ` <span class="volume">(${money(e.pnl_value_usd)})</span>` : ''
      }</b></div>
      <div><span>זמן החזקה</span><b>${days(e.holding_days)}</b></div>
      <div><span>ATR בעת המכירה</span><b>${e.atr_pct_at_close == null ? '—' : e.atr_pct_at_close.toFixed(2) + '%'}</b></div>
      <div><span>סקטור</span><b>${esc(e.sector || '—')}</b></div>
    </div>

    <div class="entry-section">
      <h4><span class="light ${lightCls}"></span> דירוג העסקה — ${lightText}</h4>
      <div id="entry-analysis-${e.id}">${analysis}</div>
    </div>

    <div class="entry-section">
      <h4>חוות דעת אישית</h4>
      <textarea class="note" id="note-${e.id}"
        placeholder="מה למדתי מהעסקה הזו?">${esc(e.personal_note || '')}</textarea>
      <div style="margin-top:8px">
        <button class="btn primary" onclick="saveNote(${e.id})">שמירה</button>
        <span class="save-hint" id="note-hint-${e.id}"></span>
      </div>
    </div>
  </div>`;
}

/* ── Correcting a recorded sale ──────────────────────────────────────────────
   The app keeps one averaged entry price per ticker, so shares sold out of a
   second account — bought at a different basis — get recorded against the
   blend rather than against what those particular shares actually cost. Only
   the person who made the trade knows that, so the figures have to be
   correctable after the fact. */
let reviseTarget = null;

function editEntry(id) {
  const entry = (journalEntries || []).find((e) => e.id === id);
  if (!entry) return;
  reviseTarget = entry;
  document.getElementById('revise-title').textContent = 'תיקון עסקה — ' + entry.ticker;
  const unit = String(entry.currency || '').toUpperCase() === 'ILA' ? '(באגורות)' : '';
  document.getElementById('r-unit').textContent = unit;
  document.getElementById('r-unit-exit').textContent = unit;
  document.getElementById('revise-hint').textContent =
    'המספרים כאן נרשמו לפי מחיר הכניסה הממוצע של הפוזיציה. ' +
    'אם המניות שנמכרו הגיעו מחשבון אחר — תקנו כאן את מחיר הכניסה בפועל.';
  document.getElementById('r-qty').value = entry.quantity;
  document.getElementById('r-entry').value = entry.entry_price;
  document.getElementById('r-exit').value = entry.exit_price;
  document.getElementById('r-bought').value = entry.purchase_date || '';
  document.getElementById('r-sold').value = entry.sold_date || '';
  document.getElementById('r-error').textContent = '';
  updateRevisePreview();
  document.getElementById('revise-modal').classList.add('open');
}

function closeRevise() {
  document.getElementById('revise-modal').classList.remove('open');
  reviseTarget = null;
}

/* Shows the corrected result before it is saved — the arithmetic is the whole
   reason for the dialog, so it should not have to be taken on trust. */
function updateRevisePreview() {
  const box = document.getElementById('revise-preview');
  if (!reviseTarget) { box.textContent = '—'; return; }
  const qty = parseFloat(document.getElementById('r-qty').value);
  const entry = parseFloat(document.getElementById('r-entry').value);
  const exit = parseFloat(document.getElementById('r-exit').value);
  if (![qty, entry, exit].every((v) => Number.isFinite(v) && v > 0)) {
    box.innerHTML = '<span class="volume">הזינו כמות ומחירים כדי לראות את התוצאה</span>';
    return;
  }
  const cur = reviseTarget.currency;
  const pct = (exit - entry) / entry * 100;
  const value = (exit - entry) * qty;
  const cls = pct >= 0 ? 'up' : 'down';
  const wasPct = reviseTarget.pnl_pct;
  box.innerHTML =
    `תשואה מתוקנת: <b class="${cls}">${pct >= 0 ? '+' : ''}${pct.toFixed(2)}%</b> ` +
    `<span class="volume">(היה ${wasPct >= 0 ? '+' : ''}${wasPct.toFixed(2)}%)</span><br>` +
    `רווח/הפסד מתוקן: <b class="${cls}">${moneyAmount(value, cur)}</b> ` +
    `<span class="volume">(היה ${moneyAmount(reviseTarget.pnl_value, cur)})</span>`;
}

['r-qty', 'r-entry', 'r-exit'].forEach((id) =>
  document.getElementById(id).addEventListener('input', updateRevisePreview));

async function confirmRevise() {
  if (!reviseTarget) return;
  const errEl = document.getElementById('r-error');
  const body = {
    quantity: parseFloat(document.getElementById('r-qty').value),
    entry_price: parseFloat(document.getElementById('r-entry').value),
    exit_price: parseFloat(document.getElementById('r-exit').value),
    purchase_date: document.getElementById('r-bought').value || null,
    sold_date: document.getElementById('r-sold').value || null,
  };
  for (const [key, label] of [['quantity', 'כמות'], ['entry_price', 'מחיר כניסה'],
                              ['exit_price', 'מחיר יציאה']]) {
    if (!Number.isFinite(body[key]) || body[key] <= 0) {
      errEl.textContent = label + ' חייב להיות מספר חיובי';
      return;
    }
  }
  if (!body.sold_date) { errEl.textContent = 'יש להזין תאריך מכירה'; return; }

  try {
    await api('/api/journal/' + reviseTarget.id, {
      method: 'PUT',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify(body),
    });
    closeRevise();
    loadJournal();
  } catch (e) { errEl.textContent = e.message; }
}

/* ═══════════════════ Portfolio chat ═══════════════════ */

let chatBusy = false;

function chatBubble(role, text, cls) {
  const el = document.createElement('div');
  el.className = 'chat-msg ' + role + (cls ? ' ' + cls : '');
  const body = document.createElement('div');
  body.className = 'body';
  // textContent, never innerHTML: the reply is model output and the history is
  // whatever was typed into it. Neither is markup and neither is trusted.
  body.textContent = text;
  el.appendChild(body);
  document.getElementById('chat-log').appendChild(el);
  return body;
}

function chatScroll() {
  const log = document.getElementById('chat-log');
  log.scrollTop = log.scrollHeight;
}

async function loadChat() {
  const log = document.getElementById('chat-log');
  try {
    const data = await (await fetch('/api/chat')).json();
    log.innerHTML = '';
    if (!data.enabled) {
      log.innerHTML = '<div class="chat-empty">שיחת AI אינה מופעלת — ' +
                      'הגדירו ANTHROPIC_API_KEY ו-ai.enabled: true</div>';
      document.getElementById('chat-send').disabled = true;
      return;
    }
    if (!data.messages.length) {
      log.innerHTML = '<div class="chat-empty">שאלו משהו על התיק. ' +
                      'המצב הנוכחי של הפוזיציות נשלח אוטומטית עם כל הודעה.</div>';
      return;
    }
    data.messages.forEach((m) => chatBubble(m.role, m.content));
    chatScroll();
  } catch (e) {
    log.innerHTML = '<div class="chat-empty">שגיאה בטעינת השיחה</div>';
  }
}

/* Enter sends, Shift+Enter starts a new line — the convention every chat box
   uses, and worth matching because the alternative surprises people mid-thought. */
function chatKey(event) {
  if (event.key === 'Enter' && !event.shiftKey) {
    event.preventDefault();
    sendChat();
  }
}

async function sendChat() {
  if (chatBusy) return;
  const input = document.getElementById('chat-input');
  const message = input.value.trim();
  if (!message) return;

  const empty = document.querySelector('#chat-log .chat-empty');
  if (empty) empty.remove();

  chatBusy = true;
  const button = document.getElementById('chat-send');
  button.disabled = true;
  input.value = '';
  chatBubble('user', message);
  const target = chatBubble('assistant', '', 'streaming');
  chatScroll();

  try {
    const response = await fetch('/api/chat', {
      method: 'POST',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({message}),
    });
    if (!response.ok) {
      // A failure before the stream opens still answers as JSON.
      const detail = await response.json().catch(() => ({}));
      throw new Error(detail.detail || ('HTTP ' + response.status));
    }

    const reader = response.body.getReader();
    const decoder = new TextDecoder();
    let buffer = '';
    let reply = '';
    // Read frames, not chunks: a network chunk can split an SSE frame in half,
    // so anything after the last blank line is held back until the rest lands.
    while (true) {
      const {value, done} = await reader.read();
      if (done) break;
      buffer += decoder.decode(value, {stream: true});
      const frames = buffer.split('\\n\\n');
      buffer = frames.pop();
      for (const frame of frames) {
        const line = frame.split('\\n').find((l) => l.startsWith('data: '));
        if (!line) continue;
        const payload = JSON.parse(line.slice(6));
        if (payload.error) throw new Error(payload.error);
        if (payload.text) {
          reply += payload.text;
          target.textContent = reply;
          chatScroll();
        }
      }
    }
    if (!reply) target.textContent = 'לא התקבלה תשובה.';
  } catch (e) {
    target.parentElement.classList.add('error');
    target.textContent = e.message || 'שגיאה בשיחה';
  } finally {
    target.parentElement.classList.remove('streaming');
    chatBusy = false;
    button.disabled = false;
    input.focus();
    chatScroll();
  }
}

async function clearChat() {
  if (!confirm('למחוק את היסטוריית השיחה?')) return;
  try {
    await fetch('/api/chat', {method: 'DELETE'});
  } catch (e) { /* the reload below reports the real state either way */ }
  loadChat();
}

async function loadJournal() {
  try {
    renderJournal(await api('/api/journal'));
  } catch (e) {
    document.getElementById('journal-wrap').innerHTML =
      `<div class="card"><div class="empty" style="color:var(--red)">שגיאה: ${esc(e.message)}</div></div>`;
  }
}

async function analyzeEntry(id) {
  const box = document.getElementById('entry-analysis-' + id);
  box.innerHTML = '<div class="volume">מנתח את העסקה… (עשוי לקחת עד דקה)</div>';
  try {
    await api('/api/journal/' + id + '/analyze', {method: 'POST'});
    // Reload rather than patching in place: the rating light, the header
    // button and the analysis text all change together.
    loadJournal();
  } catch (e) {
    box.innerHTML = `<div class="down">שגיאה: ${esc(e.message)}</div>`;
  }
}

async function saveNote(id) {
  const hint = document.getElementById('note-hint-' + id);
  hint.style.color = ''; hint.textContent = 'שומר…';
  try {
    await api('/api/journal/' + id, {
      method: 'PATCH',
      body: JSON.stringify({personal_note: document.getElementById('note-' + id).value}),
    });
    hint.textContent = '✓ נשמר';
    setTimeout(() => { hint.textContent = ''; }, 2500);
  } catch (e) {
    hint.style.color = 'var(--red)';
    hint.textContent = 'שגיאה: ' + e.message;
  }
}

/* ═══════════════════ Breaking news ═══════════════════ */

function renderNews(data) {
  document.getElementById('news-scanned').textContent = data.scanned_at
    ? 'סריקה אחרונה: ' + new Date(data.scanned_at).toLocaleString('he-IL')
    : '';
  const wrap = document.getElementById('news-wrap');
  if (!data.items.length) {
    /* An empty feed and a broken feed looked identical here for a month. */
    const dead = (data.unavailable || []).length && !Object.keys(data.sources || {}).length;
    wrap.innerHTML = dead
      ? `<div class="empty" style="color:var(--yellow)">מקור החדשות אינו זמין כרגע —
         אין כותרות לשליפה. זו תקלה בשירות החדשות, לא יום שקט.</div>`
      : `<div class="empty">אין חדשות מה-${data.fresh_window_hours} שעות האחרונות ` +
        `על המניות בתיק</div>`;
    return;
  }
  wrap.innerHTML = data.items.map((n) => {
    const age = n.age_hours == null ? ''
      : n.age_hours < 3
        ? `<span class="news-fresh">לפני ${n.age_hours.toFixed(1)} שעות</span>`
        : `לפני ${n.age_hours.toFixed(1)} שעות`;
    const title = n.link
      ? `<a href="${esc(n.link)}" target="_blank" rel="noopener noreferrer">${esc(n.title)}</a>`
      : esc(n.title);
    return `<div class="news-item">
      <span class="symbol">${esc(n.ticker)}</span> ${title}
      <div class="news-meta">${esc(n.publisher || '')} ${age ? '· ' + age : ''}</div>
    </div>`;
  }).join('');
}

async function loadNews(force) {
  if (force) document.getElementById('news-wrap').innerHTML = '<div class="empty">סורק…</div>';
  try {
    renderNews(await api('/api/news' + (force ? '?max_age_minutes=0' : '')));
  } catch (e) {
    document.getElementById('news-wrap').innerHTML =
      `<div class="empty" style="color:var(--red)">שגיאה: ${esc(e.message)}</div>`;
  }
}

/* ═══════════════════ Watchlist ═══════════════════ */

function renderWatchlist(symbols) {
  const wrap = document.getElementById('watchlist-chips');
  wrap.innerHTML = symbols.length
    ? symbols.map((s) => `<span class="chip">${esc(s)}` +
        `<button onclick="removeWatch('${esc(s)}')" title="הסרה ממעקב">×</button></span>`).join('')
    : '<span class="volume">אין מניות במעקב — הוסיפו טיקר למטה</span>';
}

async function loadWatchlist() {
  try {
    renderWatchlist((await api('/api/watchlist')).symbols);
  } catch (e) {
    document.getElementById('watchlist-chips').innerHTML =
      `<span class="down">שגיאה: ${esc(e.message)}</span>`;
  }
}

async function addWatch() {
  const input = document.getElementById('w-symbol');
  const errEl = document.getElementById('w-error');
  errEl.textContent = '';
  const symbol = input.value.trim().toUpperCase();
  if (!symbol) { errEl.textContent = 'יש להזין טיקר'; return; }
  try {
    renderWatchlist((await api('/api/watchlist', {
      method: 'POST', body: JSON.stringify({symbol}),
    })).symbols);
    input.value = '';
  } catch (e) { errEl.textContent = e.message; }
}

async function removeWatch(symbol) {
  if (!confirm('להסיר את ' + symbol + ' מהמעקב?')) return;
  try {
    renderWatchlist((await api('/api/watchlist/' + encodeURIComponent(symbol),
                               {method: 'DELETE'})).symbols);
  } catch (e) { document.getElementById('w-error').textContent = e.message; }
}

document.getElementById('w-symbol').addEventListener('keydown', (e) => {
  if (e.key === 'Enter') addWatch();
});

/* ── Build label: makes a stale deploy obvious instead of invisible ── */
async function loadBuild() {
  try {
    const b = await api('/health');
    document.getElementById('build-label').textContent = `v${b.version} · ${b.revision}`;
  } catch (_) { /* diagnostics only */ }
}

document.getElementById('modal').addEventListener('click', (e) => {
  if (e.target.id === 'modal') closeModal();
});
document.getElementById('sell-modal').addEventListener('click', (e) => {
  if (e.target.id === 'sell-modal') closeSell();
});
document.getElementById('add-modal').addEventListener('click', (e) => {
  if (e.target.id === 'add-modal') closeAdd();
});

refresh();
loadBuild();
loadPortfolio();
loadWatchlist();
loadJournal();
setInterval(refresh, INTERVAL);
setInterval(loadPortfolio, 120000);   // portfolio prices refresh every 2 min
tickProgress();
</script>
</body>
</html>
"""
