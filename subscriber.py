#!/usr/bin/env python3
"""Standalone GCP Pub/Sub subscriber for KR/US KIS trading signals."""

from __future__ import annotations

import argparse
import asyncio
import datetime
import json
import logging
import logging.handlers
import math
import os
import random
import signal
import subprocess
import threading
import time
from concurrent.futures import CancelledError, TimeoutError
from pathlib import Path

from dotenv import load_dotenv

ROOT = Path(__file__).parent
load_dotenv(ROOT / ".env")

from trading.config_paths import DEFAULT_TELEGRAM_SEEN_POSTS_PATH, runtime_file_path  # noqa: E402 - config env must load first
from trading.dispatch import PreSubmissionError, TradeDispatcher  # noqa: E402 - config env must load first
from trading.market_hours import KST  # noqa: E402 - config env must load first
from trading.off_hours_queue import QueueCapacityError, default_queue_path  # noqa: E402
from trading.schema import SignalValidationError, parse_signal_bytes  # noqa: E402
from trading.telegram_fetch import DEFAULT_TELEGRAM_CHANNEL_URL  # noqa: E402
from trading.signal_safety import (  # noqa: E402 - config env must load first
    REASON_MALFORMED_PAYLOAD,
    SignalSafetyGate,
)
from trading.stop_loss_watcher import StopLossWatcher, StopLossWatcherConfig  # noqa: E402
from pubsub_readiness import check_pubsub_readiness  # noqa: E402 - shared readiness helper

LOGGER = logging.getLogger("subscriber")


def _positive_poll_seconds(value: str) -> int:
    seconds = int(value)
    if seconds <= 0:
        raise argparse.ArgumentTypeError("queue poll seconds must be greater than zero")
    return seconds


def _positive_message_count(value: str) -> int:
    count = int(value)
    if count <= 0:
        raise argparse.ArgumentTypeError(
            "max in-flight messages must be greater than zero"
        )
    return count


def _positive_seconds_from_env(name: str, default: float) -> float:
    raw_value = os.environ.get(name)
    if raw_value in (None, ""):
        return default
    try:
        seconds = float(raw_value)
    except (TypeError, ValueError):
        LOGGER.warning("Ignoring invalid %s=%r; using %s seconds", name, raw_value, default)
        return default
    if not math.isfinite(seconds) or seconds <= 0:
        LOGGER.warning("Ignoring invalid %s=%r; using %s seconds", name, raw_value, default)
        return default
    return seconds


def _positive_int_from_env(name: str, default: int) -> int:
    raw_value = os.environ.get(name)
    if raw_value in (None, ""):
        return default
    try:
        count = int(raw_value)
    except (TypeError, ValueError):
        LOGGER.warning("Ignoring invalid %s=%r; using %s", name, raw_value, default)
        return default
    if count <= 0:
        LOGGER.warning("Ignoring non-positive %s=%r; using %s", name, raw_value, default)
        return default
    return count
class PubSubConfigurationError(RuntimeError):
    """Permanent Pub/Sub client configuration failure (credentials, project, client init)."""


_PUBSUB_AUTH_ERROR_NAMES = frozenset(
    {
        "PubSubConfigurationError",
        "PermissionDenied",
        "Unauthenticated",
        "Forbidden",
        "InvalidArgument",
        "FailedPrecondition",
        "NotFound",
    }
)
_PUBSUB_TRANSIENT_ERROR_NAMES = frozenset(
    {
        "DeadlineExceeded",
        "ServiceUnavailable",
        "Aborted",
        "InternalServerError",
        "ResourceExhausted",
        "Unknown",
    }
)


def _pubsub_error_kind(exc: BaseException) -> str:
    """Classify a Pub/Sub failure as an authorization/configuration or transient error."""

    names = {cls.__name__ for cls in type(exc).__mro__}
    if names & _PUBSUB_AUTH_ERROR_NAMES:
        return "authorization"
    if names & _PUBSUB_TRANSIENT_ERROR_NAMES:
        return "transient"
    return "transient"


def _nonnegative_seconds_from_env(name: str, default: float) -> float:
    """Read a duration that accepts zero as an explicit "disabled" value."""

    raw_value = os.environ.get(name)
    if raw_value in (None, ""):
        return default
    try:
        seconds = float(raw_value)
    except (TypeError, ValueError):
        LOGGER.warning("Ignoring invalid %s=%r; using %s seconds", name, raw_value, default)
        return default
    if not math.isfinite(seconds) or seconds < 0:
        LOGGER.warning("Ignoring invalid %s=%r; using %s seconds", name, raw_value, default)
        return default
    return seconds


def _pubsub_backoff_seconds(
    attempt: int,
    *,
    initial_seconds: float,
    maximum_seconds: float,
    multiplier: float,
    jitter_seconds: float,
) -> float:
    """Return a bounded exponential backoff delay with additive jitter."""

    exponent = min(max(attempt, 0), 32)
    base = initial_seconds * (multiplier**exponent)
    capped = min(base, maximum_seconds)
    jitter = random.uniform(0.0, max(jitter_seconds, 0.0))
    return min(capped + jitter, maximum_seconds + jitter_seconds)


def _pubsub_authorization_error_message(
    project_id: str,
    subscription_id: str,
    credentials_path: str | None,
    exc: BaseException,
) -> str:
    """Build one actionable message for a non-retryable Pub/Sub failure."""

    subscription_path = f"projects/{project_id}/subscriptions/{subscription_id}"
    credentials_label = credentials_path or "$GOOGLE_APPLICATION_CREDENTIALS"
    return (
        f"Pub/Sub authorization failed for {subscription_path} "
        f"({type(exc).__name__}: {exc}). Signal ingestion is paused in degraded mode "
        "while the stop-loss watcher, order queue and Telegram poller stay running. "
        f"Grant the service account behind {credentials_label} the "
        "pubsub.subscriptions.consume permission on that subscription "
        "(roles/pubsub.subscriber, or roles/pubsub.editor and above), and confirm "
        "GCP_PROJECT_ID, GCP_PUBSUB_SUBSCRIPTION_ID and the credentials file all point "
        "at the same project. Permission is re-checked automatically."
    )


def _pull_manager_finished(future) -> bool:
    """Check actual Pub/Sub manager teardown, even if the future failed early.

    StreamingPullFuture can be completed by a callback exception before its
    manager closes. The client exposes no public shutdown-completion signal
    for that case; its manager's _closed flag is set after helper threads and
    callbacks have stopped (unlike is_active, which only describes the stream).
    """
    manager = getattr(future, "_StreamingPullFuture__manager", None)
    return manager is not None and getattr(manager, "_closed", False)


RAW_PUBSUB_LOGGER = logging.getLogger("subscriber.raw_pubsub")


class ActiveWorkTracker:
    """Track broker work so shutdown does not abandon an accepted order."""

    def __init__(self) -> None:
        self._condition = threading.Condition()
        self._active = 0
        self._closing = False

    @property
    def active_count(self) -> int:
        with self._condition:
            return self._active

    def begin(self) -> bool:
        with self._condition:
            if self._closing:
                return False
            self._active += 1
            return True

    def end(self) -> None:
        with self._condition:
            self._active -= 1
            self._condition.notify_all()

    def close(self) -> None:
        with self._condition:
            self._closing = True
            self._condition.notify_all()

    def wrap(self, callback, *, on_rejected=None):
        def tracked_callback(message):
            if not self.begin():
                if on_rejected is not None:
                    on_rejected(message)
                return None
            try:
                return callback(message)
            finally:
                self.end()

        return tracked_callback

    def wait_for_idle(self, timeout: float | None) -> bool:
        deadline = None if timeout is None else time.monotonic() + timeout
        with self._condition:
            while self._active:
                if deadline is None:
                    self._condition.wait()
                    continue
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return False
                self._condition.wait(timeout=remaining)
        return True


class _KSTFormatter(logging.Formatter):
    """Formatter that renders record times in Korea time, not server time."""

    def formatTime(self, record: logging.LogRecord, datefmt: str | None = None) -> str:  # noqa: N802 - logging API
        record_time = datetime.datetime.fromtimestamp(record.created, tz=KST)
        if datefmt:
            return record_time.strftime(datefmt)
        return f"{record_time.strftime('%Y-%m-%d %H:%M:%S')},{int(record.msecs):03d}"


class _KSTDailyFileHandler(logging.handlers.BaseRotatingHandler):
    """File handler that starts a fresh log file at each KST calendar day."""

    def __init__(self, filename: Path, *, encoding: str = "utf-8"):
        super().__init__(filename, mode="a", encoding=encoding, delay=False)
        if os.name != "nt":
            os.chmod(self.baseFilename, 0o600)
        self.current_date = self._initial_log_date()

    @staticmethod
    def _date_from_timestamp(timestamp: float) -> datetime.date:
        return datetime.datetime.fromtimestamp(timestamp, tz=KST).date()

    def _initial_log_date(self) -> datetime.date:
        log_path = Path(self.baseFilename)
        if log_path.exists():
            return self._date_from_timestamp(log_path.stat().st_mtime)
        return datetime.datetime.now(tz=KST).date()

    def shouldRollover(self, record: logging.LogRecord) -> bool:  # noqa: N802 - logging API
        return self._date_from_timestamp(record.created) > self.current_date

    def doRollover(self, new_date: datetime.date | None = None) -> None:
        if self.stream:
            self.stream.close()
            self.stream = None

        try:
            log_path = Path(self.baseFilename)
            rotated_stem = f"{log_path.stem}_{self.current_date.isoformat()}"
            if log_path.exists():
                # Reserve the destination without replacing an existing archive.
                suffix = 0
                while True:
                    collision_suffix = f".{suffix}" if suffix else ""
                    rotated_path = log_path.with_name(
                        f"{rotated_stem}{collision_suffix}{log_path.suffix}"
                    )
                    try:
                        os.link(log_path, rotated_path)
                        break
                    except FileExistsError:
                        suffix += 1
                os.unlink(log_path)
                if os.name != "nt":
                    os.chmod(rotated_path, 0o600)

            self.current_date = new_date or datetime.datetime.now(tz=KST).date()
        finally:
            if not self.delay:
                self.stream = self._open()
                if os.name != "nt":
                    os.chmod(self.baseFilename, 0o600)

    def emit(self, record: logging.LogRecord) -> None:
        try:
            if self.shouldRollover(record):
                try:
                    self.doRollover(self._date_from_timestamp(record.created))
                except Exception:
                    # Report the failure, but retain this record in the active log.
                    self.handleError(record)
            logging.FileHandler.emit(self, record)
        except Exception:
            self.handleError(record)


def _ensure_log_directory(path: Path) -> None:
    """Create a private leaf directory without changing an existing parent."""

    try:
        path.mkdir(parents=True, exist_ok=False)
    except FileExistsError:
        if not path.is_dir():
            raise
        return
    if os.name != "nt":
        os.chmod(path, 0o700)


def _parse_log_level(level: str) -> int:
    resolved = logging.getLevelName(level.upper())
    if not isinstance(resolved, int):
        raise ValueError(f"Unknown log level: {level}")
    return resolved


def _short_commit_hash() -> str:
    """Return the current deployment commit as a seven-character hash."""

    for name in (
        "PRISM_COMMIT_SHA",
        "GITHUB_SHA",
        "GIT_COMMIT",
        "COMMIT_SHA",
        "SOURCE_VERSION",
    ):
        value = os.environ.get(name, "").strip()
        if value:
            return value[:7]

    try:
        result = subprocess.run(
            ["git", "rev-parse", "--short=7", "HEAD"],
            cwd=ROOT,
            capture_output=True,
            check=False,
            text=True,
            timeout=2,
        )
    except (OSError, subprocess.SubprocessError):
        return "unknown"

    value = result.stdout.strip()
    return value[:7] if result.returncode == 0 and value else "unknown"


def _configure_logging(log_file: str | None, *, level: str = "INFO") -> None:
    handlers: list[logging.Handler] = [logging.StreamHandler()]
    if log_file:
        log_path = Path(log_file)
        _ensure_log_directory(log_path.parent)
        handlers.append(_KSTDailyFileHandler(log_path, encoding="utf-8"))

    commit_hash = _short_commit_hash()
    formatter = _KSTFormatter(
        f"%(asctime)s - [commit={commit_hash}] - %(name)s - %(levelname)s - %(message)s"
    )
    for handler in handlers:
        handler.setFormatter(formatter)

    root_logger = logging.getLogger()
    root_logger.handlers.clear()
    root_logger.setLevel(_parse_log_level(level))
    for handler in handlers:
        root_logger.addHandler(handler)


def _configure_raw_pubsub_logging(log_file: str | None) -> logging.Logger | None:
    """Configure the optional isolated logger for unparsed Pub/Sub payloads.

    Raw payload capture is an explicit debugging opt-in, so keep this
    isolated logger at INFO regardless of the main subscriber log level.
    """
    if not log_file:
        RAW_PUBSUB_LOGGER.handlers.clear()
        RAW_PUBSUB_LOGGER.propagate = False
        return None

    log_path = Path(log_file)
    _ensure_log_directory(log_path.parent)
    handler = _KSTDailyFileHandler(log_path, encoding="utf-8")
    handler.setFormatter(
        _KSTFormatter(f"%(asctime)s - [commit={_short_commit_hash()}] - %(message)s")
    )
    handler.setLevel(logging.INFO)

    RAW_PUBSUB_LOGGER.handlers.clear()
    RAW_PUBSUB_LOGGER.setLevel(logging.INFO)
    RAW_PUBSUB_LOGGER.propagate = False
    RAW_PUBSUB_LOGGER.addHandler(handler)
    return RAW_PUBSUB_LOGGER


class QueueWorker:
    def __init__(self, dispatcher: TradeDispatcher, poll_seconds: int, work_tracker: ActiveWorkTracker):
        self.dispatcher = dispatcher
        self.poll_seconds = poll_seconds
        self.work_tracker = work_tracker
        self._stop_event = threading.Event()
        self._activity_lock = threading.Lock()
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        if self.dispatcher.dry_run:
            LOGGER.info("Queue worker disabled in dry-run mode")
            return
        self._thread = threading.Thread(target=self._run, name="off-hours-queue", daemon=True)
        self._thread.start()
        LOGGER.info(
            "Queue worker started (mode=%s, poll_seconds=%s)",
            self.dispatcher.trading_mode,
            self.poll_seconds,
        )

    def request_stop(self) -> None:
        with self._activity_lock:
            self._stop_event.set()

    def stop(self) -> None:
        self.request_stop()
        if self._thread:
            self._thread.join(timeout=5)
            if self._thread.is_alive():
                LOGGER.warning("Queue worker thread did not exit after active work drained")
            else:
                LOGGER.info("Queue worker stopped")

    def _run(self) -> None:
        while not self._stop_event.wait(self.poll_seconds):
            with self._activity_lock:
                if self._stop_event.is_set():
                    return
                if not self.work_tracker.begin():
                    return
            try:
                drained = self.dispatcher.drain_due_orders()
                if drained:
                    LOGGER.info("Executed %s queued orders", drained)
            except Exception as exc:  # noqa: BLE001 - keep the queue worker alive
                LOGGER.exception("Queue worker error: %s", exc)
            finally:
                self.work_tracker.end()


class TelegramSignalWorker:
    """Periodically fetch and dispatch supplementary signals from a public Telegram channel."""

    def __init__(
        self,
        dispatcher: TradeDispatcher,
        work_tracker: ActiveWorkTracker,
        *,
        channel_url: str | None = None,
        fetch_pages: int = 3,
        poll_seconds: float = 60.0,
        enabled: bool = True,
        safety_gate: SignalSafetyGate | None = None,
        seen_posts_path: Path | None = None,
    ) -> None:
        self.dispatcher = dispatcher
        self.work_tracker = work_tracker
        self.channel_url = channel_url
        self.fetch_pages = max(1, fetch_pages)
        self.poll_seconds = max(1.0, poll_seconds)
        self.enabled = enabled and bool(channel_url)
        self.safety_gate = safety_gate or getattr(dispatcher, "signal_gate", None) or SignalSafetyGate()
        self.seen_posts_path = seen_posts_path or runtime_file_path(DEFAULT_TELEGRAM_SEEN_POSTS_PATH)
        self._thread: threading.Thread | None = None
        self._stop_event = threading.Event()
        self._activity_lock = threading.Lock()
        self._seen_post_ids: set[str] = self._load_seen_post_ids()

    def _load_seen_post_ids(self) -> set[str]:
        if not self.seen_posts_path:
            return set()
        try:
            raw = self.seen_posts_path.read_text(encoding="utf-8")
            data = json.loads(raw)
            if isinstance(data, list):
                return {str(item).strip() for item in data if str(item).strip()}
        except FileNotFoundError:
            pass
        except Exception as exc:  # noqa: BLE001
            LOGGER.warning("Could not load seen Telegram post IDs from %s: %s", self.seen_posts_path, exc)
        return set()

    def _save_seen_post_ids(self) -> None:
        if not self.seen_posts_path:
            return
        try:
            self.seen_posts_path.parent.mkdir(parents=True, exist_ok=True)
            post_ids = list(self._seen_post_ids)
            if len(post_ids) > 2000:
                try:
                    post_ids = sorted(post_ids, key=int)[-1000:]
                except ValueError:
                    post_ids = sorted(post_ids)[-1000:]
                self._seen_post_ids = set(post_ids)
            temp_path = self.seen_posts_path.with_suffix(f"{self.seen_posts_path.suffix}.tmp")
            temp_path.write_text(
                json.dumps(sorted(post_ids), indent=2, ensure_ascii=False),
                encoding="utf-8",
            )
            temp_path.replace(self.seen_posts_path)
        except Exception as exc:  # noqa: BLE001
            LOGGER.warning("Could not save seen Telegram post IDs to %s: %s", self.seen_posts_path, exc)

    def start(self) -> None:
        if not self.enabled:
            LOGGER.info("Telegram signal worker disabled")
            return
        self._thread = threading.Thread(
            target=self._run, name="telegram-signal-worker", daemon=True
        )
        self._thread.start()
        LOGGER.info(
            "Telegram signal worker started (channel=%s, poll_seconds=%s, pages=%s)",
            self.channel_url,
            self.poll_seconds,
            self.fetch_pages,
        )

    def request_stop(self) -> None:
        with self._activity_lock:
            self._stop_event.set()

    def stop(self) -> None:
        self.request_stop()
        if self._thread:
            self._thread.join(timeout=5)
            if self._thread.is_alive():
                LOGGER.warning("Telegram signal worker thread did not exit after active work drained")
            else:
                LOGGER.info("Telegram signal worker stopped")

    def _run(self) -> None:
        while not self._stop_event.is_set():
            with self._activity_lock:
                if self._stop_event.is_set():
                    return
                if not self.work_tracker.begin():
                    return
            try:
                self.poll_once()
            except Exception as exc:  # noqa: BLE001 - keep worker thread alive across transient errors
                LOGGER.exception("Telegram signal worker error: %s", exc)
            finally:
                self.work_tracker.end()

            if self._stop_event.wait(self.poll_seconds):
                break

    def poll_once(self) -> int:
        from trading.signal_safety import parse_temporal_value
        from trading.telegram_fetch import TelegramFetchError, fetch_signal_messages

        if not self.channel_url:
            return 0

        calculated_limit = max(20, self.fetch_pages * 25)
        try:
            candidates = fetch_signal_messages(
                channel=self.channel_url,
                pages=self.fetch_pages,
                limit=calculated_limit,
                timeout=10.0,
            )
        except (TelegramFetchError, Exception) as exc:
            LOGGER.warning("Could not fetch Telegram signals from %s: %s", self.channel_url, exc)
            return 0

        dispatched_count = 0
        for item in candidates:
            post_id = item.post.message_id
            if post_id and post_id in self._seen_post_ids:
                continue

            signal = item.signal
            metadata = {
                "source": "telegram",
                "channel": item.post.channel,
                "message_id": post_id,
                "url": item.post.url,
                "published_at": item.post.published_at,
            }
            context = f"telegram_post={post_id or item.post.url}"
            publish_time = parse_temporal_value(item.post.published_at)
            decision = self.safety_gate.evaluate_received(
                signal,
                publish_time=publish_time,
                context=metadata,
            )
            if decision.outcome == "reject":
                LOGGER.warning(
                    "Rejected Telegram signal %s %s(%s) market=%s price=%s [%s]: %s (%s)",
                    signal.signal_type,
                    signal.company_name,
                    signal.ticker,
                    signal.market,
                    signal.price,
                    decision.reason,
                    decision.detail,
                    context,
                )
                if post_id:
                    self._seen_post_ids.add(post_id)
                    self._save_seen_post_ids()
                continue

            LOGGER.info(
                "Dispatching Telegram signal %s %s(%s) market=%s price=%s (%s)",
                signal.signal_type,
                signal.company_name,
                signal.ticker,
                signal.market,
                signal.price,
                context,
            )
            result = None
            try:
                result = asyncio.run(self.dispatcher.dispatch(signal))
                LOGGER.info(
                    "Handled Telegram signal %s %s(%s) -> %s: %s (%s)",
                    signal.signal_type,
                    signal.company_name,
                    signal.ticker,
                    result.status,
                    result.message,
                    context,
                )
                dispatched_count += 1
            except Exception as exc:  # noqa: BLE001
                LOGGER.exception("Failed to dispatch Telegram signal (%s): %s", context, exc)
            finally:
                if post_id and result is not None and getattr(result, "status", None) != "deferred":
                    self._seen_post_ids.add(post_id)
                    self._save_seen_post_ids()

        return dispatched_count


def _message_context(message) -> str:
    parts = []
    for attr in ("message_id", "publish_time", "ordering_key", "delivery_attempt"):
        value = getattr(message, attr, None)
        if value not in (None, ""):
            parts.append(f"{attr}={value}")
    return " ".join(parts) if parts else "message_id=unknown"


def _message_metadata(message) -> dict:
    """Structured Pub/Sub delivery metadata for safety logs and audit records."""
    metadata = {}
    for attr in ("message_id", "publish_time", "ordering_key", "delivery_attempt"):
        value = getattr(message, attr, None)
        if value not in (None, ""):
            metadata[attr] = value
    return metadata


def _log_raw_pubsub_message(message, context: str, raw_logger: logging.Logger | None) -> None:
    if raw_logger is None:
        return
    raw_data = message.data or b""
    raw_logger.info(
        "%s",
        json.dumps(
            {
                "context": context,
                "bytes": len(raw_data),
                "payload": raw_data.decode("utf-8", errors="replace"),
            },
            ensure_ascii=False,
            sort_keys=True,
        ),
    )


def _handle_message(
    message,
    dispatcher: TradeDispatcher,
    logger: logging.Logger | None = None,
    raw_logger: logging.Logger | None = None,
    safety_gate: SignalSafetyGate | None = None,
) -> None:
    active_logger = logger or LOGGER
    context = _message_context(message)
    metadata = _message_metadata(message)
    _log_raw_pubsub_message(message, context, raw_logger)
    active_logger.info("Received Pub/Sub message (%s, bytes=%s)", context, len(message.data or b""))
    acknowledge = True
    redelivery_reason = "durable off-hours queue capacity is exhausted"
    gate = safety_gate or getattr(dispatcher, "signal_gate", None) or SignalSafetyGate()
    dispatch_started = False
    try:
        signal = parse_signal_bytes(message.data)

        # Receiver-side safety gate. A permanent rejection acknowledges the
        # message — redelivery cannot make stale or contradictory data valid.
        # A transient outcome nacks so Pub/Sub can retry after the condition
        # clears; nothing has been submitted to the broker at this point.
        publish_time = getattr(message, "publish_time", None)
        decision = gate.evaluate_received(
            signal,
            publish_time=publish_time if isinstance(publish_time, datetime.datetime) else None,
            context=metadata,
        )
        if decision.outcome == "reject":
            active_logger.warning(
                "Rejected inbound signal %s %s(%s) market=%s price=%s [%s]: %s "
                "(age=%ss timestamp=%s) (%s)",
                signal.signal_type,
                signal.company_name,
                signal.ticker,
                signal.market,
                signal.price,
                decision.reason,
                decision.detail,
                decision.signal_age_seconds,
                decision.signal_timestamp,
                context,
            )
            return
        if decision.outcome == "retry":
            acknowledge = False
            redelivery_reason = f"signal safety gate could not complete evaluation [{decision.reason}]"
            active_logger.warning(
                "Releasing message for redelivery because safety evaluation was "
                "incomplete [%s]: %s (%s)",
                decision.reason,
                decision.detail,
                context,
            )
            return

        active_logger.info(
            "Dispatching %s %s(%s) market=%s price=%s (%s)",
            signal.signal_type,
            signal.company_name,
            signal.ticker,
            signal.market,
            signal.price,
            context,
        )
        dispatch_started = True
        result = asyncio.run(dispatcher.dispatch(signal))
        active_logger.info(
            "Handled %s %s(%s) -> %s: %s (%s)",
            signal.signal_type,
            signal.company_name,
            signal.ticker,
            result.status,
            result.message,
            context,
        )
        if result.status == "deferred":
            # The dispatcher could not execute and nothing was retained
            # locally; nack so Pub/Sub redelivers instead of dropping it.
            acknowledge = False
            redelivery_reason = "broker execution stayed busy past the dispatch deadline"
            active_logger.warning(
                "Releasing message for redelivery because dispatch was deferred (%s)",
                context,
            )
        elif result.status == "rejected":
            # The execution-time safety gate rejected the signal before any
            # broker submission (already audited); ack — retrying cannot help.
            active_logger.warning(
                "Signal rejected by execution-time safety gate; acknowledging "
                "without retry: %s (%s)",
                result.message,
                context,
            )
    except SignalValidationError as exc:
        active_logger.warning("Acknowledging invalid signal (%s): %s", context, exc)
        try:
            raw_excerpt = (message.data or b"")[:512].decode("utf-8", errors="replace")
        except Exception:  # noqa: BLE001 - audit context is best-effort
            raw_excerpt = ""
        gate.audit_record(
            signal=None,
            reason=REASON_MALFORMED_PAYLOAD,
            detail=str(exc)[:512],
            context=metadata,
            path="receipt",
            extra={"raw_excerpt": raw_excerpt},
        )
    except QueueCapacityError as exc:
        acknowledge = False
        active_logger.error(
            "Releasing message for redelivery because the durable queue is full "
            "(%s): %s",
            context,
            exc,
        )
    except PreSubmissionError as exc:
        acknowledge = False
        redelivery_reason = "pre-submission infrastructure failed"
        active_logger.exception("Releasing pre-submission failure for redelivery (%s): %s", context, exc)
    except Exception as exc:  # noqa: BLE001 - unknown dispatch outcomes must not be retried
        if not dispatch_started:
            acknowledge = False
            redelivery_reason = "receipt processing failed before dispatch"
            active_logger.exception("Releasing receipt failure for redelivery (%s): %s", context, exc)
        else:
            active_logger.exception("Acknowledging unknown processing failure (%s): %s", context, exc)
    finally:
        if acknowledge:
            message.ack()
            active_logger.info("Acknowledged Pub/Sub message (%s)", context)
        else:
            _release_message_for_redelivery(message, reason=redelivery_reason)


def _release_message_for_redelivery(message, *, reason: str) -> None:
    nack = getattr(message, "nack", None)
    if callable(nack):
        nack()
    else:
        modify_ack_deadline = getattr(message, "modify_ack_deadline", None)
        if callable(modify_ack_deadline):
            modify_ack_deadline(0)
    LOGGER.info("Released Pub/Sub message for redelivery: %s", reason)


def _nack_message_during_shutdown(message) -> None:
    """Release a late callback for redelivery without starting broker work."""

    _release_message_for_redelivery(
        message, reason="shutdown admission is closed"
    )


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Standalone GCP Pub/Sub trading subscriber")
    parser.add_argument("--project-id", default=os.environ.get("GCP_PROJECT_ID"))
    parser.add_argument("--subscription-id", default=os.environ.get("GCP_PUBSUB_SUBSCRIPTION_ID"))
    parser.add_argument("--credentials-path", default=os.environ.get("GCP_CREDENTIALS_PATH"))
    parser.add_argument("--log-file", default="logs/subscriber.log")
    parser.add_argument(
        "--raw-pubsub-log-file",
        default=os.environ.get("RAW_PUBSUB_LOG_FILE"),
        help="Optional separate file for raw Pub/Sub payload logs (disabled by default)",
    )
    parser.add_argument(
        "--log-level",
        default=os.environ.get("LOG_LEVEL", "INFO"),
        help="Python logging level (default: INFO)",
    )
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument(
        "--queue-path",
        default=None,
        help="Off-hours queue file (default: runtime/off_hours_queue.json or $PRISM_RUNTIME_DIR/off_hours_queue.json)",
    )
    parser.add_argument("--queue-poll-seconds", type=_positive_poll_seconds, default=60)
    parser.add_argument(
        "--max-in-flight-messages",
        type=_positive_message_count,
        default=os.environ.get("PUBSUB_MAX_IN_FLIGHT_MESSAGES", "1"),
        help="Maximum received but unprocessed Pub/Sub messages (default: 1)",
    )
    parser.add_argument(
        "--web-ui",
        action="store_true",
        default=os.environ.get("WEBUI_ENABLED", "").strip().lower() in {"1", "true", "yes", "on"},
        help="Start the guarded operator WebUI (also enabled by WEBUI_ENABLED=true)",
    )
    parser.add_argument(
        "--stop-loss-poll-seconds",
        type=float,
        default=None,
        help="Optional override for stop-loss watcher polling interval in seconds",
    )
    parser.add_argument(
        "--disable-stop-loss-watcher",
        action="store_true",
        help="Explicitly disable the background stop-loss price watcher",
    )
    parser.add_argument(
        "--telegram-channel",
        default=os.environ.get("TELEGRAM_SIGNAL_CHANNEL_URL", DEFAULT_TELEGRAM_CHANNEL_URL),
        help=f"Telegram channel URL for supplementary signals (default: $TELEGRAM_SIGNAL_CHANNEL_URL or {DEFAULT_TELEGRAM_CHANNEL_URL})",
    )
    parser.add_argument(
        "--telegram-fetch-pages",
        type=int,
        default=_positive_int_from_env("TELEGRAM_FETCH_PAGES", 3),
        help="Number of Telegram preview pages to fetch per poll (default: 3)",
    )
    parser.add_argument(
        "--telegram-poll-seconds",
        type=float,
        default=_positive_seconds_from_env("TELEGRAM_POLL_SECONDS", 60.0),
        help="Polling interval in seconds for supplementary Telegram signals (default: 60)",
    )
    parser.add_argument(
        "--disable-telegram-poller",
        action="store_true",
        default=os.environ.get("TELEGRAM_POLLER_ENABLED", "true").lower() in ("0", "false", "no", "f"),
        help="Explicitly disable the background Telegram signal poller",
    )
    parser.add_argument(
        "--telegram-seen-posts-path",
        default=os.environ.get("TELEGRAM_SEEN_POSTS_PATH"),
        help="Path to persist seen Telegram post IDs (default: trading/config/telegram_seen_posts.json or $TELEGRAM_SEEN_POSTS_PATH)",
    )
    return parser.parse_args(argv)


def _run_web_ui(
    *,
    force_dry_run: bool,
    queue_path: Path,
    work_tracker: ActiveWorkTracker,
    shutdown_event: threading.Event,
    startup_event: threading.Event,
    startup_errors: list[str],
) -> None:
    from webui.__main__ import main as run_webui

    LOGGER.info("Starting local guarded WebUI; live orders remain locked unless explicitly armed")
    try:
        run_webui(
            force_dry_run=force_dry_run,
            queue_path=queue_path,
            work_tracker=work_tracker,
            shutdown_event=shutdown_event,
            startup_event=startup_event,
            startup_errors=startup_errors,
        )
    except BaseException as exc:
        if not startup_event.is_set():
            startup_errors.append(str(exc) or type(exc).__name__)
            startup_event.set()
        raise
    finally:
        if not startup_event.is_set():
            startup_errors.append("WebUI stopped before startup completed")
            startup_event.set()


def _start_web_ui_thread(
    *,
    force_dry_run: bool,
    queue_path: Path,
    work_tracker: ActiveWorkTracker,
    shutdown_event: threading.Event,
) -> threading.Thread:
    startup_event = threading.Event()
    startup_errors: list[str] = []
    thread = threading.Thread(
        target=_run_web_ui,
        kwargs={
            "force_dry_run": force_dry_run,
            "queue_path": queue_path,
            "work_tracker": work_tracker,
            "shutdown_event": shutdown_event,
            "startup_event": startup_event,
            "startup_errors": startup_errors,
        },
        name="web-ui",
        daemon=True,
    )
    thread.start()
    if not startup_event.wait(timeout=10):
        shutdown_event.set()
        raise RuntimeError("WebUI did not become ready within 10 seconds")
    if startup_errors:
        thread.join(timeout=2)
        raise RuntimeError(f"WebUI failed to start: {startup_errors[0]}")
    return thread


def main(argv: list[str] | None = None) -> None:
    args = parse_args(argv)
    try:
        _configure_logging(args.log_file, level=args.log_level)
        raw_pubsub_logger = _configure_raw_pubsub_logging(args.raw_pubsub_log_file)
    except ValueError as exc:
        raise SystemExit(str(exc)) from exc

    if not args.project_id or not args.subscription_id:
        raise SystemExit("GCP_PROJECT_ID and GCP_PUBSUB_SUBSCRIPTION_ID are required")

    if args.credentials_path:
        os.environ["GOOGLE_APPLICATION_CREDENTIALS"] = args.credentials_path

    # Reconnect and recovery intervals stay configurable without adding another
    # configuration dependency.
    degraded_recheck_seconds = _nonnegative_seconds_from_env(
        "PUBSUB_DEGRADED_RECHECK_SECONDS", 300.0
    )
    retry_initial_seconds = _positive_seconds_from_env(
        "PUBSUB_RETRY_INITIAL_SECONDS", 1.0
    )
    retry_maximum_seconds = _positive_seconds_from_env(
        "PUBSUB_RETRY_MAX_SECONDS", 60.0
    )
    retry_multiplier = _positive_seconds_from_env("PUBSUB_RETRY_MULTIPLIER", 2.0)
    retry_jitter_seconds = _positive_seconds_from_env(
        "PUBSUB_RETRY_JITTER_SECONDS", 1.0
    )
    readiness_timeout_seconds = _positive_seconds_from_env(
        "PUBSUB_READINESS_TIMEOUT_SECONDS", 10.0
    )
    # A maximum smaller than the initial delay is legal; keep the first wait
    # inside the configured ceiling.
    retry_initial_seconds = min(retry_initial_seconds, retry_maximum_seconds)

    work_tracker = ActiveWorkTracker()
    stop_event = threading.Event()
    web_ui_thread: threading.Thread | None = None
    web_ui_stop_event = threading.Event() if args.web_ui else None
    queue_path = Path(args.queue_path) if args.queue_path else default_queue_path()

    from google.cloud import pubsub_v1

    dispatcher = TradeDispatcher(
        dry_run=args.dry_run,
        queue_path=queue_path,
    )
    queue_worker = QueueWorker(dispatcher, args.queue_poll_seconds, work_tracker)

    stop_loss_config = dispatcher.stop_loss_watcher_config
    if args.disable_stop_loss_watcher:
        stop_loss_config = StopLossWatcherConfig(enabled=False)
    elif args.stop_loss_poll_seconds is not None:
        stop_loss_config = StopLossWatcherConfig(
            enabled=True,
            poll_seconds=args.stop_loss_poll_seconds,
            request_interval_seconds=stop_loss_config.request_interval_seconds,
            holding_check_interval_seconds=stop_loss_config.holding_check_interval_seconds,
            storage_path=stop_loss_config.storage_path,
        )

    stop_loss_watcher = StopLossWatcher(
        dispatcher=dispatcher,
        config=stop_loss_config,
        tracker=dispatcher.stop_loss_tracker,
        work_tracker=work_tracker,
    )

    telegram_worker = TelegramSignalWorker(
        dispatcher=dispatcher,
        work_tracker=work_tracker,
        channel_url=args.telegram_channel,
        fetch_pages=args.telegram_fetch_pages,
        poll_seconds=args.telegram_poll_seconds,
        enabled=not args.disable_telegram_poller,
        seen_posts_path=Path(args.telegram_seen_posts_path) if args.telegram_seen_posts_path else None,
    )

    callback = work_tracker.wrap(
        lambda message: _handle_message(message, dispatcher, raw_logger=raw_pubsub_logger),
        on_rejected=_nack_message_during_shutdown,
    )

    subscriber_client = None
    streaming_pull_future = None
    retired_pull_future = None
    retired_pull_reason: BaseException | None = None
    subscription_path: str | None = None
    pubsub_state = "starting"
    authorization_error_logged = False
    retry_attempt = 0
    connected_at = 0.0
    readiness_status: str | None = None

    def active_pulls():
        return [
            future
            for future in (streaming_pull_future, retired_pull_future)
            if future is not None
        ]

    def request_stop(signum: int, _frame) -> None:  # noqa: ANN001 - signal frames are runtime-provided
        if stop_event.is_set():
            return
        LOGGER.info("Stopping subscriber after signal %s", signum)
        stop_event.set()
        for future in active_pulls():
            future.cancel()

    def change_pubsub_state(new_state: str, detail: str | None = None) -> None:
        nonlocal pubsub_state
        if pubsub_state == new_state:
            return
        previous_state = pubsub_state
        pubsub_state = new_state
        LOGGER.warning(
            "Pub/Sub state %s -> %s%s",
            previous_state,
            new_state,
            f" ({detail})" if detail else "",
        )

    def get_subscriber_client():
        nonlocal subscriber_client, subscription_path
        if subscriber_client is not None:
            return subscriber_client
        credentials = None
        if args.credentials_path:
            from google.oauth2 import service_account

            try:
                credentials = service_account.Credentials.from_service_account_file(
                    args.credentials_path
                )
            except Exception as exc:  # noqa: BLE001 - permanent configuration failure
                raise PubSubConfigurationError(
                    f"unable to load Pub/Sub credentials ({type(exc).__name__})"
                ) from exc
        try:
            subscriber_client = (
                pubsub_v1.SubscriberClient(credentials=credentials)
                if credentials is not None
                else pubsub_v1.SubscriberClient()
            )
        except Exception as exc:  # noqa: BLE001 - permanent configuration failure
            raise PubSubConfigurationError(
                f"unable to create the Pub/Sub client ({type(exc).__name__})"
            ) from exc
        subscription_path = subscriber_client.subscription_path(
            args.project_id, args.subscription_id
        )
        return subscriber_client

    def close_subscriber_client() -> None:
        nonlocal subscriber_client, subscription_path
        if subscriber_client is None:
            return
        try:
            subscriber_client.close()
        except Exception as exc:  # noqa: BLE001 - shutdown must not raise
            LOGGER.warning("Pub/Sub client close failed: %s", type(exc).__name__)
        finally:
            subscriber_client = None
            subscription_path = None

    def enter_degraded(exc: BaseException | None) -> None:
        nonlocal authorization_error_logged
        if exc is not None and not authorization_error_logged:
            LOGGER.error(
                "%s",
                _pubsub_authorization_error_message(
                    args.project_id,
                    args.subscription_id,
                    args.credentials_path,
                    exc,
                ),
            )
            authorization_error_logged = True
        change_pubsub_state(
            "degraded",
            type(exc).__name__ if exc is not None else "readiness not ready",
        )

    def enter_backoff(exc: BaseException) -> float:
        nonlocal retry_attempt
        delay = _pubsub_backoff_seconds(
            retry_attempt,
            initial_seconds=retry_initial_seconds,
            maximum_seconds=retry_maximum_seconds,
            multiplier=retry_multiplier,
            jitter_seconds=retry_jitter_seconds,
        )
        retry_attempt += 1
        change_pubsub_state("backoff", f"{type(exc).__name__}; retry in {delay:.2f}s")
        return delay

    def finish_retired_pull() -> bool:
        """Return True once the previous pull has fully terminated."""

        nonlocal retired_pull_future, retired_pull_reason, authorization_error_logged, connected_at
        assert retired_pull_future is not None
        if not _pull_manager_finished(retired_pull_future):
            return False
        retired_pull_future = None
        reason = retired_pull_reason
        retired_pull_reason = None
        # No replacement pull is attached before the previous one has stopped,
        # so the client is only released once no callback can still be admitted.
        close_subscriber_client()
        connected_at = 0.0
        if reason is None:
            return True
        if _pubsub_error_kind(reason) == "authorization":
            enter_degraded(reason)
            return True
        delay = enter_backoff(reason)
        stop_event.wait(delay)
        return True

    def subscribe_once() -> bool:
        nonlocal streaming_pull_future, connected_at
        if stop_event.is_set():
            return False
        client = get_subscriber_client()
        assert subscription_path is not None
        LOGGER.info("Attaching Pub/Sub streaming pull to %s", subscription_path)
        streaming_pull_future = client.subscribe(
            subscription_path,
            callback=callback,
            flow_control=pubsub_v1.types.FlowControl(
                max_messages=args.max_in_flight_messages
            ),
            await_callbacks_on_shutdown=True,
        )
        connected_at = time.monotonic()
        change_pubsub_state("connected", "streaming pull attached")
        LOGGER.info(
            "Listening on %s (dry_run=%s, mode=%s, queue_path=%s, queue_poll_seconds=%s, raw_pubsub_log=%s)",
            subscription_path,
            args.dry_run,
            dispatcher.trading_mode,
            queue_path,
            args.queue_poll_seconds,
            args.raw_pubsub_log_file or "disabled",
        )
        return True

    def check_readiness() -> str:
        nonlocal readiness_status
        try:
            result = check_pubsub_readiness(
                args.project_id,
                args.subscription_id,
                args.credentials_path,
                rpc_timeout_seconds=readiness_timeout_seconds,
            )
            current_status = str(getattr(result, "status", "failure")).lower()
            detail = getattr(result, "message", "") or ""
        except Exception as exc:  # noqa: BLE001 - readiness is diagnostic only
            current_status = "failure"
            detail = f"readiness check raised {type(exc).__name__}"
        if current_status not in {"ready", "denied", "indeterminate", "failure"}:
            current_status = "failure"
        if readiness_status != current_status:
            LOGGER.warning(
                "Pub/Sub readiness %s -> %s%s",
                readiness_status or "unknown",
                current_status,
                f" ({detail})" if detail else "",
            )
            readiness_status = current_status
        return current_status

    previous_sigint = signal.getsignal(signal.SIGINT)
    previous_sigterm = signal.getsignal(signal.SIGTERM)
    signal.signal(signal.SIGINT, request_stop)
    signal.signal(signal.SIGTERM, request_stop)

    try:
        # Workers start before the first Pub/Sub attempt: signal ingestion is a
        # recoverable dependency, while stop-loss protection must always run.
        queue_worker.start()
        stop_loss_watcher.start()
        telegram_worker.start()
        if args.web_ui:
            assert web_ui_stop_event is not None
            web_ui_thread = _start_web_ui_thread(
                force_dry_run=args.dry_run,
                queue_path=queue_path,
                work_tracker=work_tracker,
                shutdown_event=web_ui_stop_event,
            )
            LOGGER.info("WebUI thread started: %s", web_ui_thread.name)
        while not stop_event.is_set():
            if retired_pull_future is not None:
                if not finish_retired_pull():
                    # Never attach a second streaming pull while the failed one
                    # is still delivering callbacks.
                    LOGGER.warning(
                        "Previous Pub/Sub streaming pull is still terminating; deferring reconnect"
                    )
                    stop_event.wait(1.0)
                continue

            if streaming_pull_future is None and pubsub_state == "degraded":
                # Degraded mode owns readiness polling so an IAM or
                # configuration fix heals ingestion without a restart.
                if degraded_recheck_seconds == 0:
                    stop_event.wait()
                    continue
                if stop_event.wait(degraded_recheck_seconds):
                    break
                if check_readiness() != "ready":
                    continue
                change_pubsub_state("starting", "readiness reports ready")

            if streaming_pull_future is None:
                try:
                    if not subscribe_once():
                        break
                except Exception as exc:  # noqa: BLE001 - classified below
                    if _pubsub_error_kind(exc) == "authorization":
                        enter_degraded(exc)
                    else:
                        stop_event.wait(enter_backoff(exc))
                continue

            try:
                streaming_pull_future.result(timeout=1)
                break
            except TimeoutError:
                if retry_attempt and time.monotonic() - connected_at >= 60.0:
                    # Reset the backoff only after a stable connection.
                    retry_attempt = 0
                continue
            except CancelledError:
                # The stop handler cancelled the pull future (a BaseException
                # subclass on supported Pythons, so `except Exception` would
                # miss it). Exit the poll loop so the finally drain runs.
                break
            except KeyboardInterrupt:
                request_stop(signal.SIGINT, None)
            except Exception as exc:  # noqa: BLE001 - classified below
                if stop_event.is_set():
                    break
                retired_pull_future = streaming_pull_future
                retired_pull_future.cancel()
                retired_pull_reason = exc
                streaming_pull_future = None
    finally:
        signal.signal(signal.SIGINT, previous_sigint)
        signal.signal(signal.SIGTERM, previous_sigterm)
        for future in active_pulls():
            future.cancel()
        telegram_worker.request_stop()
        queue_worker.request_stop()
        stop_loss_watcher.request_stop()
        work_tracker.close()
        if web_ui_stop_event is not None:
            web_ui_stop_event.set()
        for future in active_pulls():
            try:
                future.result(timeout=10)
            except TimeoutError:
                LOGGER.warning("Timed out waiting for Pub/Sub subscriber shutdown")
            except KeyboardInterrupt:
                LOGGER.debug("Pub/Sub subscriber shutdown interrupted after cancellation")
            except CancelledError:
                LOGGER.debug("Pub/Sub subscriber shutdown wait observed a cancelled future")
            except Exception as exc:  # noqa: BLE001 - cancellation commonly raises library-specific futures errors
                LOGGER.debug(
                    "Pub/Sub subscriber shutdown completed with %s", type(exc).__name__
                )
        drain_seconds = _positive_seconds_from_env("SUBSCRIBER_SHUTDOWN_DRAIN_SECONDS", 180.0)
        if work_tracker.active_count:
            LOGGER.info(
                "Waiting up to %s seconds for %s active broker operation(s)",
                drain_seconds,
                work_tracker.active_count,
            )
        if not work_tracker.wait_for_idle(drain_seconds):
            LOGGER.error(
                "Graceful shutdown deadline reached with %s broker operation(s) active; waiting for completion unless the service supervisor intervenes",
                work_tracker.active_count,
            )
            work_tracker.wait_for_idle(None)
        telegram_worker.stop()
        queue_worker.stop()
        stop_loss_watcher.stop()
        for future in active_pulls():
            try:
                # ``await_callbacks_on_shutdown`` keeps Pub/Sub's ack dispatcher alive
                # until every admitted callback has returned.  The bounded wait above
                # is diagnostic only; this final wait preserves the broker ack before
                # the client and its helper threads are closed.
                future.result()
            except KeyboardInterrupt:
                LOGGER.debug("Pub/Sub subscriber final shutdown wait was interrupted")
            except CancelledError:
                LOGGER.debug("Pub/Sub subscriber final wait observed a cancelled future")
            except Exception as exc:  # noqa: BLE001 - cancellation raises a library-specific exception
                LOGGER.debug(
                    "Pub/Sub subscriber final shutdown completed with %s",
                    type(exc).__name__,
                )
        for future in active_pulls():
            while not _pull_manager_finished(future):
                # A failed future may already be done while callbacks are still
                # draining. Keep its client alive until the manager is closed.
                time.sleep(0.1)
        close_subscriber_client()
        if web_ui_thread is not None:
            web_ui_thread.join(timeout=10)
            if web_ui_thread.is_alive():
                LOGGER.warning("WebUI thread did not exit after broker work drained")
        LOGGER.info("Subscriber shutdown complete")


if __name__ == "__main__":
    main()
