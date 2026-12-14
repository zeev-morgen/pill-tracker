"""Whether the Telegram bot is still receiving updates, and how you find out.

A bot that has stopped polling looks exactly like a quiet chat. It used to
leave no trace whatsoever: any non-200 from getUpdates returned an empty list
with no log line, the exception path logged at DEBUG — filtered out by the
default INFO level — and ``/health`` answered "running" throughout, because it
describes the web server and the bot is a background task beside it. So the
uptime ping stayed green while the half the user talks to was deaf.

The two causes worth naming are neither quiet nor transient: HTTP 409 means a
second copy of the bot is polling the same token, and 401 means the token was
revoked.
"""

import asyncio
import time

import pytest
from fastapi.testclient import TestClient

from stock_monitor import dashboard
from stock_monitor import telegram_bot as tb
from stock_monitor.config import NotificationConfig
from stock_monitor.notifier import NotificationDispatcher
from stock_monitor.telegram_bot import TelegramCommandBot, _api_reason, _redact_token
from stock_monitor.webhook_server import create_webhook_app

TOKEN = "6213444015:AAHrealLookingTokenValue"


class _Response:
    def __init__(self, status_code=200, payload=None, text=""):
        self.status_code, self._payload, self.text = status_code, payload, text

    def json(self):
        if self._payload is None:
            raise ValueError("no json")
        return self._payload


def make_bot(responses=None):
    bot = TelegramCommandBot.__new__(TelegramCommandBot)
    bot._base = f"https://api.telegram.org/bot{TOKEN}"
    bot._token = TOKEN
    bot._offset = 0
    bot._authorized_chat_id = "42"
    bot._last_poll_ok = None
    bot._last_poll_error = ""
    bot._poll_failures = 0
    bot._last_failure_log = 0.0
    bot._queue = list(responses or [])
    return bot


def with_responses(monkeypatch, bot, *responses):
    """Answer each getUpdates call with the next canned response."""
    queue = list(responses)

    def fake_get(url, **kwargs):
        return queue.pop(0) if queue else _Response(200, {"ok": True, "result": []})

    monkeypatch.setattr(tb, "_get", fake_get)
    return bot


@pytest.fixture(autouse=True)
def detach_bot():
    dashboard.set_telegram_bot(None)
    yield
    dashboard.set_telegram_bot(None)


# ── A rejected poll is no longer silent ───────────────────────────────────────

def test_a_conflict_is_recorded_with_telegrams_own_words(monkeypatch):
    """409 is the whole diagnosis: two copies of the bot on one token."""
    bot = with_responses(monkeypatch, make_bot(), _Response(409, {
        "ok": False, "error_code": 409,
        "description": "Conflict: terminated by other getUpdates request",
    }))

    assert bot._get_updates() == []
    assert "409" in bot._last_poll_error
    assert "Conflict" in bot._last_poll_error


def test_a_revoked_token_is_recorded(monkeypatch):
    bot = with_responses(monkeypatch, make_bot(), _Response(401, {
        "ok": False, "description": "Unauthorized"}))
    bot._get_updates()

    assert "401" in bot._last_poll_error and "Unauthorized" in bot._last_poll_error


def test_a_rejected_poll_is_logged_at_warning_not_debug(monkeypatch, caplog):
    """At DEBUG it was invisible: the deployed log level is INFO."""
    bot = with_responses(monkeypatch, make_bot(), _Response(409, {
        "description": "Conflict: terminated by other getUpdates request"}))

    with caplog.at_level("WARNING"):
        bot._get_updates()

    assert any("Telegram polling failing" in r.getMessage() for r in caplog.records)


def test_a_body_that_is_not_json_still_yields_something(monkeypatch):
    bot = with_responses(monkeypatch, make_bot(),
                         _Response(502, None, text="<html>Bad Gateway</html>"))
    bot._get_updates()

    assert "502" in bot._last_poll_error


def test_a_network_failure_in_the_loop_is_recorded(monkeypatch):
    bot = make_bot()
    bot._note_poll_failure("ConnectionError: dns failure")

    assert bot._poll_failures == 1
    assert "ConnectionError" in bot._last_poll_error


def test_repeated_failures_are_counted(monkeypatch):
    bot = make_bot()
    for _ in range(5):
        bot._note_poll_failure("ConnectionError: again")

    assert bot._poll_failures == 5


def test_the_log_is_not_written_every_two_seconds(monkeypatch, caplog):
    """A failing poll repeats constantly; the log must stay readable."""
    bot = make_bot()
    with caplog.at_level("WARNING"):
        for _ in range(50):
            bot._note_poll_failure("ConnectionError: again")

    warnings = [r for r in caplog.records if "polling failing" in r.getMessage()]
    assert len(warnings) == 1, "the first one, then once per interval"


def test_the_log_returns_after_the_interval(monkeypatch, caplog):
    bot = make_bot()
    bot._note_poll_failure("ConnectionError: again")
    bot._last_failure_log -= TelegramCommandBot.FAILURE_LOG_INTERVAL + 1

    with caplog.at_level("WARNING"):
        bot._note_poll_failure("ConnectionError: still")

    assert any("polling failing" in r.getMessage() for r in caplog.records)


# ── A successful poll clears the state ────────────────────────────────────────

def test_a_good_poll_records_that_it_worked(monkeypatch):
    bot = with_responses(monkeypatch, make_bot(),
                         _Response(200, {"ok": True, "result": []}))
    bot._get_updates()

    assert bot._last_poll_ok is not None
    assert bot._poll_failures == 0 and bot._last_poll_error == ""


def test_recovery_clears_an_earlier_failure(monkeypatch):
    bot = with_responses(
        monkeypatch, make_bot(),
        _Response(409, {"description": "Conflict"}),
        _Response(200, {"ok": True, "result": []}),
    )
    bot._get_updates()
    bot._get_updates()

    assert bot._poll_failures == 0 and bot._last_poll_error == ""


def test_updates_still_come_back_on_a_good_poll(monkeypatch):
    update = {"update_id": 1, "message": {"chat": {"id": 42}, "text": "AVGO"}}
    bot = with_responses(monkeypatch, make_bot(),
                         _Response(200, {"ok": True, "result": [update]}))

    assert bot._get_updates() == [update]


# ── The token never travels with the error ────────────────────────────────────

def test_the_token_is_redacted_from_an_error():
    """Every API URL embeds it, and a requests exception quotes the URL."""
    message = _redact_token(
        f"ConnectionError: HTTPSConnectionPool(host='api.telegram.org', "
        f"url=/bot{TOKEN}/getUpdates)", TOKEN)

    assert TOKEN not in message
    assert "<token>" in message


def test_even_the_numeric_prefix_is_redacted():
    """It identifies the bot, which is half of a leaked credential."""
    assert "6213444015" not in _redact_token(
        "error for bot 6213444015", TOKEN)


def test_redaction_without_a_token_does_not_crash():
    assert _redact_token("plain error", "") == "plain error"


def test_a_reported_failure_is_already_redacted(monkeypatch):
    bot = make_bot()
    bot._note_poll_failure(f"ConnectionError: url=/bot{TOKEN}/getUpdates")

    assert TOKEN not in bot._last_poll_error
    assert TOKEN not in str(bot.status())


def test_the_api_reason_prefers_telegrams_description():
    assert _api_reason(_Response(409, {"description": "Conflict: terminated"})) \
        == "Conflict: terminated"


def test_the_api_reason_falls_back_to_the_body():
    assert "Bad Gateway" in _api_reason(_Response(502, None, "Bad Gateway"))


# ── Reporting it from outside the process ─────────────────────────────────────

@pytest.fixture
def client():
    return TestClient(create_webhook_app(
        NotificationDispatcher(NotificationConfig()), ""))


def test_health_says_nothing_about_a_bot_that_is_not_running(client):
    body = client.get("/health").json()
    assert body["status"] == "running"
    assert "telegram" not in body


def test_health_reports_a_polling_bot(client, monkeypatch):
    bot = with_responses(monkeypatch, make_bot(),
                         _Response(200, {"ok": True, "result": []}))
    bot._get_updates()
    dashboard.set_telegram_bot(bot)

    state = client.get("/health").json()["telegram"]
    assert state["polling"] is True
    assert state["seconds_since_last_poll"] < 5


def test_health_reports_a_deaf_bot_while_the_server_is_fine(client):
    """The failure this exists for: green ping, dead bot."""
    bot = make_bot()
    bot._last_poll_ok = time.monotonic() - 3600
    dashboard.set_telegram_bot(bot)

    body = client.get("/health").json()
    assert body["status"] == "running", "the web server really is running"
    assert body["telegram"]["polling"] is False
    assert body["telegram"]["seconds_since_last_poll"] > 3000


def test_health_never_carries_the_error_text(client):
    """It is public and unauthenticated; the detail goes behind the password."""
    bot = make_bot()
    bot._note_poll_failure(f"ConnectionError: /bot{TOKEN}/getUpdates")
    dashboard.set_telegram_bot(bot)

    body = client.get("/health").json()
    assert "last_error" not in body["telegram"]
    assert TOKEN not in str(body)


def test_the_diagnostics_route_names_the_cause(client, monkeypatch):
    bot = with_responses(monkeypatch, make_bot(), _Response(409, {
        "description": "Conflict: terminated by other getUpdates request"}))
    bot._get_updates()
    dashboard.set_telegram_bot(bot)

    body = client.get("/api/diagnostics/telegram").json()
    assert body["configured"] is True
    assert "Conflict" in body["last_error"]
    assert body["consecutive_failures"] >= 1


def test_the_diagnostics_route_says_when_no_bot_is_configured(client):
    body = client.get("/api/diagnostics/telegram").json()

    assert body["configured"] is False
    assert "TELEGRAM_BOT_TOKEN" in body["reason"]


def test_a_bot_that_never_polled_is_not_reported_as_polling():
    assert make_bot().status()["polling"] is False
    assert make_bot().status()["seconds_since_last_poll"] is None


def test_the_status_says_whether_the_chat_is_locked_down():
    assert make_bot().status()["authorized_chat_id_set"] is True


# ── The loop keeps going ──────────────────────────────────────────────────────

def test_a_failing_poll_does_not_stop_the_loop(monkeypatch):
    """A bot that gave up would need a redeploy to come back."""
    bot = make_bot()
    calls = []

    def exploding():
        calls.append(1)
        if len(calls) < 3:
            raise RuntimeError("boom")
        raise KeyboardInterrupt      # the test's way out of the while loop

    monkeypatch.setattr(bot, "_get_updates", exploding)
    monkeypatch.setattr(tb.asyncio, "sleep", _no_sleep)

    with pytest.raises(KeyboardInterrupt):
        asyncio.run(bot.poll_loop())

    assert len(calls) == 3, "it kept polling after each failure"
    assert bot._poll_failures == 2


async def _no_sleep(seconds):
    return None
