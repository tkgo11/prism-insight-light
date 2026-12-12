from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from threading import Barrier, Event
from types import SimpleNamespace

import pytest

from trading import kis_auth as ka


@pytest.fixture
def token_clock(monkeypatch, tmp_path):
    class Clock(datetime):
        wall = datetime.now(ka.KIS_TOKEN_EXPIRY_TZ).replace(microsecond=0)
        monotonic = 10_000

        @classmethod
        def now(cls, tz=None):
            return cls.wall.astimezone(tz) if tz is not None else cls.wall.replace(tzinfo=None)

    monkeypatch.setattr(ka, "datetime", Clock)
    monkeypatch.setattr(ka, "time", SimpleNamespace(monotonic=lambda: Clock.monotonic))
    monkeypatch.setattr(ka, "config_root", str(tmp_path))
    monkeypatch.setattr(ka, "_TRENV", None)
    monkeypatch.setattr(ka, "_CURRENT_AUTH_CONTEXT", {})
    return Clock


def _token_response(clock, token, lifetime):
    return {
        "access_token": token,
        "access_token_token_expired": (clock.wall + timedelta(seconds=lifetime)).strftime(
            "%Y-%m-%d %H:%M:%S"
        ),
    }


def test_late_expired_response_does_not_replace_a_fresh_token(token_clock, monkeypatch):
    tokens = iter(["initial-token", "refreshed-token", "duplicate-refresh-token"])
    monkeypatch.setattr(
        ka, "_request_token_with_retry",
        lambda *args: _token_response(token_clock, next(tokens), 3600),
    )
    ka.auth(svr="vps")
    old_requests = Barrier(2)
    first_finished = Event()
    sent = []

    def request(url, headers, params, *, postFlag):
        token = headers["authorization"]
        sent.append(token)
        if token == "Bearer initial-token":
            old_requests.wait(timeout=5)
            if params["late"]:
                assert first_finished.wait(timeout=5)
            body = {"rt_cd": "1", "msg_cd": ka.KIS_EXPIRED_TOKEN_ERROR_CODE}
        else:
            body = {"rt_cd": "0"}
        return SimpleNamespace(status_code=200, headers={}, json=lambda: body)

    monkeypatch.setattr(ka, "_request_once", request)

    def fetch(late):
        result = ka._url_fetch("/offline", "", "", {"late": late})
        if not late:
            first_finished.set()
        return result.isOK()

    with ThreadPoolExecutor(max_workers=2) as executor:
        first = executor.submit(fetch, False)
        second = executor.submit(fetch, True)
        assert first.result() and second.result()

    assert sent.count("Bearer refreshed-token") == 2
    assert ka.read_token(ka._CURRENT_AUTH_CONTEXT["token_account_key"]) == "refreshed-token"


def test_refresh_margin_failure_fails_closed_and_next_call_recovers(token_clock, monkeypatch):
    replies = iter([
        _token_response(token_clock, "initial-token", 600),
        ka.TokenRequestError("upstream unavailable"),
        _token_response(token_clock, "recovered-token", 3600),
    ])

    def request(*args):
        reply = next(replies)
        if isinstance(reply, Exception):
            raise reply
        return reply

    monkeypatch.setattr(ka, "_request_token_with_retry", request)
    ka.auth(svr="vps")
    token_clock.wall += timedelta(seconds=590)
    token_clock.monotonic += 590
    with pytest.raises(ka.TokenRequestError, match="unavailable"):
        ka.reAuth(svr="vps")
    with pytest.raises(ka.TokenRequestError, match="cooling down"):
        ka.reAuth(svr="vps")
    token_clock.wall += timedelta(seconds=10)
    token_clock.monotonic += 10
    ka.reAuth(svr="vps")
    assert ka.getTREnv().my_token == "recovered-token"


def test_wall_clock_rollback_does_not_extend_persisted_token(token_clock, monkeypatch):
    tokens = iter(["before-rollback-token", "after-rollback-token"])
    monkeypatch.setattr(
        ka, "_request_token_with_retry",
        lambda *args: _token_response(token_clock, next(tokens), 3600),
    )
    ka.auth(svr="vps")
    token_clock.wall -= timedelta(minutes=15)
    token_clock.monotonic += 3601

    # Force a fresh environment to verify the persisted lifetime across restart.
    monkeypatch.setattr(ka, "_TRENV", None)
    ka.auth(svr="vps")
    assert ka.getTREnv().my_token == "after-rollback-token"


def test_short_broker_token_cannot_cause_an_expiry_boundary_storm(token_clock, monkeypatch):
    calls = []

    def request(*args):
        calls.append(None)
        return _token_response(token_clock, "short-token-value", 2 if len(calls) == 1 else 3600)

    monkeypatch.setattr(ka, "_request_token_with_retry", request)
    for _ in range(3):
        with pytest.raises(ka.TokenRequestError):
            ka.auth(svr="vps")
    assert len(calls) == 1

    token_clock.wall += timedelta(seconds=10)
    token_clock.monotonic += 10
    ka.auth(svr="vps")
    assert len(calls) == 2


def _refresh_worker(config_root, observed, first_finished, results, *, late):
    ka.config_root = config_root

    def request(*args):
        results.put("issued")
        return _token_response(
            SimpleNamespace(wall=datetime.now(ka.KIS_TOKEN_EXPIRY_TZ)),
            "late-process-token" if late else "first-process-token", 3600,
        )

    ka._request_token_with_retry = request
    ka.auth(svr="vps")

    def fetch(url, headers, params, *, postFlag):
        token = headers["authorization"]
        if token == "Bearer initial-token":
            observed.wait(timeout=5)
            if late:
                assert first_finished.wait(timeout=5)
            body = {"rt_cd": "1", "msg_cd": ka.KIS_EXPIRED_TOKEN_ERROR_CODE}
        else:
            body = {"rt_cd": "0"}
        return SimpleNamespace(status_code=200, headers={}, json=lambda: body)

    ka._request_once = fetch
    response = ka._url_fetch("/offline", "", "", {})
    if not late:
        first_finished.set()
    results.put((response.isOK(), ka.getTREnv().my_token))


def test_late_rejection_in_another_process_reuses_the_new_token(tmp_path, monkeypatch):
    import multiprocessing

    monkeypatch.setattr(ka, "config_root", str(tmp_path))
    monkeypatch.setattr(ka, "_TRENV", None)
    monkeypatch.setattr(ka, "_CURRENT_AUTH_CONTEXT", {})
    clock = SimpleNamespace(wall=datetime.now(ka.KIS_TOKEN_EXPIRY_TZ))
    monkeypatch.setattr(
        ka, "_request_token_with_retry", lambda *args: _token_response(clock, "initial-token", 3600),
    )
    ka.auth(svr="vps")
    ctx = multiprocessing.get_context("spawn")
    results = ctx.Queue()
    observed = ctx.Barrier(2)
    first_finished = ctx.Event()
    workers = [
        ctx.Process(
            target=_refresh_worker, args=(str(tmp_path), observed, first_finished, results),
            kwargs={"late": late},
        )
        for late in (False, True)
    ]
    try:
        for worker in workers:
            worker.start()
        for worker in workers:
            worker.join(timeout=5)
        assert [worker.exitcode for worker in workers] == [0, 0]
        messages = [results.get(timeout=2) for _ in range(3)]
        assert messages.count("issued") == 1
        assert messages.count((True, "first-process-token")) == 2
        assert ka.read_token(ka._CURRENT_AUTH_CONTEXT["token_account_key"]) == "first-process-token"
    finally:
        for worker in workers:
            if worker.is_alive():
                worker.terminate()
                worker.join()
        results.close()


@pytest.mark.parametrize("market", ["KR", "US"])
def test_trader_reactivation_refreshes_before_broker_request(token_clock, monkeypatch, market):
    from trading.domestic import DomesticStockTrading
    from trading.us import USStockTrading

    trader_class = DomesticStockTrading if market == "KR" else USStockTrading
    tokens = iter(["original-trader-token", "refreshed-trader-token"])
    monkeypatch.setattr(
        ka, "_request_token_with_retry",
        lambda *args: _token_response(token_clock, next(tokens), 600),
    )
    trader = trader_class.__new__(trader_class)
    trader.env = "vps"
    trader.trenv = ka.authenticate_and_get_env(svr=trader.env)
    trader.account_key = ka._CURRENT_AUTH_CONTEXT["token_account_key"]

    token_clock.wall += timedelta(seconds=590)
    token_clock.monotonic += 590

    def request(url, headers, params, *, postFlag):
        assert headers["authorization"] == "Bearer refreshed-trader-token"
        return SimpleNamespace(status_code=200, headers={}, json=lambda: {"rt_cd": "0"})

    monkeypatch.setattr(ka, "_request_once", request)
    assert trader._request("/offline", "", {}).isOK()
    assert trader.trenv.my_token == "refreshed-trader-token"


def test_late_response_retries_with_original_account_without_switching_active_account(
    token_clock, monkeypatch,
):
    tokens = iter(["initial-kr-token", "current-us-token", "refreshed-kr-token"])
    monkeypatch.setattr(
        ka, "_request_token_with_retry",
        lambda *args: _token_response(token_clock, next(tokens), 3600),
    )
    ka.auth(svr="vps", account_name="bootstrap-demo-kr")
    sent = []

    def request(url, headers, params, *, postFlag):
        sent.append(headers["authorization"])
        if len(sent) == 1:
            # Another request selects a different account while the original
            # broker call is awaiting its response.
            ka.auth(svr="vps", account_name="bootstrap-demo-us")
            body = {"rt_cd": "1", "msg_cd": ka.KIS_EXPIRED_TOKEN_ERROR_CODE}
        else:
            body = {"rt_cd": "0"}
        return SimpleNamespace(status_code=200, headers={}, json=lambda: body)

    monkeypatch.setattr(ka, "_request_once", request)
    assert ka._url_fetch("/offline", "", "", {}).isOK()
    assert sent == ["Bearer initial-kr-token", "Bearer refreshed-kr-token"]
    assert ka.getTREnv().my_token == "current-us-token"
