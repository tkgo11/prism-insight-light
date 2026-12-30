"""Tiny persisted queue for demo-mode off-hours orders."""

from __future__ import annotations

import json
import os
import tempfile
from dataclasses import dataclass, field, fields, replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Iterable

from .config_paths import runtime_file_path
from .execution_ledger import execution_identity
from .file_lock import FileLock, fsync_parent_directory
from .market_hours import next_market_open
from .schema import SignalMessage, parse_signal_payload

DEFAULT_QUEUE_PATH = Path("runtime") / "off_hours_queue.json"
MAX_QUEUE_BYTES = 16 * 1024 * 1024
FAILURE_METADATA_RESERVE_BYTES = 512
QUEUE_CONTEXT_KEY = "__prism_queue_context"


def _safe_failure_message(message: object) -> str:
    """Bound failure metadata by encoded bytes and avoid JSON escape expansion."""
    safe_characters = []
    for character in str(message):
        if character.isprintable() and character not in {'"', "\\"}:
            safe_characters.append(character)
        else:
            safe_characters.append("?")
    encoded = "".join(safe_characters).encode("utf-8")[:256]
    return encoded.decode("utf-8", errors="ignore")


def _queue_identity(signal: dict[str, Any], execution_context: dict[str, Any]) -> str:
    """Build a stable non-sensitive identity for a queue entry."""
    supplied = str(execution_context.get("queue_id") or "").strip()
    if supplied:
        return supplied
    scope = json.dumps(
        {
            "accounts": sorted(execution_context.get("account_ids", [])),
            "multi_account": execution_context.get("multi_account"),
            "trading_mode": execution_context.get("trading_mode"),
            "account_scope": execution_context.get("account_scope"),
            "account_id": execution_context.get("account_id"),
        },
        sort_keys=True,
        separators=(",", ":"),
    )
    return execution_identity(signal, scope)


class QueueCapacityError(RuntimeError):
    """The durable queue cannot admit more data without losing readability."""


@dataclass(slots=True)
class QueuedSignal:
    signal: dict
    execute_at: str
    created_at: str
    execution_context: dict[str, Any] = field(default_factory=dict)
    status: str = "pending"
    failure_message: str = ""
    failed_at: str | None = None

    @classmethod
    def from_signal(
        cls, signal: SignalMessage, execution_context: dict[str, Any] | None = None
    ) -> "QueuedSignal":
        execute_at = next_market_open(signal.market).isoformat()
        created_at = datetime.now(timezone.utc).isoformat()
        return cls(
            signal=dict(signal.raw),
            execute_at=execute_at,
            created_at=created_at,
            execution_context=dict(execution_context or {}),
        )


@dataclass(frozen=True, slots=True)
class QueueExecutionResult:
    """Report a terminal outcome, or defer when submitted legs are durably fenced."""

    disposition: str
    message: str = ""

    def __post_init__(self) -> None:
        if self.disposition not in {"processed", "deferred", "failed"}:
            raise ValueError(f"Unsupported queue disposition '{self.disposition}'")


def default_queue_path() -> Path:
    return runtime_file_path(DEFAULT_QUEUE_PATH)


class OffHoursOrderQueue:
    def __init__(self, storage_path: Path | None = None):
        self.storage_path = storage_path or default_queue_path()
        try:
            self.storage_path.parent.mkdir(parents=True, exist_ok=False)
        except FileExistsError:
            if not self.storage_path.parent.is_dir():
                raise
        else:
            if os.name != "nt":
                os.chmod(self.storage_path.parent, 0o700)
        self.lock_path = self.storage_path.with_suffix(self.storage_path.suffix + ".lock")
        self.drain_lock_path = self.storage_path.with_suffix(self.storage_path.suffix + ".drain.lock")

    def _load(self) -> list[QueuedSignal]:
        if not self.storage_path.exists():
            return []
        with self.storage_path.open("rb") as queue_file:
            raw = queue_file.read(MAX_QUEUE_BYTES + 1)
        if len(raw) > MAX_QUEUE_BYTES:
            raise ValueError(
                f"Off-hours queue exceeds the {MAX_QUEUE_BYTES}-byte safety limit"
            )
        # A hand-edited/recovered queue with duplicate JSON keys can silently
        # change a pending signal's ticker, side, or sizing. Never execute a
        # queue whose persisted representation has ambiguous object fields.
        def unique_object_pairs(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
            obj: dict[str, Any] = {}
            for key, value in pairs:
                if key in obj:
                    raise ValueError("Duplicate key in off-hours queue JSON")
                obj[key] = value
            return obj

        data = json.loads(raw.decode("utf-8"), object_pairs_hook=unique_object_pairs)
        if not isinstance(data, list):
            raise ValueError("Off-hours queue must contain a JSON list")
        # Tolerate unknown keys: a queue file written by a different version or
        # edited by hand must not wedge every queue operation with TypeError.
        # Non-object entries are corrupt data — surface them as failed items so
        # they remain operator-visible instead of raising AttributeError.
        known_fields = {f.name for f in fields(QueuedSignal)}
        items: list[QueuedSignal] = []
        for item in data:
            if not isinstance(item, dict):
                items.append(
                    QueuedSignal(
                        signal={},
                        execute_at="",
                        created_at="",
                        status="failed",
                        failure_message="Malformed queue entry (not an object)",
                    )
                )
                continue
            record = {k: v for k, v in item.items() if k in known_fields}
            if (
                not {"signal", "execute_at", "created_at"} <= record.keys()
                or record.get("status", "pending") not in ("pending", "in_progress", "completed", "failed")
            ):
                record.setdefault("signal", {})
                record.setdefault("execute_at", "")
                record.setdefault("created_at", "")
                record.update(status="failed", failure_message="Malformed queue entry")
            items.append(QueuedSignal(**record))
        return items

    def _save(
        self,
        items: Iterable[QueuedSignal],
        *,
        reserve_failure_metadata: bool = False,
    ) -> None:
        payload = []
        for item in items:
            record = {
                "signal": item.signal,
                "execute_at": item.execute_at,
                "created_at": item.created_at,
            }
            if item.execution_context:
                record["execution_context"] = item.execution_context
            if item.status != "pending":
                record["status"] = item.status
            if item.failure_message:
                record["failure_message"] = item.failure_message
            if item.failed_at is not None:
                record["failed_at"] = item.failed_at
            payload.append(record)
        rendered = json.dumps(payload, ensure_ascii=False, indent=2).encode("utf-8")
        pending_reserve = 0
        if reserve_failure_metadata:
            pending_reserve = (
                sum(item.get("status", "pending") in {"pending", "in_progress"} for item in payload)
                * FAILURE_METADATA_RESERVE_BYTES
            )
        if len(rendered) + pending_reserve > MAX_QUEUE_BYTES:
            raise QueueCapacityError(
                "Off-hours queue would exceed the safety limit after reserving "
                "failure-quarantine metadata"
            )
        temporary_path: Path | None = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="w",
                encoding="utf-8",
                dir=self.storage_path.parent,
                prefix=f".{self.storage_path.name}.",
                suffix=".tmp",
                delete=False,
            ) as handle:
                temporary_path = Path(handle.name)
                if os.name != "nt":
                    os.chmod(temporary_path, 0o600)
                handle.write(rendered.decode("utf-8"))
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temporary_path, self.storage_path)
            fsync_parent_directory(self.storage_path)
            if os.name != "nt":
                os.chmod(self.storage_path, 0o600)
        finally:
            if temporary_path is not None and temporary_path.exists():
                temporary_path.unlink()

    @staticmethod
    def _identities(item: QueuedSignal) -> set[str]:
        context = item.execution_context
        if not isinstance(context, dict):
            return set()
        identities = set()
        for key in ("queue_id", "original_queue_id"):
            stored_id = context.get(key)
            if isinstance(stored_id, str) and stored_id:
                identities.add(stored_id)
        if item.signal and isinstance(item.signal, dict):
            # Rows written before canonical identity was introduced used the
            # entire raw delivery. Match them across transport-only changes.
            scope = {key: value for key, value in context.items() if key != "queue_id"}
            try:
                identities.add(_queue_identity(item.signal, scope))
            except (TypeError, ValueError):
                pass  # The persisted scope is malformed.
        return identities

    def find(self, signal: SignalMessage, execution_context: dict[str, Any]) -> QueuedSignal | None:
        """Find a durable queue entry for a redelivery headed to live dispatch."""
        queue_id = _queue_identity(signal.raw, execution_context)
        with FileLock(self.lock_path):
            return self._find(self._load(), queue_id)

    def _find(self, items: list[QueuedSignal], queue_id: str) -> QueuedSignal | None:
        for item in items:
            if queue_id in self._identities(item):
                # The rename may be visible after its directory sync failed.
                # Make it durable before acknowledging a delivery.
                fsync_parent_directory(self.storage_path)
                return item
        return None

    def enqueue(
        self, signal: SignalMessage, execution_context: dict[str, Any] | None = None
    ) -> QueuedSignal:
        context = dict(execution_context or {})
        context.setdefault("strategy", None)
        context["queue_id"] = _queue_identity(signal.raw, context)
        with FileLock(self.lock_path):
            items = self._load()
            existing = self._find(items, context["queue_id"])
            if existing is not None:
                return existing
            queued_signal = QueuedSignal.from_signal(signal, context)
            items.append(queued_signal)
            self._save(items, reserve_failure_metadata=True)
        return queued_signal

    def drain_due(
        self,
        executor: Callable[[dict], bool | None | QueueExecutionResult],
        *,
        now: datetime | None = None,
    ) -> int:
        with FileLock(self.drain_lock_path):
            current = now or datetime.now(timezone.utc)
            with FileLock(self.lock_path):
                loaded_items = self._load()
                due: list[QueuedSignal] = []
                changed = False
                for index, item in enumerate(loaded_items):
                    if item.status == "in_progress":
                        # The drain lock proves there is no active owner. The
                        # broker outcome is unknown, so never replay this claim.
                        loaded_items[index] = replace(
                            item, status="failed",
                            failure_message="Interrupted submission; operator reconciliation required",
                            failed_at=current.isoformat(),
                        )
                        changed = True
                        continue
                    if item.status != "pending":
                        continue
                    try:
                        execute_at = datetime.fromisoformat(item.execute_at)
                    except (TypeError, ValueError):
                        execute_at = None
                    if execute_at is None or execute_at.tzinfo is None:
                        loaded_items[index] = replace(
                            item, status="failed",
                            failure_message=_safe_failure_message(
                                f"Malformed execute_at timestamp: {item.execute_at!r}"
                            ),
                            failed_at=current.isoformat(),
                        )
                        changed = True
                    elif execute_at <= current:
                        due.append(item)
                if changed:
                    self._save(loaded_items)

            processed = 0
            for item in due:
                identities = self._identities(item)
                claim = replace(item, status="in_progress")
                with FileLock(self.lock_path):
                    items = self._load()
                    index = items.index(item)
                    if identities and any(
                        other.status in {"completed", "failed"}
                        and identities.intersection(self._identities(other))
                        for other in items
                    ):
                        # Legacy files can contain multiple deliveries of the
                        # same signal; a terminal record fences the duplicates.
                        del items[index]
                        self._save(items)
                        continue
                    items[index] = claim
                    self._save(items)

                try:
                    if not isinstance(item.signal, dict):
                        raise ValueError("Queued signal must be an object")
                    payload = dict(item.signal)
                    parse_signal_payload(payload)
                    if not isinstance(item.execution_context, dict):
                        raise ValueError("Queued execution context must be an object")
                    context = dict(item.execution_context)
                    created_at = datetime.fromisoformat(item.created_at)
                    if created_at.tzinfo is None:
                        raise ValueError("Queued signal is missing a timezone-aware enqueue time")
                    context["enqueued_at"] = item.created_at
                    payload[QUEUE_CONTEXT_KEY] = context
                    outcome = executor(payload)
                except Exception as exc:  # isolate poison queue items
                    outcome = QueueExecutionResult(
                        "failed", f"{type(exc).__name__}: {str(exc)[:1024]}",
                    )

                with FileLock(self.lock_path):
                    items = self._load()
                    index = items.index(claim)
                    if outcome is False or (
                        isinstance(outcome, QueueExecutionResult) and outcome.disposition == "deferred"
                    ):
                        # Deferral asserts no order was submitted, or the
                        # executor durably fenced every already-submitted leg.
                        items[index] = item
                    elif isinstance(outcome, QueueExecutionResult) and outcome.disposition == "failed":
                        items[index] = replace(
                            claim, status="failed",
                            failure_message=_safe_failure_message(outcome.message),
                            failed_at=current.isoformat(),
                        )
                    else:
                        # Keep a compact receipt so a late enqueue retry stays
                        # idempotent even after the original payload is gone.
                        context = dict(item.execution_context)
                        context.pop("queue_id", None)
                        queue_id = _queue_identity(item.signal, context)
                        supplied_id = item.execution_context.get("queue_id")
                        receipt_context = {"queue_id": queue_id}
                        if isinstance(supplied_id, str) and supplied_id != queue_id:
                            receipt_context["original_queue_id"] = supplied_id
                        items[index] = replace(
                            claim, signal={}, execution_context=receipt_context, status="completed",
                        )
                        processed += 1
                    self._save(items)
            return processed

    def pending_count(self) -> int:
        with FileLock(self.lock_path):
            return sum(item.status == "pending" for item in self._load())

    def failed_count(self) -> int:
        with FileLock(self.lock_path):
            return sum(item.status == "failed" for item in self._load())


OffHoursQueue = OffHoursOrderQueue
