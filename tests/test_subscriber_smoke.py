import datetime
import logging
import os
import signal
from concurrent.futures import TimeoutError

import pytest

import subscriber
from trading.off_hours_queue import QueueCapacityError


class FakeMessage:
    def __init__(self, data: bytes, message_id: str = "msg-1"):
        self.data = data
        self.message_id = message_id
        self.delivery_attempt = 2
        self.acked = False
        self.ack_count = 0
        self.nacked = False

    def ack(self):
        self.acked = True
        self.ack_count += 1

    def nack(self):
        self.nacked = True


class FakeDispatcher:
    def __init__(self):
        self.signals = []

    async def dispatch(self, signal):
        self.signals.append(signal)
        return type("DispatchResult", (), {"status": "executed", "message": "ok-message"})()


def test_handle_message_acknowledges_valid_signal():
    dispatcher = FakeDispatcher()
    message = FakeMessage(b'{"type":"BUY","ticker":"005930","market":"KR","price":82000}')
    subscriber._handle_message(message, dispatcher)

    assert message.acked is True
    assert message.ack_count == 1
    assert dispatcher.signals[0].ticker == "005930"


def test_handle_message_acknowledges_invalid_signal():
    dispatcher = FakeDispatcher()
    message = FakeMessage(b"{bad json")
    subscriber._handle_message(message, dispatcher)

    assert message.acked is True
    assert dispatcher.signals == []


def test_handle_message_logs_dispatch_message(caplog):
    dispatcher = FakeDispatcher()
    message = FakeMessage(b'{"type":"BUY","ticker":"005930","market":"KR","price":82000}')

    with caplog.at_level(logging.INFO, logger="subscriber"):
        subscriber._handle_message(message, dispatcher, logger=subscriber.LOGGER)

    assert "message_id=msg-1" in caplog.text
    assert "delivery_attempt=2" in caplog.text
    assert "Dispatching BUY" in caplog.text
    assert "-> executed: ok-message" in caplog.text
    assert "Acknowledged Pub/Sub message" in caplog.text


def test_handle_message_optionally_logs_raw_pubsub_payload(tmp_path):
    dispatcher = FakeDispatcher()
    message = FakeMessage(b'{"type":"BUY","ticker":"005930","market":"KR","price":82000}')
    raw_log = tmp_path / "raw_pubsub.log"
    raw_logger = subscriber._configure_raw_pubsub_logging(str(raw_log))

    try:
        subscriber._handle_message(message, dispatcher, raw_logger=raw_logger)
    finally:
        subscriber._configure_raw_pubsub_logging(None)

    text = raw_log.read_text(encoding="utf-8")
    assert '"bytes": 60' in text
    assert '"context": "message_id=msg-1 delivery_attempt=2"' in text
    assert '"payload":' in text
    assert '005930' in text


def test_handle_message_nacks_safe_queue_capacity_failure():
    class FullQueueDispatcher:
        async def dispatch(self, signal):
            raise QueueCapacityError("queue full")

    message = FakeMessage(
        b'{"type":"BUY","ticker":"AAPL","market":"US","price":100}'
    )

    subscriber._handle_message(message, FullQueueDispatcher())

    assert message.nacked is True
    assert message.ack_count == 0


def test_parse_args_raw_pubsub_log_file_from_env(monkeypatch):
    monkeypatch.setenv("RAW_PUBSUB_LOG_FILE", "logs/raw_pubsub.log")

    args = subscriber.parse_args([])

    assert args.raw_pubsub_log_file == "logs/raw_pubsub.log"


def test_raw_pubsub_logging_ignores_main_warning_level(tmp_path):
    dispatcher = FakeDispatcher()
    message = FakeMessage(b'{"type":"BUY","ticker":"005930","market":"KR","price":82000}')
    raw_log = tmp_path / "raw_pubsub.log"

    subscriber._configure_logging(None, level="WARNING")
    raw_logger = subscriber._configure_raw_pubsub_logging(str(raw_log))

    try:
        subscriber._handle_message(message, dispatcher, raw_logger=raw_logger)
    finally:
        subscriber._configure_raw_pubsub_logging(None)

    text = raw_log.read_text(encoding="utf-8")
    assert '"payload":' in text
    assert '005930' in text


def test_web_ui_flag_still_requires_pubsub_settings(monkeypatch):
    launched = []

    monkeypatch.delenv("GCP_PROJECT_ID", raising=False)
    monkeypatch.delenv("GCP_PUBSUB_SUBSCRIPTION_ID", raising=False)
    monkeypatch.setattr(subscriber, "_start_web_ui_thread", lambda **kwargs: launched.append(kwargs))

    try:
        subscriber.main(["--web-ui", "--log-file", ""])
    except SystemExit as exc:
        assert "GCP_PROJECT_ID" in str(exc)
    else:  # pragma: no cover - defensive assertion
        raise AssertionError("missing Pub/Sub settings should stop startup")

    assert launched == []


def test_web_ui_flag_runs_alongside_subscriber(monkeypatch):
    import sys
    import types

    launched = []
    stopped = []
    closed = []
    shutdown_order = []

    class FakeDispatcher:
        dry_run = True
        trading_mode = "demo"
        stop_loss_watcher_config = subscriber.StopLossWatcherConfig(enabled=False)
        stop_loss_tracker = object()

        def __init__(self, **kwargs):
            self.kwargs = kwargs

    class FakeQueueWorker:
        def __init__(self, dispatcher, poll_seconds, work_tracker):
            self.dispatcher = dispatcher
            self.poll_seconds = poll_seconds

        def start(self):
            pass

        def request_stop(self):
            pass

        def stop(self):
            stopped.append(True)

    class FakeFuture:
        _StreamingPullFuture__manager = type("Manager", (), {"_closed": True})()

        def __init__(self):
            self.result_calls = 0

        def result(self, timeout=None):
            self.result_calls += 1
            if self.result_calls == 1:
                raise KeyboardInterrupt
            if self.result_calls == 2:
                assert timeout == 10
                shutdown_order.append("bounded-timeout")
                raise TimeoutError
            assert timeout is None
            shutdown_order.append("streaming-complete")

        def cancel(self):
            pass

    class FakeSubscriberClient:
        def __init__(self, credentials=None):
            self.credentials = credentials

        def subscription_path(self, project_id, subscription_id):
            return f"projects/{project_id}/subscriptions/{subscription_id}"

        def subscribe(self, subscription_path, callback, *, flow_control, await_callbacks_on_shutdown):
            assert flow_control.max_messages == 1
            assert await_callbacks_on_shutdown is True
            return FakeFuture()

        def close(self):
            shutdown_order.append("client-close")
            closed.append(True)

    fake_pubsub = types.SimpleNamespace(
        SubscriberClient=FakeSubscriberClient,
        types=types.SimpleNamespace(
            FlowControl=lambda **kwargs: types.SimpleNamespace(**kwargs)
        ),
    )
    monkeypatch.setitem(sys.modules, "google.cloud.pubsub_v1", fake_pubsub)
    monkeypatch.setattr(subscriber, "TradeDispatcher", FakeDispatcher)
    monkeypatch.setattr(subscriber, "QueueWorker", FakeQueueWorker)
    monkeypatch.setattr(
        subscriber,
        "_start_web_ui_thread",
        lambda **kwargs: launched.append(kwargs)
        or types.SimpleNamespace(
            name="web-ui",
            join=lambda timeout=None: None,
            is_alive=lambda: False,
        ),
    )

    subscriber.main([
        "--web-ui",
        "--project-id",
        "project",
        "--subscription-id",
        "subscription",
        "--log-file",
        "",
        "--dry-run",
        "--disable-telegram-poller",
    ])

    assert len(launched) == 1
    assert launched[0]["force_dry_run"] is True
    expected_queue = (
        __import__("pathlib").Path(os.environ["PRISM_RUNTIME_DIR"])
        / "off_hours_queue.json"
    )
    assert launched[0]["queue_path"] == expected_queue
    assert isinstance(launched[0]["work_tracker"], subscriber.ActiveWorkTracker)
    assert hasattr(launched[0]["shutdown_event"], "set")
    assert launched[0]["shutdown_event"].is_set()
    assert stopped == [True]
    assert closed == [True]
    assert shutdown_order == ["bounded-timeout", "streaming-complete", "client-close"]


def test_parse_args_web_ui_flag():
    args = subscriber.parse_args(["--web-ui"])
    assert args.web_ui is True


@pytest.mark.parametrize("value,expected", [("true", True), ("1", True), (" YES ", True), ("on", True), ("false", False), ("", False), ("invalid", False)])
def test_parse_args_web_ui_from_env(monkeypatch, value, expected):
    monkeypatch.setenv("WEBUI_ENABLED", value)
    assert subscriber.parse_args([]).web_ui is expected


def test_parse_args_web_ui_disabled_by_default(monkeypatch):
    monkeypatch.delenv("WEBUI_ENABLED", raising=False)
    assert subscriber.parse_args([]).web_ui is False


def test_parse_args_rejects_nonpositive_queue_poll_interval():
    with pytest.raises(SystemExit):
        subscriber.parse_args(["--queue-poll-seconds", "0"])


def test_active_work_tracker_waits_for_callback_completion():
    import threading

    tracker = subscriber.ActiveWorkTracker()
    entered = threading.Event()
    release = threading.Event()

    def callback(_message):
        entered.set()
        release.wait(timeout=2)

    thread = threading.Thread(target=tracker.wrap(callback), args=(object(),))
    thread.start()
    assert entered.wait(timeout=1)
    assert tracker.active_count == 1
    assert tracker.wait_for_idle(0.01) is False
    release.set()
    assert tracker.wait_for_idle(1) is True
    thread.join(timeout=1)

    tracker.close()
    assert tracker.begin() is False


def test_closed_work_tracker_releases_late_pubsub_message_without_dispatch():
    tracker = subscriber.ActiveWorkTracker()
    tracker.close()
    message = FakeMessage(b"{}")

    callback = tracker.wrap(
        lambda _message: (_ for _ in ()).throw(AssertionError("must not dispatch")),
        on_rejected=subscriber._nack_message_during_shutdown,
    )
    callback(message)

    assert message.nacked is True
    assert message.acked is False


def test_embedded_webui_start_failure_is_reported(monkeypatch):
    def fail_start(**kwargs):
        kwargs["startup_errors"].append("bind failed")
        kwargs["startup_event"].set()

    monkeypatch.setattr(subscriber, "_run_web_ui", fail_start)
    with pytest.raises(RuntimeError, match="bind failed"):
        subscriber._start_web_ui_thread(
            force_dry_run=True,
            queue_path=__import__("pathlib").Path("runtime/queue.json"),
            work_tracker=subscriber.ActiveWorkTracker(),
            shutdown_event=__import__("threading").Event(),
        )


def test_invalid_shutdown_drain_value_uses_safe_default(monkeypatch):
    monkeypatch.setenv("SUBSCRIBER_SHUTDOWN_DRAIN_SECONDS", "nan")
    assert subscriber._positive_seconds_from_env("SUBSCRIBER_SHUTDOWN_DRAIN_SECONDS", 180.0) == 180.0


def test_parse_args_log_level_from_cli():
    args = subscriber.parse_args(["--log-level", "DEBUG"])
    assert args.log_level == "DEBUG"


def test_configure_logging_rejects_unknown_level():
    try:
        subscriber._configure_logging(None, level="NOPE")
    except ValueError as exc:
        assert "Unknown log level" in str(exc)
    else:  # pragma: no cover - defensive assertion
        raise AssertionError("unknown log level should be rejected")


def test_logging_does_not_change_existing_parent_permissions(tmp_path):
    if os.name == "nt":
        return
    tmp_path.chmod(0o755)

    subscriber._configure_logging(str(tmp_path / "subscriber.log"))
    try:
        assert tmp_path.stat().st_mode & 0o777 == 0o755
        assert (tmp_path / "subscriber.log").stat().st_mode & 0o777 == 0o600
    finally:
        for handler in logging.getLogger().handlers:
            handler.close()


def test_kst_daily_file_handler_rolls_over_on_kst_date(tmp_path):
    log_path = tmp_path / "subscriber.log"
    handler = subscriber._KSTDailyFileHandler(log_path)
    handler.current_date = datetime.date(2026, 6, 16)
    handler.setFormatter(logging.Formatter("%(message)s"))

    first_record = logging.LogRecord("test", logging.INFO, __file__, 1, "first", (), None)
    first_record.created = subscriber.KST.localize(datetime.datetime(2026, 6, 16, 23, 59)).timestamp()
    second_record = logging.LogRecord("test", logging.INFO, __file__, 1, "second", (), None)
    second_record.created = subscriber.KST.localize(datetime.datetime(2026, 6, 17, 0, 0)).timestamp()

    try:
        handler.emit(first_record)
        handler.emit(second_record)
    finally:
        handler.close()

    assert (tmp_path / "subscriber_2026-06-16.log").read_text(encoding="utf-8").strip() == "first"
    assert log_path.read_text(encoding="utf-8").strip() == "second"
    if os.name != "nt":
        assert (tmp_path / "subscriber_2026-06-16.log").stat().st_mode & 0o777 == 0o600
        assert log_path.stat().st_mode & 0o777 == 0o600



def test_kst_rollover_preserves_existing_archives_and_permissions(tmp_path):
    log_path = tmp_path / "subscriber.log"
    archive = tmp_path / "subscriber_2026-06-16.log"
    archive.write_text("historical\n", encoding="utf-8")
    (tmp_path / "subscriber_2026-06-16.1.log").write_text("earlier\n", encoding="utf-8")
    if os.name != "nt":
        archive.chmod(0o640)
    handler = subscriber._KSTDailyFileHandler(log_path)
    handler.current_date = datetime.date(2026, 6, 16)
    try:
        handler.stream.write("current\n")
        handler.doRollover(datetime.date(2026, 6, 17))
        handler.stream.write("active\n")
    finally:
        handler.close()

    assert archive.read_text(encoding="utf-8") == "historical\n"
    assert (tmp_path / "subscriber_2026-06-16.1.log").read_text(encoding="utf-8") == "earlier\n"
    rotated = tmp_path / "subscriber_2026-06-16.2.log"
    assert rotated.read_text(encoding="utf-8") == "current\n"
    assert log_path.read_text(encoding="utf-8") == "active\n"
    if os.name != "nt":
        assert archive.stat().st_mode & 0o777 == 0o640
        assert rotated.stat().st_mode & 0o777 == 0o600
        assert log_path.stat().st_mode & 0o777 == 0o600



def test_kst_rollover_link_failure_keeps_active_log_writable(tmp_path, monkeypatch):
    log_path = tmp_path / "subscriber.log"
    handler = subscriber._KSTDailyFileHandler(log_path)
    handler.current_date = datetime.date(2026, 6, 16)
    handler.setFormatter(logging.Formatter("%(message)s"))
    reported = []

    def fail_link(*args):
        raise OSError("hard links unavailable")

    monkeypatch.setattr(subscriber.os, "link", fail_link)
    monkeypatch.setattr(handler, "handleError", lambda record: reported.append(record.msg))
    record = logging.LogRecord("test", logging.INFO, __file__, 1, "after failure", (), None)
    record.created = subscriber.KST.localize(datetime.datetime(2026, 6, 17)).timestamp()
    try:
        handler.stream.write("before failure\n")
        with pytest.raises(OSError, match="hard links unavailable"):
            handler.doRollover(datetime.date(2026, 6, 17))
        assert handler.current_date == datetime.date(2026, 6, 16)
        assert handler.stream is not None and not handler.stream.closed
        handler.emit(record)
    finally:
        handler.close()

    assert reported == ["after failure"]
    assert log_path.read_text(encoding="utf-8") == "before failure\nafter failure\n"
    assert not (tmp_path / "subscriber_2026-06-16.log").exists()
    if os.name != "nt":
        assert log_path.stat().st_mode & 0o777 == 0o600


def test_kst_consecutive_rollovers_keep_each_day(tmp_path):
    log_path = tmp_path / "subscriber.log"
    handler = subscriber._KSTDailyFileHandler(log_path)
    handler.current_date = datetime.date(2026, 6, 16)
    try:
        for day, message in [(17, "first"), (18, "second")]:
            handler.stream.write(message + "\n")
            handler.doRollover(datetime.date(2026, 6, day))
        handler.stream.write("third\n")
    finally:
        handler.close()
    assert (tmp_path / "subscriber_2026-06-16.log").read_text() == "first\n"
    assert (tmp_path / "subscriber_2026-06-17.log").read_text() == "second\n"
    assert log_path.read_text() == "third\n"


def test_kst_rollover_after_restart_preserves_existing_archive(tmp_path):
    log_path = tmp_path / "subscriber.log"
    archive = tmp_path / "subscriber_2026-06-16.log"
    archive.write_text("old archive\n", encoding="utf-8")
    log_path.write_text("before restart\n", encoding="utf-8")
    timestamp = subscriber.KST.localize(datetime.datetime(2026, 6, 16, 23, 59)).timestamp()
    os.utime(log_path, (timestamp, timestamp))
    handler = subscriber._KSTDailyFileHandler(log_path)
    handler.setFormatter(logging.Formatter("%(message)s"))
    record = logging.LogRecord("test", logging.INFO, __file__, 1, "after restart", (), None)
    record.created = subscriber.KST.localize(datetime.datetime(2026, 6, 17)).timestamp()
    try:
        handler.emit(record)
    finally:
        handler.close()
    assert archive.read_text(encoding="utf-8") == "old archive\n"
    assert (tmp_path / "subscriber_2026-06-16.1.log").read_text(encoding="utf-8") == "before restart\n"
    assert log_path.read_text(encoding="utf-8") == "after restart\n"


def test_main_cancels_streaming_pull_on_sigint(monkeypatch):
    import sys
    import types

    cancelled = []
    result_timeouts = []
    restored_handlers = []
    stopped = []
    closed = []
    shutdown_order = []
    registered = {}

    class FakeDispatcher:
        dry_run = True
        trading_mode = "demo"
        stop_loss_watcher_config = subscriber.StopLossWatcherConfig(enabled=False)
        stop_loss_tracker = object()

        def __init__(self, **kwargs):
            self.kwargs = kwargs

    class FakeQueueWorker:
        def __init__(self, dispatcher, poll_seconds, work_tracker):
            self.dispatcher = dispatcher
            self.poll_seconds = poll_seconds

        def start(self):
            pass

        def request_stop(self):
            pass

        def stop(self):
            stopped.append(True)

    class FakeFuture:
        _StreamingPullFuture__manager = type("Manager", (), {"_closed": True})()

        def __init__(self):
            self.calls = 0

        def result(self, timeout=None):
            result_timeouts.append(timeout)
            self.calls += 1
            if self.calls == 1:
                registered[signal.SIGINT](signal.SIGINT, None)
                raise TimeoutError
            if self.calls == 2:
                shutdown_order.append("bounded-timeout")
                raise TimeoutError
            shutdown_order.append("streaming-complete")

        def cancel(self):
            cancelled.append(True)

    class FakeSubscriberClient:
        def __init__(self, credentials=None):
            self.credentials = credentials

        def subscription_path(self, project_id, subscription_id):
            return f"projects/{project_id}/subscriptions/{subscription_id}"

        def subscribe(self, subscription_path, callback, *, flow_control, await_callbacks_on_shutdown):
            assert flow_control.max_messages == 1
            assert await_callbacks_on_shutdown is True
            return FakeFuture()

        def close(self):
            shutdown_order.append("client-close")
            closed.append(True)

    def fake_getsignal(signum):
        return f"previous-{signum}"

    def fake_signal(signum, handler):
        if isinstance(handler, str):
            restored_handlers.append((signum, handler))
        else:
            registered[signum] = handler

    fake_pubsub = types.SimpleNamespace(
        SubscriberClient=FakeSubscriberClient,
        types=types.SimpleNamespace(
            FlowControl=lambda **kwargs: types.SimpleNamespace(**kwargs)
        ),
    )
    monkeypatch.setitem(sys.modules, "google.cloud.pubsub_v1", fake_pubsub)
    monkeypatch.setattr(subscriber, "TradeDispatcher", FakeDispatcher)
    monkeypatch.setattr(subscriber, "QueueWorker", FakeQueueWorker)
    monkeypatch.setattr(subscriber.signal, "getsignal", fake_getsignal)
    monkeypatch.setattr(subscriber.signal, "signal", fake_signal)

    subscriber.main([
        "--project-id",
        "project",
        "--subscription-id",
        "subscription",
        "--log-file",
        "",
        "--dry-run",
        "--disable-telegram-poller",
    ])

    assert result_timeouts == [1, 10, None]
    assert shutdown_order == ["bounded-timeout", "streaming-complete", "client-close"]
    assert len(cancelled) >= 2
    assert stopped == [True]
    assert closed == [True]
    assert restored_handlers == [
        (signal.SIGINT, f"previous-{signal.SIGINT}"),
        (signal.SIGTERM, f"previous-{signal.SIGTERM}"),
    ]


def test_main_shutdown_completes_when_streaming_pull_future_is_cancelled(monkeypatch):
    """concurrent.futures.CancelledError is BaseException (3.8+): the poll loop
    and the finally drain must both survive a cancelled pull future."""
    import sys
    import types
    from concurrent.futures import CancelledError

    stopped = []
    closed = []
    shutdown_order = []
    registered = {}

    class FakeDispatcher:
        dry_run = True
        trading_mode = "demo"
        stop_loss_watcher_config = subscriber.StopLossWatcherConfig(enabled=False)
        stop_loss_tracker = object()

        def __init__(self, **kwargs):
            self.kwargs = kwargs

    class FakeQueueWorker:
        def __init__(self, dispatcher, poll_seconds, work_tracker):
            pass

        def start(self):
            pass

        def request_stop(self):
            pass

        def stop(self):
            stopped.append(True)
            shutdown_order.append("queue-stop")

    class FakeFuture:
        _StreamingPullFuture__manager = type("Manager", (), {"_closed": True})()

        def __init__(self):
            self.calls = 0

        def result(self, timeout=None):
            self.calls += 1
            if self.calls == 1:
                # First poll tick: trigger the SIGINT handler, which cancels us.
                registered[signal.SIGINT](signal.SIGINT, None)
                raise CancelledError
            # Every subsequent wait on a cancelled future raises CancelledError.
            raise CancelledError

        def cancel(self):
            pass

    class FakeSubscriberClient:
        def __init__(self, credentials=None):
            pass

        def subscription_path(self, project_id, subscription_id):
            return f"projects/{project_id}/subscriptions/{subscription_id}"

        def subscribe(self, subscription_path, callback, *, flow_control, await_callbacks_on_shutdown):
            return FakeFuture()

        def close(self):
            closed.append(True)
            shutdown_order.append("client-close")

    fake_pubsub = types.SimpleNamespace(
        SubscriberClient=FakeSubscriberClient,
        types=types.SimpleNamespace(
            FlowControl=lambda **kwargs: types.SimpleNamespace(**kwargs)
        ),
    )
    monkeypatch.setitem(sys.modules, "google.cloud.pubsub_v1", fake_pubsub)
    monkeypatch.setattr(subscriber, "TradeDispatcher", FakeDispatcher)
    monkeypatch.setattr(subscriber, "QueueWorker", FakeQueueWorker)
    monkeypatch.setattr(subscriber.signal, "getsignal", lambda signum: f"previous-{signum}")
    monkeypatch.setattr(
        subscriber.signal,
        "signal",
        lambda signum, handler: registered.__setitem__(signum, handler)
        if not isinstance(handler, str)
        else None,
    )

    # The cancelled future must not abort main() or skip the drain sequence.
    subscriber.main([
        "--project-id", "project",
        "--subscription-id", "subscription",
        "--log-file", "",
        "--dry-run",
        "--disable-telegram-poller",
    ])

    assert "queue-stop" in shutdown_order
    assert "client-close" in shutdown_order
    assert stopped == [True]
    assert closed == [True]


def _live_multi_dispatcher(monkeypatch, tmp_path, *, dedupe=True, accounts=None):
    from trading.dispatch import TradeDispatcher

    accounts = accounts or [{
        "name": "test", "account_key": "vps:test:01", "enabled": True,
    }]
    monkeypatch.setattr(TradeDispatcher, "_load_runtime_config", staticmethod(
        lambda: {"multi_account_trading": {"enabled": True}}
    ))
    monkeypatch.setattr("trading.dispatch.ka.get_configured_accounts", lambda **kwargs: accounts)
    monkeypatch.setattr("trading.dispatch.is_market_open", lambda market: True)
    return TradeDispatcher(
        trading_mode="demo", queue_path=tmp_path / "queue.json",
        execution_ledger_path=tmp_path / "ledger.json", execution_dedupe=dedupe,
        strategy_config={"name": ""},
    )


def test_claim_failure_nacks_without_broker_submission(monkeypatch, tmp_path):
    dispatcher = _live_multi_dispatcher(monkeypatch, tmp_path)
    calls = []

    def fail_claim(*args, **kwargs):
        raise OSError("ledger unavailable")

    async def execute(*args, **kwargs):
        calls.append(True)

    monkeypatch.setattr(dispatcher.execution_ledger, "claim", fail_claim)
    monkeypatch.setattr(dispatcher, "_execute_legacy_trade", execute)
    message = FakeMessage(b'{"type":"BUY","ticker":"005930","market":"KR","price":82000}')
    subscriber._handle_message(message, dispatcher)
    assert message.nacked and not message.acked
    assert calls == []


def test_ambiguous_broker_failure_acknowledged_and_redelivery_suppressed(monkeypatch, tmp_path):
    dispatcher = _live_multi_dispatcher(monkeypatch, tmp_path)
    calls = []

    async def execute(*args, **kwargs):
        calls.append(True)
        raise TimeoutError("broker response lost")

    monkeypatch.setattr(dispatcher, "_execute_legacy_trade", execute)
    data = b'{"type":"BUY","ticker":"005930","market":"KR","price":82000}'
    first, retry = FakeMessage(data), FakeMessage(data)
    subscriber._handle_message(first, dispatcher)
    subscriber._handle_message(retry, dispatcher)
    assert first.acked and not first.nacked
    assert retry.acked and not retry.nacked
    assert len(calls) == 1


def test_persisted_in_progress_claim_suppresses_redelivery(monkeypatch, tmp_path):
    from trading.execution_ledger import ExecutionLedger, execution_identities
    from trading.schema import parse_signal_bytes

    dispatcher = _live_multi_dispatcher(monkeypatch, tmp_path)
    data = b'{"type":"BUY","ticker":"005930","market":"KR","price":82000}'
    identity, aliases = execution_identities(parse_signal_bytes(data).raw, "vps:test:01")
    assert ExecutionLedger(tmp_path / "ledger.json").claim(identity, aliases=aliases) == (True, None)
    calls = []

    async def execute(*args, **kwargs):
        calls.append(True)

    monkeypatch.setattr(dispatcher, "_execute_legacy_trade", execute)
    message = FakeMessage(data)
    subscriber._handle_message(message, dispatcher)
    assert message.acked and not message.nacked
    assert calls == []


@pytest.mark.parametrize("dedupe,expect_nack", [(True, False), (False, False)])
def test_later_claim_failure_respects_prior_submission(monkeypatch, tmp_path, dedupe, expect_nack):
    from trading.dispatch import DispatchResult

    accounts = [
        {"name": "a", "account_key": "vps:a:01"},
        {"name": "b", "account_key": "vps:b:01"},
    ]
    dispatcher = _live_multi_dispatcher(monkeypatch, tmp_path, dedupe=dedupe, accounts=accounts)
    claim = dispatcher.execution_ledger.claim
    calls = []

    def fail_second(identity, **kwargs):
        if calls:
            raise OSError("ledger unavailable")
        return claim(identity, **kwargs)

    async def execute(signal, *, account=None):
        calls.append(account["name"])
        return DispatchResult("executed", "ok", signal.signal_type, signal.market)

    monkeypatch.setattr(dispatcher.execution_ledger, "claim", fail_second)
    monkeypatch.setattr(dispatcher, "_execute_legacy_trade", execute)
    message = FakeMessage(b'{"type":"BUY","ticker":"005930","market":"KR","price":82000}')
    subscriber._handle_message(message, dispatcher)
    assert calls == ["a"]
    assert message.nacked is expect_nack
    assert message.acked is (not expect_nack)


def test_receipt_infrastructure_failure_nacks_before_dispatch():
    class BrokenGate:
        def evaluate_received(self, *args, **kwargs):
            raise OSError("safety service unavailable")

    dispatcher = FakeDispatcher()
    message = FakeMessage(b'{"type":"BUY","ticker":"005930","market":"KR","price":82000}')
    subscriber._handle_message(message, dispatcher, safety_gate=BrokenGate())
    assert message.nacked and not message.acked
    assert dispatcher.signals == []


def test_execution_safety_failure_nacks_and_releases_claim(monkeypatch, tmp_path):
    dispatcher = _live_multi_dispatcher(monkeypatch, tmp_path)
    calls = []

    def fail_safety(*args, **kwargs):
        raise OSError("quote service unavailable")

    async def execute(*args, **kwargs):
        calls.append(True)

    monkeypatch.setattr(dispatcher.signal_gate, "evaluate_execution", fail_safety)
    monkeypatch.setattr(dispatcher, "_execute_legacy_trade", execute)
    message = FakeMessage(b'{"type":"BUY","ticker":"005930","market":"KR","price":82000}')
    subscriber._handle_message(message, dispatcher)
    assert message.nacked and not message.acked
    assert calls == []
    from trading.execution_ledger import execution_identities
    from trading.schema import parse_signal_bytes
    identity, aliases = execution_identities(parse_signal_bytes(message.data).raw, "vps:test:01")
    assert dispatcher.execution_ledger.claim(identity, aliases=aliases) == (True, None)


@pytest.mark.parametrize("failure", ["busy", "off_hours", "strategy"])
def test_presubmission_failure_releases_claim_and_nacks(monkeypatch, tmp_path, failure):
    from trading.dispatch import BrokerWorkflowBusyError
    from trading.execution_ledger import execution_identities
    from trading.schema import parse_signal_bytes

    dispatcher = _live_multi_dispatcher(monkeypatch, tmp_path)
    data = b'{"type":"BUY","ticker":"005930","market":"KR","price":82000}'
    calls = []

    async def execute(*args, **kwargs):
        calls.append(True)

    def fail():
        raise OSError("pre-submission infrastructure unavailable")

    if failure == "busy":
        async def busy(*args, **kwargs):
            raise BrokerWorkflowBusyError("workflow lock timed out")
        monkeypatch.setattr(dispatcher, "_dispatch_serialized", busy)
    elif failure == "off_hours":
        dispatcher.trading_mode = "real"
        market_checks = iter([True, False])
        monkeypatch.setattr("trading.dispatch.is_market_open", lambda market: next(market_checks))
        # The outer multi-account check succeeds; the inner check fails after claim.
        checks = iter([True, None])
        def off_hours(market):
            return True if next(checks) else fail()
        monkeypatch.setattr("trading.dispatch.is_off_hours_order_available", off_hours)
    else:
        original = dispatcher._resolve_strategy
        checks = iter([False, True])
        def strategy(signal):
            return fail() if next(checks) else original(signal)
        monkeypatch.setattr(dispatcher, "_resolve_strategy", strategy)

    monkeypatch.setattr(dispatcher, "_execute_legacy_trade", execute)
    message = FakeMessage(data)
    subscriber._handle_message(message, dispatcher)
    assert message.nacked and not message.acked
    assert calls == []
    identity, aliases = execution_identities(parse_signal_bytes(data).raw, "vps:test:01")
    assert dispatcher.execution_ledger.claim(identity, aliases=aliases) == (True, None)


@pytest.mark.parametrize("lock_kind", ["in_process", "cross_process"])
def test_workflow_lock_timeout_nacks_before_any_claim(monkeypatch, tmp_path, lock_kind):
    from trading import dispatch as dispatch_module

    dispatcher = _live_multi_dispatcher(monkeypatch, tmp_path)
    claims = []
    monkeypatch.setattr(dispatcher.execution_ledger, "claim", lambda *a, **kw: claims.append(True))
    monkeypatch.setattr(dispatch_module, "BROKER_WORKFLOW_LOCK_TIMEOUT_SECONDS", 0)
    if lock_kind == "in_process":
        class BusyLock:
            def acquire(self, **kwargs):
                return False
        monkeypatch.setattr(dispatch_module, "_BROKER_EXECUTION_LOCK", BusyLock())
    else:
        class BusyFileLock:
            def __init__(self, *args, **kwargs):
                pass
            def __enter__(self):
                raise TimeoutError("busy")
        monkeypatch.setattr(dispatch_module, "FileLock", BusyFileLock)
    message = FakeMessage(b'{"type":"BUY","ticker":"005930","market":"KR","price":82000}')
    subscriber._handle_message(message, dispatcher)
    assert message.nacked and not message.acked
    assert claims == []



def test_uncertain_queue_admission_is_acknowledged(monkeypatch, tmp_path):
    dispatcher = _live_multi_dispatcher(monkeypatch, tmp_path)
    monkeypatch.setattr("trading.dispatch.is_market_open", lambda market: False)
    enqueue = dispatcher.queue.enqueue

    def save_then_fail(*args, **kwargs):
        enqueue(*args, **kwargs)
        raise OSError("queue durability confirmation failed")

    monkeypatch.setattr(dispatcher.queue, "enqueue", save_then_fail)
    message = FakeMessage(b'{"type":"BUY","ticker":"005930","market":"KR","price":82000}')
    subscriber._handle_message(message, dispatcher)
    assert message.acked and not message.nacked
    assert dispatcher.queue.pending_count() == 1
