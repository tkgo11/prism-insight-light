"""Offline regression tests for Pub/Sub failure isolation in ``subscriber.main``.

A streaming-pull authorization failure used to escape ``main()`` and kill the
whole runtime, including the stop-loss watcher that protects open positions.
These tests pin the recovery state machine without touching GCP or a broker.
"""

import logging
import signal
import sys
import types

import pytest

import subscriber


class PermissionDenied(Exception):
    """Stand-in for ``google.api_core.exceptions.PermissionDenied``."""


class ServiceUnavailable(Exception):
    """Stand-in for ``google.api_core.exceptions.ServiceUnavailable``."""


class UnmappedFailure(Exception):
    """An exception class outside the classified Google API names."""


class FakeFuture:
    """Streaming-pull future driven by a script of steps.

    Each step is either an exception instance to raise or a callable that runs
    with the future (and may raise).
    """

    def __init__(self, name, script):
        self.name = name
        self.script = list(script)
        self.calls = []
        self._StreamingPullFuture__manager = types.SimpleNamespace(_closed=False)

    def result(self, timeout=None):
        self.calls.append(timeout)
        if self.script:
            step = self.script.pop(0)
        else:
            step = TimeoutError
        if isinstance(step, BaseException):
            raise step
        if isinstance(step, type) and issubclass(step, BaseException):
            raise step()
        return step(self)

    def cancel(self):
        self._StreamingPullFuture__manager._closed = True


class Harness:
    def __init__(self, monkeypatch, futures, readiness, env=None, web_ui=False, extra_argv=()):
        self.events = []
        self.handlers = {}
        self.futures = list(futures)
        self.subscribe_paths = []
        self.future_instances = []
        self.readiness_calls = []
        self.readiness = readiness
        self.closed = 0
        self.env = dict(env or {})
        self.web_ui = web_ui
        self.extra_argv = list(extra_argv)

        harness = self

        class FakeDispatcher:
            dry_run = True
            trading_mode = "demo"
            stop_loss_watcher_config = subscriber.StopLossWatcherConfig(enabled=False)
            stop_loss_tracker = object()

            def __init__(self, **kwargs):
                self.kwargs = kwargs

        class FakeWorker:
            def __init__(self, *args, **kwargs):
                self.kind = type(self).kind

            def start(self):
                harness.events.append(f"{self.kind}-start")

            def request_stop(self):
                harness.events.append(f"{self.kind}-request-stop")

            def stop(self):
                harness.events.append(f"{self.kind}-stop")

        class FakeQueueWorker(FakeWorker):
            kind = "queue"

        class FakeStopLossWatcher(FakeWorker):
            kind = "stop-loss"

        class FakeTelegramWorker(FakeWorker):
            kind = "telegram"

        class FakeSubscriberClient:
            def __init__(self, credentials=None):
                self.credentials = credentials

            def subscription_path(self, project_id, subscription_id):
                return f"projects/{project_id}/subscriptions/{subscription_id}"

            def subscribe(
                self,
                subscription_path,
                callback,
                *,
                flow_control,
                await_callbacks_on_shutdown,
            ):
                harness.subscribe_paths.append(subscription_path)
                harness.events.append("subscribe")
                assert await_callbacks_on_shutdown is True
                if harness.futures:
                    future = harness.futures.pop(0)
                else:
                    future = FakeFuture("empty", [TimeoutError])
                harness.future_instances.append(future)
                return future

            def close(self):
                harness.closed += 1
                harness.events.append("client-close")

        fake_pubsub = types.SimpleNamespace(
            SubscriberClient=FakeSubscriberClient,
            types=types.SimpleNamespace(
                FlowControl=lambda **kwargs: types.SimpleNamespace(**kwargs)
            ),
        )
        monkeypatch.setitem(sys.modules, "google.cloud.pubsub_v1", fake_pubsub)
        monkeypatch.setattr(subscriber, "TradeDispatcher", FakeDispatcher)
        monkeypatch.setattr(subscriber, "QueueWorker", FakeQueueWorker)
        monkeypatch.setattr(subscriber, "StopLossWatcher", FakeStopLossWatcher)
        monkeypatch.setattr(subscriber, "TelegramSignalWorker", FakeTelegramWorker)
        monkeypatch.setattr(
            subscriber,
            "_start_web_ui_thread",
            lambda **kwargs: (
                harness.events.append("webui-start")
                or types.SimpleNamespace(
                    name="web-ui",
                    join=lambda timeout=None: None,
                    is_alive=lambda: False,
                )
            ),
        )

        def fake_check_readiness(*args, **kwargs):
            harness.readiness_calls.append((args, kwargs))
            return harness.readiness(len(harness.readiness_calls))

        monkeypatch.setattr(subscriber, "check_pubsub_readiness", fake_check_readiness)
        monkeypatch.setattr(subscriber.signal, "getsignal", lambda signum: f"previous-{signum}")
        monkeypatch.setattr(
            subscriber.signal,
            "signal",
            lambda signum, handler: harness.handlers.__setitem__(signum, handler)
            if not isinstance(handler, str)
            else None,
        )

        for name, value in self.env.items():
            monkeypatch.setenv(name, value)

    def request_stop(self, signum=signal.SIGTERM):
        handler = self.handlers[signum]
        handler(signum, None)

    def run(self):
        argv = [
            "--project-id",
            "project",
            "--subscription-id",
            "subscription",
            "--log-file",
            "",
            "--dry-run",
        ]
        if self.web_ui:
            argv.append("--web-ui")
        argv.extend(self.extra_argv)
        subscriber.main(argv)


def _readiness(*statuses):
    def resolve(index):
        status = statuses[min(index - 1, len(statuses) - 1)]
        return types.SimpleNamespace(
            status=status,
            message=f"readiness status {status}",
            diagnostics=(),
        )

    return resolve


@pytest.fixture(autouse=True)
def _fast_intervals(monkeypatch):
    monkeypatch.setenv("PUBSUB_DEGRADED_RECHECK_SECONDS", "0.01")
    monkeypatch.setenv("PUBSUB_RETRY_INITIAL_SECONDS", "0.01")
    monkeypatch.setenv("PUBSUB_RETRY_MAX_SECONDS", "0.01")
    monkeypatch.setenv("PUBSUB_RETRY_JITTER_SECONDS", "0.01")
    monkeypatch.setenv("PUBSUB_READINESS_TIMEOUT_SECONDS", "0.01")


def test_authorization_failure_enters_degraded_mode_without_crashing(monkeypatch, capfd):
    harness = Harness(
        monkeypatch,
        futures=[
            FakeFuture(
                "denied",
                [
                    PermissionDenied("403 Received http2 header with status: 403"),
                    PermissionDenied("403 Received http2 header with status: 403"),
                ],
            )
        ],
        readiness=_readiness("denied"),
    )
    # The readiness probe is the only place the degraded loop can notice a stop.
    original_check = subscriber.check_pubsub_readiness

    def check(*args, **kwargs):
        harness.request_stop()
        return original_check(*args, **kwargs)

    monkeypatch.setattr(subscriber, "check_pubsub_readiness", check)

    harness.run()  # must not raise
    captured = capfd.readouterr()
    log_text = captured.err + captured.out

    assert len(harness.subscribe_paths) == 1
    assert harness.closed >= 1
    assert harness.events.index("queue-start") < harness.events.index("subscribe")
    assert harness.events.index("stop-loss-start") < harness.events.index("subscribe")
    assert harness.events.index("telegram-start") < harness.events.index("subscribe")
    assert "queue-stop" in harness.events
    assert "stop-loss-stop" in harness.events
    assert "telegram-stop" in harness.events
    # Degraded mode releases the client before shutdown; the final shutdown
    # still stops every worker.
    assert harness.events.index("client-close") < harness.events.index("queue-stop")

    error_lines = [line for line in log_text.splitlines() if " - ERROR - " in line]
    assert len(error_lines) == 1
    message = error_lines[0]
    assert "pubsub.subscriptions.consume" in message
    assert "roles/pubsub.subscriber" in message
    assert "projects/project/subscriptions/subscription" in message


def test_transient_error_reconnects_once(monkeypatch):
    def stop_then_timeout(future):
        harness.request_stop()
        raise TimeoutError

    first = FakeFuture(
        "transient",
        [
            ServiceUnavailable("transport closed"),
            ServiceUnavailable("transport closed"),
        ],
    )
    second = FakeFuture("recovered", [stop_then_timeout])
    harness = Harness(
        monkeypatch,
        futures=[first, second],
        readiness=_readiness("ready"),
    )

    harness.run()

    assert len(harness.subscribe_paths) == 2
    # The failed pull is drained before the replacement pull is attached.
    assert first.calls[0] == 1
    assert first._StreamingPullFuture__manager._closed
    assert harness.events.count("subscribe") == 2
    assert harness.events.index("subscribe") < harness.events.index("queue-stop")
    assert harness.readiness_calls == []  # transient failures never probe readiness
    assert harness.closed >= 2


def test_degraded_recheck_reattaches_when_readiness_becomes_ready(monkeypatch, capfd):
    def stop_then_timeout(future):
        harness.request_stop()
        raise TimeoutError

    first = FakeFuture("denied", [PermissionDenied("403"), PermissionDenied("403")])
    second = FakeFuture("recovered", [stop_then_timeout])
    harness = Harness(
        monkeypatch,
        futures=[first, second],
        readiness=_readiness("denied", "ready"),
    )

    harness.run()
    captured = capfd.readouterr()
    log_text = captured.err + captured.out

    assert len(harness.readiness_calls) >= 2
    assert len(harness.subscribe_paths) == 2
    assert "readiness reports ready" in log_text
    readiness_lines = [line for line in log_text.splitlines() if "Pub/Sub readiness" in line]
    assert len(readiness_lines) == 2  # one warning per state change


def test_stop_while_degraded_exits_without_readiness_probe(monkeypatch):
    def stop_then_deny(future):
        harness.request_stop()
        raise PermissionDenied("403")

    harness = Harness(
        monkeypatch,
        futures=[FakeFuture("denied", [stop_then_deny])],
        readiness=_readiness("denied"),
        env={"PUBSUB_DEGRADED_RECHECK_SECONDS": "0"},
    )

    harness.run()

    assert harness.readiness_calls == []
    assert len(harness.subscribe_paths) == 1
    assert "queue-stop" in harness.events
    assert "client-close" in harness.events


def test_unmapped_failure_is_treated_as_transient(monkeypatch):
    first = FakeFuture("unknown", [UnmappedFailure("boom"), UnmappedFailure("boom")])

    def stop_then_timeout(future):
        harness.request_stop()
        raise TimeoutError

    second = FakeFuture("recovered", [stop_then_timeout])
    harness = Harness(monkeypatch, futures=[first, second], readiness=_readiness("ready"))

    harness.run()

    assert len(harness.subscribe_paths) == 2


def test_exceptional_future_waits_for_manager_shutdown_before_reconnecting(monkeypatch):
    first = FakeFuture("callback failure", [UnmappedFailure("ack failed")])
    manager = first._StreamingPullFuture__manager

    def failed_result(timeout=None):
        raise UnmappedFailure("ack failed")

    first.result = failed_result
    events = []

    def cancel():
        events.append("cancel")

    first.cancel = cancel

    def stop_then_timeout(future):
        harness.request_stop()
        raise TimeoutError

    second = FakeFuture("recovered", [stop_then_timeout])
    harness = Harness(monkeypatch, futures=[first, second], readiness=_readiness("ready"))
    original_wait = subscriber.threading.Event.wait

    def wait(event, timeout=None):
        if timeout == 1.0 and not manager._closed:
            assert events == ["cancel"]
            assert len(harness.subscribe_paths) == 1
            assert harness.closed == 0
            manager._closed = True
        return original_wait(event, 0)

    monkeypatch.setattr(subscriber.threading.Event, "wait", wait)
    harness.run()
    assert len(harness.subscribe_paths) == 2
    assert events == ["cancel"]
    assert harness.events.index("client-close") < len(harness.events) - 1


def test_synchronous_subscribe_failure_waits_and_stop_interrupts(monkeypatch):
    harness = Harness(monkeypatch, futures=[], readiness=_readiness("ready"),
                      env={"PUBSUB_RETRY_INITIAL_SECONDS": "5", "PUBSUB_RETRY_MAX_SECONDS": "5",
                           "PUBSUB_RETRY_JITTER_SECONDS": "0"})
    client = sys.modules["google.cloud.pubsub_v1"].SubscriberClient
    monkeypatch.setattr(subscriber.random, "uniform", lambda low, high: 0)
    attempts = []

    def fail(*args, **kwargs):
        attempts.append(1)
        raise ServiceUnavailable("setup failed")

    monkeypatch.setattr(client, "subscribe", fail)
    original_wait = subscriber.threading.Event.wait
    delays = []

    def wait(event, timeout=None):
        if timeout == 5:
            delays.append(timeout)
            harness.request_stop()
        return original_wait(event, 0)

    monkeypatch.setattr(subscriber.threading.Event, "wait", wait)
    harness.run()
    assert attempts == [1]
    assert delays == [5]


def test_credentials_failure_is_degraded_not_retried(monkeypatch, capfd):
    harness = Harness(
        monkeypatch,
        futures=[],
        readiness=_readiness("denied"),
        extra_argv=["--credentials-path", "/nonexistent/pubsub-key.json"],
    )
    original_check = subscriber.check_pubsub_readiness

    def check(*args, **kwargs):
        harness.request_stop()
        return original_check(*args, **kwargs)

    monkeypatch.setattr(subscriber, "check_pubsub_readiness", check)

    harness.run()
    captured = capfd.readouterr()
    log_text = captured.err + captured.out

    assert harness.subscribe_paths == []
    assert "PubSubConfigurationError" in log_text
    assert "ERROR" in log_text
    assert harness.events == ["queue-start", "stop-loss-start", "telegram-start",
                              "telegram-request-stop", "queue-request-stop",
                              "stop-loss-request-stop", "telegram-stop", "queue-stop",
                              "stop-loss-stop"]


@pytest.mark.parametrize(
    "exception_name,expected",
    [
        ("PermissionDenied", "authorization"),
        ("Unauthenticated", "authorization"),
        ("Forbidden", "authorization"),
        ("InvalidArgument", "authorization"),
        ("FailedPrecondition", "authorization"),
        ("NotFound", "authorization"),
        ("DeadlineExceeded", "transient"),
        ("ServiceUnavailable", "transient"),
        ("Aborted", "transient"),
        ("InternalServerError", "transient"),
        ("ResourceExhausted", "transient"),
        ("Unknown", "transient"),
    ],
)
def test_pubsub_error_classification(exception_name, expected):
    exception_type = type(exception_name, (Exception,), {})
    assert subscriber._pubsub_error_kind(exception_type("raised")) == expected


def test_inherited_google_error_names_are_classified():
    base = type("GoogleAPICallError", (Exception,), {})
    denied = type("PermissionDenied", (base,), {})

    assert subscriber._pubsub_error_kind(denied("403")) == "authorization"


def test_backoff_stays_within_bounds(monkeypatch):
    monkeypatch.setattr(subscriber.random, "uniform", lambda low, high: high)

    delays = [
        subscriber._pubsub_backoff_seconds(
            attempt,
            initial_seconds=1.0,
            maximum_seconds=8.0,
            multiplier=2.0,
            jitter_seconds=0.5,
        )
        for attempt in range(8)
    ]

    assert delays[0] == 1.5
    assert delays[3] == 8.5
    assert all(delay <= 8.5 for delay in delays)
    assert max(delays) >= 8.0


def test_nonnegative_seconds_accepts_disable_value(monkeypatch):
    monkeypatch.setenv("PUBSUB_DEGRADED_RECHECK_SECONDS", "0")
    assert subscriber._nonnegative_seconds_from_env("PUBSUB_DEGRADED_RECHECK_SECONDS", 300.0) == 0.0

    monkeypatch.setenv("PUBSUB_DEGRADED_RECHECK_SECONDS", "-5")
    assert subscriber._nonnegative_seconds_from_env("PUBSUB_DEGRADED_RECHECK_SECONDS", 300.0) == 300.0

    monkeypatch.delenv("PUBSUB_DEGRADED_RECHECK_SECONDS")
    assert subscriber._nonnegative_seconds_from_env("PUBSUB_DEGRADED_RECHECK_SECONDS", 300.0) == 300.0
