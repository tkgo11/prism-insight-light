from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
import json
from threading import Event

import pytest

from trading import off_hours_queue
from trading.off_hours_queue import OffHoursOrderQueue
from trading.schema import parse_signal_payload


OPEN = datetime(2030, 1, 2, tzinfo=timezone.utc)


class Interrupted(BaseException):
    """Simulate process loss without running an exception handler for the order."""


@pytest.fixture
def queue(tmp_path, monkeypatch):
    monkeypatch.setattr(off_hours_queue, "next_market_open", lambda market: OPEN)
    return OffHoursOrderQueue(tmp_path / "queue.json")


def _signal(**fields):
    return parse_signal_payload(
        {"type": "BUY", "ticker": "005930", "market": "KR", "price": 82000, **fields}
    )


def test_redelivery_after_durable_enqueue_and_drain_is_still_deduplicated(queue, monkeypatch):
    save = queue._save

    def lose_ack(*args, **kwargs):
        save(*args, **kwargs)
        raise Interrupted

    with monkeypatch.context() as patch:
        patch.setattr(queue, "_save", lose_ack)
        with pytest.raises(Interrupted):
            queue.enqueue(_signal(signal_id="buy-1", delivery_attempt=1))

    recovered = OffHoursOrderQueue(queue.storage_path)
    orders = []
    assert recovered.drain_due(orders.append, now=OPEN) == 1
    recovered.enqueue(_signal(signal_id="buy-1", delivery_attempt=2))
    assert recovered.drain_due(orders.append, now=OPEN) == 0
    assert len(orders) == 1


def test_waiting_drainer_never_resubmits_after_first_worker_interrupts(queue):
    queue.enqueue(_signal())
    submitted = Event()
    second_started = Event()
    orders = []

    def first_executor(payload):
        orders.append(payload)
        submitted.set()
        assert second_started.wait(timeout=5)
        raise Interrupted

    def drain_second():
        assert submitted.wait(timeout=5)
        second_started.set()
        return OffHoursOrderQueue(queue.storage_path).drain_due(orders.append, now=OPEN)

    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(queue.drain_due, first_executor, now=OPEN)
        second = pool.submit(drain_second)
        with pytest.raises(Interrupted):
            first.result()
        assert second.result() == 0

    assert len(orders) == 1
    assert queue.failed_count() == 1
    assert "reconciliation" in queue._load()[0].failure_message


def test_drain_reports_payload_that_no_longer_validates(queue):
    queue.enqueue(_signal())
    data = json.loads(queue.storage_path.read_text(encoding="utf-8"))
    data[0]["signal"]["ticker"] = ""
    queue.storage_path.write_text(json.dumps(data), encoding="utf-8")
    orders = []

    assert queue.drain_due(orders.append, now=OPEN + timedelta(seconds=1)) == 0
    assert orders == []
    assert queue.failed_count() == 1
    assert "ticker" in queue._load()[0].failure_message.lower()


def test_enqueue_does_not_acknowledge_an_unsynced_retry(queue, monkeypatch):
    sync = off_hours_queue.fsync_parent_directory

    def fail_sync(path):
        raise OSError("directory sync failed")

    monkeypatch.setattr(off_hours_queue, "fsync_parent_directory", fail_sync)
    with pytest.raises(OSError, match="directory sync failed"):
        queue.enqueue(_signal())
    with pytest.raises(OSError, match="directory sync failed"):
        OffHoursOrderQueue(queue.storage_path).enqueue(_signal())

    monkeypatch.setattr(off_hours_queue, "fsync_parent_directory", sync)
    recovered = OffHoursOrderQueue(queue.storage_path)
    recovered.enqueue(_signal())
    assert recovered.pending_count() == 1


def test_truncated_payload_is_reported_without_blocking_other_orders(queue):
    queue.enqueue(_signal(signal_id="buy-1"))
    queue.enqueue(_signal(signal_id="buy-2"))
    data = json.loads(queue.storage_path.read_text(encoding="utf-8"))
    del data[0]["signal"]
    queue.storage_path.write_text(json.dumps(data), encoding="utf-8")
    orders = []

    assert queue.drain_due(orders.append, now=OPEN) == 1
    assert [payload["signal_id"] for payload in orders] == ["buy-2"]
    assert queue.failed_count() == 1
