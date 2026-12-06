"""The whole Faz 1 path in one process: webhook in, Telegram out (SPEC §5, ADR-0004).

The real pieces run together: FastAPI app with its lifespan, receiver, SQLite store,
processor, alert-line monitor and the python-telegram-bot application. Only the two ends
are replaced: Starlette's test client stands in for TradingView (no socket) and an
offline `BaseRequest` fake stands in for Telegram's HTTP API.
"""

import asyncio
import dataclasses
import datetime as dt
import json
import socket
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path

import pytest
import structlog
import uvicorn
from fastapi.testclient import TestClient
from structlog.testing import capture_logs

from propbot.risk import load_config_dir
from propbot.settings import Settings
from propbot.signals.receiver import WEBHOOK_PATH
from propbot.signals.service import (
    EXIT_FAILED,
    Service,
    ServiceError,
    ServiceParts,
    bind_listener,
    bot_id_of,
    is_loopback_host,
    run_service,
    single_bot_instance,
    single_instance,
    uvicorn_config,
)
from propbot.signals.tvconfig import load_tv_alerts_config
from propbot.store.db import (
    OutboxKind,
    OutboxRow,
    OutboxStatus,
    Outcome,
    SignalStatus,
    StateKey,
    Store,
)
from support import alerts, tg
from support.botlock import own_bot_id
from support.paths import CONFIG_FIXTURES, FIXTURES

TV_IP = "52.89.214.238"
STRANGER = "203.0.113.9"
PIN = "246810"
BAR_CLOSE_MS = alerts.BAR_TIME_MS + 60_000
NOW_MS = BAR_CLOSE_MS + 1_500  # 1.5 s after the bar closed: fresh
WAIT_SECONDS = 10.0

_CONFIG = load_config_dir(CONFIG_FIXTURES / "valid")
RISK = _CONFIG.risk
# Rules verified shortly before the test date, so entries carry no "unverified rules" banner.
VENUE = _CONFIG.venues["sample_2step"].model_copy(
    update={"rules_verified_at": dt.date(2026, 7, 10)}
)
TV = load_tv_alerts_config(FIXTURES / "tv_alerts" / "valid" / "full.yaml")


class FakeClock:
    def __init__(self, now_ms: int = NOW_MS) -> None:
        self.now_ms = now_ms

    def __call__(self) -> int:
        return self.now_ms


def settings() -> Settings:
    return Settings(
        telegram_bot_token=tg.BOT_TOKEN,
        telegram_allowed_chat_id=tg.CHAT_ID,
        tv_webhook_token=alerts.TOKEN,
        propbot_pin=PIN,
    )


def wait_until(condition: Callable[[], bool], what: str) -> None:
    deadline = time.monotonic() + WAIT_SECONDS
    while not condition():
        if time.monotonic() > deadline:
            raise AssertionError(f"timed out waiting for: {what}")
        time.sleep(0.01)


@dataclasses.dataclass
class Running:
    service: Service
    client: TestClient
    telegram: tg.FakeRequest
    store: Store
    clock: FakeClock
    failures: list[int]

    def post(self, body: bytes) -> dict[str, str]:
        response = self.client.post(WEBHOOK_PATH, content=body)
        assert response.status_code == 200, response.text
        answer: dict[str, str] = response.json()
        return answer

    def say(self, text: str) -> None:
        """Deliver a Telegram message from the whitelisted user through the polling path."""
        self.push(tg.private_update(text, sent_at_ms=self.clock.now_ms))

    def push(self, update: dict[str, object]) -> None:
        portal = self.client.portal
        assert portal is not None
        portal.call(self.telegram.push_update, update)

    def texts(self) -> list[str]:
        return self.telegram.sent_texts()

    def wait_for_text(self, fragment: str) -> str:
        wait_until(lambda: any(fragment in text for text in self.texts()), repr(fragment))
        return next(text for text in self.texts() if fragment in text)

    def wait_for_outcome(self, signal_id: int, outcome: Outcome) -> None:
        def done() -> bool:
            with self.store.transaction() as tx:
                row = tx.get_signal(signal_id)
            return row is not None and row.outcome is outcome

        wait_until(done, f"signal {signal_id} -> {outcome.value}")

    def state(self, key: StateKey) -> str | None:
        with self.store.transaction() as tx:
            return tx.get_state(key)


@pytest.fixture(autouse=True)
def default_structlog() -> None:
    """Start from structlog's defaults so `capture_logs` sees every event of the test."""
    structlog.reset_defaults()


@contextmanager
def running(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    telegram: tg.FakeRequest | None = None,
    prepare: Callable[[Store], None] | None = None,
    hold_ms: int = 0,
) -> Iterator[Running]:
    """Start the service on a fresh database file and stop it cleanly afterwards."""
    monkeypatch.setattr("propbot.notify.telegram._IDLE_POLL_SECONDS", 0.02)
    # Commands are held for three seconds after the bot's first answer from Telegram (two
    # processes with one token, ADR-0004). Not here: every test would wait them out.
    monkeypatch.setattr("propbot.notify.telegram.ARRIVAL_HOLD_MS", hold_ms)
    fake = telegram or tg.FakeRequest()
    clock = FakeClock()
    failures: list[int] = []
    with Store(tmp_path / "propbot.db") as store:
        if prepare is not None:
            prepare(store)
        service = Service(
            ServiceParts(
                settings=settings(),
                risk=RISK,
                venue=VENUE,
                venue_name="sample_2step",
                tv=TV,
                store=store,
                clock=clock,
                telegram_request=fake,
                telegram_updates_request=fake,
            ),
            on_failure=lambda: failures.append(1),
        )
        with TestClient(service.app, client=(TV_IP, 50000)) as client:
            yield Running(service, client, fake, store, clock, failures)


# --- the path ------------------------------------------------------------------------------


def test_an_entry_alert_becomes_one_telegram_message(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with running(tmp_path, monkeypatch) as bot:
        assert bot.post(alerts.alert_bytes()) == {"status": "queued"}
        message = bot.wait_for_text("[SİNYAL]")
        assert bot.post(alerts.alert_bytes()) == {"status": "duplicate"}
        bot.say("/durum")
        status = bot.wait_for_text("signal")

        lines = message.splitlines()
        assert lines[0] == f"[SİNYAL] NY ORB FVG · FVG · LONG · {alerts.SYMBOL}"
        assert "SAMPLEFIRM US500.sample'te PİYASA emri; SL/TP'yi emirle BİRLİKTE gir" in message
        assert "risk ≈ $250 (%0.25) · günlük bütçe $250/$1000 (bu sinyal dahil)" in message
        assert lines[-1].startswith("id 1 · bar ")
        assert "KURALLAR DOĞRULANMADI" not in message
        assert "KILL" not in status or "aktif" in status
        with bot.store.transaction() as tx:
            row = tx.get_signal(1)
            used = tx.budget_used(dt.date(2026, 7, 21))
            counts = tx.outbox_counts()
        assert row is not None
        assert (row.status, row.outcome) == (SignalStatus.DONE, Outcome.FORWARDED)
        assert used == 250.0
        assert counts[OutboxStatus.PENDING] == 0
        assert alerts.TOKEN not in row.payload_json
    # One signal, one message: the duplicate produced nothing.
    assert sum("[SİNYAL]" in text for text in bot.texts()) == 1
    assert bot.telegram.chat_ids() == {tg.CHAT_ID}
    assert bot.service.failure is None
    assert bot.failures == []


def test_a_trade_is_followed_from_entry_to_exit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with running(tmp_path, monkeypatch) as bot:
        bot.post(json.dumps(alerts.ny_orb_fvg_entry("long")).encode())
        bot.wait_for_text("[SİNYAL]")
        for build, marker in (
            (alerts.ny_orb_fvg_stop_update, "[STOP GÜNCELLE]"),
            (alerts.ny_orb_fvg_exit, "[ÇIKIŞ]"),
        ):
            payload = build("long")
            bar_time = payload["bar_time"]
            assert isinstance(bar_time, int)
            bot.clock.now_ms = bar_time + 60_000 + 1_000
            assert bot.post(json.dumps(payload).encode()) == {"status": "queued"}
            bot.wait_for_text(marker)

    order = [text.split("]")[0] + "]" for text in bot.texts()]
    assert order == ["[SİNYAL]", "[STOP GÜNCELLE]", "[ÇIKIŞ]"]
    assert "(giriş id 1)" in bot.texts()[1]
    assert "PİYASADAN KAPAT" in bot.texts()[2]


def test_signals_queued_before_a_restart_are_processed_on_start(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def leave_a_queued_signal(store: Store) -> None:
        tg.add_signal(store, outcome=None)

    with running(tmp_path, monkeypatch, prepare=leave_a_queued_signal) as bot:
        bot.wait_for_text("[SİNYAL]")
        with bot.store.transaction() as tx:
            assert tx.queue_depth() == 0


def signal_message(bot: Running, signal_id: int) -> OutboxRow:
    with bot.store.transaction() as tx:
        (row,) = (row for row in tx.messages_for_signal(signal_id) if row.kind is OutboxKind.SIGNAL)
    return row


def test_an_entry_of_this_process_is_never_flagged_as_possibly_delivered(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Telegram is slow at start-up: the first getMe is still open when the processor
    # forwards a fresh entry. No send of that message was attempted by anybody, so it must
    # not be marked "may have been delivered" (its risk would stay counted for nothing).
    fake = tg.FakeRequest()
    connected = threading.Event()

    async def slow_get_me(_call: tg.Call) -> None:
        while not connected.is_set():
            await asyncio.sleep(0.01)

    fake.script("getMe", slow_get_me)
    with running(tmp_path, monkeypatch, telegram=fake) as bot:
        assert bot.post(alerts.alert_bytes()) == {"status": "queued"}
        bot.wait_for_outcome(1, Outcome.FORWARDED)
        assert bot.texts() == []  # still connecting
        assert signal_message(bot, 1).delivery_uncertain is False

        connected.set()
        bot.wait_for_text("[SİNYAL]")

        wait_until(lambda: signal_message(bot, 1).status is OutboxStatus.SENT, "message sent")
        assert signal_message(bot, 1).delivery_uncertain is False


def test_an_entry_left_pending_by_the_previous_process_is_flagged_at_start(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The previous process may have died between a successful send and recording it.
    def leave_a_pending_entry(store: Store) -> None:
        tg.forwarded_entry(store, prop_day=dt.date(2026, 7, 21), now_ms=NOW_MS)

    with (
        capture_logs() as logs,
        running(tmp_path, monkeypatch, prepare=leave_a_pending_entry) as bot,
    ):
        bot.wait_for_text("[SİNYAL] id 1")
        assert signal_message(bot, 1).delivery_uncertain is True

    flagged = [entry for entry in logs if entry["event"] == "telegram_pending_entries_uncertain"]
    assert [entry["count"] for entry in flagged] == [1]


def test_a_late_entry_is_reported_as_stale_and_not_counted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with running(tmp_path, monkeypatch) as bot:
        bot.clock.now_ms = BAR_CLOSE_MS + 5 * 60_000

        assert bot.post(alerts.alert_bytes()) == {"status": "stale"}
        message = bot.wait_for_text("[BAYAT SİNYAL — ATLA]")

        assert "[SİNYAL]" not in message
        with bot.store.transaction() as tx:
            assert tx.budget_used(dt.date(2026, 7, 21)) == 0.0


def test_another_chart_and_a_tight_stop_are_answered_with_skip_and_count_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # User decisions 46 and 33, through the real path: webhook -> queue -> Telegram.
    with running(tmp_path, monkeypatch) as bot:
        other_chart = json.dumps(alerts.ny_orb_fvg_entry(symbol="CME_MINI:NQ1!")).encode()
        tight_stop = json.dumps(alerts.ny_orb_fvg_entry(stop=5122.0)).encode()

        assert bot.post(other_chart) == {"status": "queued"}
        wrong_symbol = bot.wait_for_text("Sembol kabul listesinde değil")
        assert bot.post(tight_stop) == {"status": "queued"}
        too_tight = bot.wait_for_text("Stop çok dar")
        bot.say("/durum")
        status = bot.wait_for_text("sembol listede değil 1")

        assert wrong_symbol.startswith("[SİNYAL — ATLA] NY ORB FVG · FVG · LONG · CME_MINI:NQ1!\n")
        assert too_tight.startswith(f"[SİNYAL — ATLA] NY ORB FVG · FVG · LONG · {alerts.SYMBOL}\n")
        assert "(1.25 puan; alt sınır 1.50 puan)" in too_tight
        assert "stop çok dar 1" in status
        with bot.store.transaction() as tx:
            outcomes = [tx.get_signal(signal_id) for signal_id in (1, 2)]
            used = tx.budget_used(dt.date(2026, 7, 21))
        assert [row.outcome for row in outcomes if row is not None] == [
            Outcome.SKIP_SYMBOL,
            Outcome.SKIP_STOP_TOO_TIGHT,
        ]
        assert used == 0.0
    assert not any(text.startswith("[SİNYAL]") for text in bot.texts())
    assert bot.failures == []


# --- two processes with one bot token (user decision 53) -------------------------------------

CONFLICT_409 = tg.error_response(409, "Conflict: terminated by other getUpdates request")


def test_a_copy_that_meets_another_poller_stays_up_forwards_exits_and_no_entries(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The whole service: it must not die (a supervisor would restart it every few seconds,
    # each time taking updates from the other process and dropping alerts in between).
    def an_open_trade(store: Store) -> None:
        tg.forwarded_entry(store, prop_day=dt.date(2026, 7, 21), now_ms=NOW_MS, delivered=True)

    fake = tg.FakeRequest()
    fake.script("getUpdates", CONFLICT_409, CONFLICT_409)
    with running(tmp_path, monkeypatch, telegram=fake, prepare=an_open_trade) as bot:
        alarm = bot.wait_for_text("BEKLEMEDE: aynı bot token'ıyla başka bir süreç")
        wait_until(lambda: bot.state(StateKey.STANDBY) == "1", "standby mark")

        entry = alerts.alert_payload(strategy_id="asian_sweep", setup="SWEEP_FVG")
        assert bot.post(json.dumps(entry).encode()) == {"status": "queued"}
        skipped = bot.wait_for_text("[SİNYAL — ATLA] Asian Sweep")
        exit_payload = alerts.ny_orb_fvg_exit("long")
        bar_time = exit_payload["bar_time"]
        assert isinstance(bar_time, int)
        bot.clock.now_ms = bar_time + 60_000 + 1_000
        assert bot.post(json.dumps(exit_payload).encode()) == {"status": "queued"}
        closing = bot.wait_for_text("[ÇIKIŞ]")

        assert alarm.startswith("[ALARM] Bu PropBot kopyası BEKLEMEDE: ")
        assert "Bu kopya BEKLEMEDE" in skipped
        assert "(giriş id 1)" in closing
        with bot.store.transaction() as tx:
            second = tx.get_signal(2)
            used = tx.budget_used(dt.date(2026, 7, 21))
        assert second is not None
        assert second.outcome is Outcome.SKIP_STANDBY
        assert used == 250.0  # the open trade only
        # Polling ended with the second Conflict (plus the library's last short request).
        assert [call["timeout"] for call in fake.calls_to("getUpdates")] == [10, 10, 0]
        assert bot.service.failure is None
    assert bot.failures == []
    assert not any(text.startswith("[SİNYAL]") for text in bot.texts())


def test_a_command_right_after_the_start_waits_for_the_arrival_hold(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The real hold, on the real clock, shortened to keep the test quick.
    with running(tmp_path, monkeypatch, hold_ms=600) as bot:
        asked = time.monotonic()
        bot.say("/mod")
        bot.wait_for_text("Mod: signal")
        waited = time.monotonic() - asked
        bot.say("/mod")
        wait_until(lambda: sum("Mod: signal" in text for text in bot.texts()) == 2, "second reply")

    assert waited >= 0.5
    assert bot.failures == []


# --- commands through the real polling path -------------------------------------------------


def test_kill_stops_entries_but_not_exits(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    with running(tmp_path, monkeypatch) as bot:
        bot.post(alerts.alert_bytes())
        bot.wait_for_text("[SİNYAL]")
        bot.say(f"/kill {PIN}")
        wait_until(lambda: bot.state(StateKey.KILLED) == "1", "KILLED flag")
        wait_until(lambda: bool(bot.telegram.calls_to("deleteMessage")), "PIN message deleted")

        second_entry = alerts.alert_payload(strategy_id="asian_sweep", setup="SWEEP_FVG")
        bot.post(json.dumps(second_entry).encode())
        bot.wait_for_outcome(2, Outcome.SUPPRESSED_KILLED)
        exit_payload = alerts.ny_orb_fvg_exit("long")
        bar_time = exit_payload["bar_time"]
        assert isinstance(bar_time, int)
        bot.clock.now_ms = bar_time + 60_000 + 1_000
        bot.post(json.dumps(exit_payload).encode())
        bot.wait_for_text("[ÇIKIŞ]")

    assert sum("[SİNYAL]" in text for text in bot.texts()) == 1
    assert all(PIN not in text for text in bot.texts())


def test_other_chats_get_no_answer(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    with running(tmp_path, monkeypatch) as bot:
        bot.push(tg.other_user_update("/durum", sent_at_ms=NOW_MS))
        bot.push(tg.group_update(f"/kill {PIN}", sent_at_ms=NOW_MS, chat_id=tg.CHAT_ID))
        bot.say("/saglik")
        bot.wait_for_text("TR")

        assert bot.state(StateKey.KILLED) is None

    assert bot.telegram.chat_ids() == {tg.CHAT_ID}
    assert len(bot.texts()) == 1  # only the answer to the whitelisted user's /saglik


def test_strangers_reach_neither_the_queue_nor_telegram(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with running(tmp_path, monkeypatch) as bot:
        # No `with`: entering a second client would run the app's lifespan a second time.
        outsider = TestClient(bot.service.app, client=(STRANGER, 40000))
        answer = outsider.post(WEBHOOK_PATH, content=alerts.alert_bytes())
        bot.say("/durum")
        bot.wait_for_text("signal")

        assert answer.status_code == 403
        with bot.store.transaction() as tx:
            assert tx.signals_received_between(0, 2**62) == []
    assert all("[SİNYAL]" not in text for text in bot.texts())


# --- supervision ---------------------------------------------------------------------------


def test_a_dying_task_is_reported_as_a_failure_without_leaking_the_token(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rejected = tg.FakeRequest()
    rejected.script("getMe", tg.error_response(401, "Unauthorized"))

    with capture_logs() as logs, running(tmp_path, monkeypatch, telegram=rejected) as bot:
        wait_until(lambda: bot.service.failure is not None, "task failure")
        wait_until(lambda: bot.failures == [1], "on_failure callback")
        # The receiver still stores alerts while the process is on its way down.
        assert bot.post(alerts.alert_bytes()) == {"status": "queued"}

    assert bot.service.failure == "telegram"
    died = [entry for entry in logs if entry["event"] == "service_task_died"]
    assert [(entry["task"], entry["error_type"]) for entry in died] == [
        ("telegram", "TelegramFatalError")
    ]
    assert tg.BOT_TOKEN not in json.dumps(logs, default=str)


def test_a_clean_stop_is_not_a_failure(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    with capture_logs() as logs, running(tmp_path, monkeypatch) as bot:
        bot.say("/durum")
        bot.wait_for_text("signal")

    assert bot.service.failure is None
    assert bot.failures == []
    events = [entry["event"] for entry in logs]
    assert "service_started" in events
    assert events[-1] == "service_stopped"
    stopped = logs[-1]
    assert stopped["cancelled"] == []  # every task ended by itself within the grace period


# --- server configuration ------------------------------------------------------------------


@pytest.mark.parametrize("host", ["127.0.0.1", "::1", "127.0.0.53"])
def test_loopback_hosts_are_accepted(host: str) -> None:
    assert is_loopback_host(host)


@pytest.mark.parametrize(
    "host", ["0.0.0.0", "::", "192.168.1.10", "10.0.0.5", "localhost", "example.org", "", "[::1]"]
)
def test_every_other_host_is_refused(host: str) -> None:
    assert not is_loopback_host(host)


def test_run_service_refuses_to_listen_on_a_public_interface(tmp_path: Path) -> None:
    with Store(tmp_path / "propbot.db") as store:
        parts = ServiceParts(
            settings=settings(),
            risk=RISK,
            venue=VENUE,
            venue_name="sample_2step",
            tv=TV,
            store=store,
        )

        with pytest.raises(ServiceError, match="yalnızca loopback"):
            run_service(parts, host="0.0.0.0", port=8000)


def test_run_service_sends_event_loop_errors_through_the_logger(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # asyncio's default handler writes the exception text through the "asyncio" stdlib logger;
    # here the error must arrive as our own event (type and redacted traceback).
    async def serve_once(_server: uvicorn.Server, sockets: object = None) -> None:
        asyncio.get_running_loop().call_exception_handler(
            {
                "message": "Task exception was never retrieved",
                "exception": RuntimeError("background task failed"),
            }
        )

    monkeypatch.setattr(uvicorn.Server, "serve", serve_once)
    monkeypatch.setenv("PTB_TIMEDELTA", "true")  # `run_service` sets it when it is missing
    with Store(tmp_path / "propbot.db") as store:
        parts = ServiceParts(
            settings=settings(),
            risk=RISK,
            venue=VENUE,
            venue_name="sample_2step",
            tv=TV,
            store=store,
            telegram_request=tg.FakeRequest(),
            telegram_updates_request=tg.FakeRequest(),
        )
        with capture_logs() as logs:
            assert run_service(parts, host="127.0.0.1", port=0) == 0

    (entry,) = [entry for entry in logs if entry["event"] == "event_loop_error"]
    assert entry["detail"] == "Task exception was never retrieved"
    assert entry["error_type"] == "RuntimeError"
    assert isinstance(entry["exc_info"], RuntimeError)


def service_parts(store: Store, fake: tg.FakeRequest) -> ServiceParts:
    return ServiceParts(
        settings=settings(),
        risk=RISK,
        venue=VENUE,
        venue_name="sample_2step",
        tv=TV,
        store=store,
        telegram_request=fake,
        telegram_updates_request=fake,
    )


def test_a_dead_background_task_ends_the_real_service_with_a_failure_code(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # ADR-0004: a bot that looks alive but forwards nothing must not keep running. The real
    # server on a real loopback port; Telegram rejects the token, so the Telegram task dies.
    monkeypatch.setenv("PTB_TIMEDELTA", "true")
    fake = tg.FakeRequest()
    fake.script("getMe", tg.error_response(401, "Unauthorized"))
    outcome: list[object] = []
    with Store(tmp_path / "propbot.db") as store:
        parts = service_parts(store, fake)

        def serve() -> None:
            try:
                outcome.append(run_service(parts, host="127.0.0.1", port=0))
            except BaseException as error:
                outcome.append(error)

        thread = threading.Thread(target=serve, daemon=True)
        with capture_logs() as logs:
            thread.start()
            thread.join(WAIT_SECONDS)
        assert not thread.is_alive(), "the service kept running with a dead background task"

    assert outcome == [EXIT_FAILED]
    events = [entry["event"] for entry in logs]
    assert "service_task_died" in events
    assert events[-1] == "service_exit"
    assert tg.BOT_TOKEN not in repr(logs)


def test_a_port_that_is_taken_is_refused_before_anything_is_started(tmp_path: Path) -> None:
    # A second copy started by mistake: it must not act on the live database or bot
    # (uvicorn alone would start the application first and fail to bind afterwards).
    fake = tg.FakeRequest()
    with socket.socket() as taken, Store(tmp_path / "propbot.db") as store:
        taken.bind(("127.0.0.1", 0))
        taken.listen()
        port = taken.getsockname()[1]
        # What the live process leaves: its last tick ten seconds ago, an entry on its way.
        with store.transaction() as tx:
            tx.set_state(StateKey.LAST_ALIVE_MS, str(NOW_MS - 10_000), NOW_MS)
        signal_id, message_id = tg.forwarded_entry(
            store, prop_day=dt.date(2026, 7, 21), now_ms=NOW_MS
        )

        with pytest.raises(ServiceError, match=f"127.0.0.1:{port} dinlenemiyor"):
            run_service(service_parts(store, fake), host="127.0.0.1", port=port)

        with store.transaction() as tx:
            messages = tx.messages_created_between(0, 2**62)
            last_alive = tx.get_state(StateKey.LAST_ALIVE_MS)
    assert fake.calls == []
    assert [(row.id, row.status, row.delivery_uncertain) for row in messages] == [
        (message_id, OutboxStatus.PENDING, False)
    ]
    assert last_alive == str(NOW_MS - 10_000)
    assert signal_id == 1


@pytest.mark.parametrize("host", ["127.0.0.1", "::1"])
def test_the_listener_is_bound_to_the_loopback_address_asked_for(host: str) -> None:
    try:
        listener = bind_listener(host, 0)
    except ServiceError:
        pytest.skip(f"{host} is not available on this machine")
    with listener:
        bound_host, bound_port = listener.getsockname()[:2]
        assert bound_host == host
        assert bound_port > 0
        # Listening already: nobody else gets this port, not even before the server runs.
        with pytest.raises(ServiceError, match="dinlenemiyor"):
            bind_listener(host, bound_port)
        with socket.create_connection((host, bound_port), timeout=2):
            pass  # accepted into the backlog


def test_a_lock_file_that_cannot_be_opened_is_reported_in_words(tmp_path: Path) -> None:
    missing_folder = tmp_path / "no-such-folder" / "propbot.db.lock"

    with (
        pytest.raises(ServiceError, match="kilit dosyası açılamıyor") as caught,
        single_instance(missing_folder),
    ):
        raise AssertionError("a lock in a folder that does not exist was taken")

    assert str(missing_folder) in str(caught.value)


def test_one_database_runs_one_service(tmp_path: Path) -> None:
    lock_path = tmp_path / "propbot.db.lock"

    with single_instance(lock_path):
        assert lock_path.stat().st_mode & 0o777 == 0o600
        with (
            pytest.raises(ServiceError, match="başka bir `propbot serve` var"),
            single_instance(lock_path),
        ):
            raise AssertionError("a second instance got the lock")

    # Released with the first instance; a lock file left behind does not block a start.
    with single_instance(lock_path):
        assert lock_path.exists()


# --- one service per Telegram bot on this machine (user decision 53) -------------------------

# Made-up bot ids, unlikely to belong to anything that runs on the machine of the tests, and
# this test process's own: another test run on the same machine locks other names.
LOCK_BOT_ID = own_bot_id(7999)
OTHER_BOT_ID = own_bot_id(7998)
HOLD_THE_BOT = (
    "import sys, time\n"
    "from propbot.signals.service import single_bot_instance\n"
    "with single_bot_instance(sys.argv[1]):\n"
    "    print('locked', flush=True)\n"
    "    time.sleep(60)\n"
)


def test_the_bot_id_is_the_public_part_of_the_token() -> None:
    assert bot_id_of("7999000111:AAF-fake_bot_key_0123456789abcdefghi") == "7999000111"


def test_one_bot_runs_one_service_on_this_machine() -> None:
    with single_bot_instance(LOCK_BOT_ID):
        with (
            pytest.raises(ServiceError, match="bu Telegram botuyla çalışan başka bir") as caught,
            single_bot_instance(LOCK_BOT_ID),
        ):
            raise AssertionError("a second instance got the bot")
        assert LOCK_BOT_ID not in str(caught.value)
        # Another bot is another lock: a trial copy with a bot of its own may run.
        with single_bot_instance(OTHER_BOT_ID):
            pass

    # Released with the first instance: nothing is left behind to clean up.
    with single_bot_instance(LOCK_BOT_ID):
        pass


def test_the_bot_lock_holds_between_processes_and_ends_with_its_process() -> None:
    # The copy that runs is another process (the systemd service, say); and it may die
    # without any clean-up at all.
    holder = subprocess.Popen(
        [sys.executable, "-c", HOLD_THE_BOT, LOCK_BOT_ID], stdout=subprocess.PIPE, text=True
    )
    try:
        assert holder.stdout is not None
        assert holder.stdout.readline().strip() == "locked"
        with (
            pytest.raises(ServiceError, match="bu Telegram botuyla çalışan başka bir"),
            single_bot_instance(LOCK_BOT_ID),
        ):
            raise AssertionError("the bot was taken while another process held it")
        holder.kill()  # SIGKILL: no handler, no `finally`
        holder.wait(timeout=10)
        with single_bot_instance(LOCK_BOT_ID):
            pass
    finally:
        holder.kill()
        holder.wait(timeout=10)
        if holder.stdout is not None:
            holder.stdout.close()


@pytest.mark.parametrize("bot_id", ["", "12a", "12 3", "-5", "１２３", "7999000111:AAF"])
def test_a_bot_id_that_is_not_a_number_locks_nothing(bot_id: str) -> None:
    with (
        pytest.raises(ServiceError, match="Telegram bot kimliği okunamadı") as caught,
        single_bot_instance(bot_id),
    ):
        raise AssertionError("a lock was taken under a malformed name")
    assert "AAF" not in str(caught.value)


def test_the_bot_lock_leaves_no_file_behind(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # An abstract socket name: not in the working directory, not under /tmp (which the
    # systemd unit replaces with a private one that a hand-started copy could not see).
    monkeypatch.chdir(tmp_path)

    with single_bot_instance(LOCK_BOT_ID):
        assert list(tmp_path.iterdir()) == []
        names = Path("/proc/net/unix").read_text(encoding="utf-8")
        assert f"@propbot-telegram-bot-{LOCK_BOT_ID}" in names


def test_the_service_hands_its_instance_name_to_the_telegram_service(tmp_path: Path) -> None:
    with Store(tmp_path / "propbot.db") as store:
        parts = dataclasses.replace(service_parts(store, tg.FakeRequest()), instance="vps-1")
        service = Service(parts)

    assert service.telegram._instance == "vps-1"


def test_uvicorn_leaves_the_peer_address_and_the_logging_alone() -> None:
    async def app(_scope: object, _receive: object, _send: object) -> None:
        return None

    config = uvicorn_config(app, host="127.0.0.1", port=8123)

    assert isinstance(config, uvicorn.Config)
    assert (config.host, config.port) == ("127.0.0.1", 8123)
    # uvicorn would otherwise rewrite the peer from X-Forwarded-For when it is 127.0.0.1.
    assert config.proxy_headers is False
    assert config.server_header is False
    assert config.access_log is False
    assert config.log_config is None
    assert config.lifespan == "on"


def test_secrets_are_not_part_of_the_parts_repr(tmp_path: Path) -> None:
    with Store(tmp_path / "propbot.db") as store:
        parts = ServiceParts(
            settings=settings(),
            risk=RISK,
            venue=VENUE,
            venue_name="sample_2step",
            tv=TV,
            store=store,
        )

    text = repr(parts)
    assert tg.BOT_TOKEN not in text
    assert alerts.TOKEN not in text
    assert PIN not in text
