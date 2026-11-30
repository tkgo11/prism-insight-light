import threading
import os
import re
import time
from pathlib import Path

import pytest

from trading import kis_auth as ka
from trading.execution_outcome import rejection_is_ambiguous


def _patch_cfg(monkeypatch, cfg):
    monkeypatch.setattr(ka, "_cfg", cfg, raising=False)
    monkeypatch.setattr(
        ka,
        "DEFAULT_PRODUCT_CODE",
        str(cfg.get("default_product_code", cfg.get("my_prod", "01"))),
        raising=False,
    )
    monkeypatch.setattr(
        ka,
        "DEFAULT_BUY_AMOUNT_KRW",
        int(cfg.get("default_unit_amount", 0) or 0),
        raising=False,
    )
    monkeypatch.setattr(
        ka,
        "DEFAULT_BUY_AMOUNT_USD",
        float(cfg.get("default_unit_amount_usd", 0) or 0),
        raising=False,
    )
    monkeypatch.setattr(
        ka,
        "DEFAULT_BUY_PERCENT_KRW",
        ka.normalize_percent(cfg.get("default_unit_asset_percent")),
        raising=False,
    )
    monkeypatch.setattr(
        ka,
        "DEFAULT_BUY_PERCENT_USD",
        ka.normalize_percent(cfg.get("default_unit_asset_percent_usd")),
        raising=False,
    )


def _base_cfg():
    return {
        "default_product_code": "01",
        "default_unit_amount": 100000,
        "default_unit_amount_usd": 250.0,
        "my_prod": "01",
    }


def test_get_configured_accounts_normalizes_filters_and_preserves_overrides(monkeypatch):
    cfg = _base_cfg()
    cfg["accounts"] = [
        {
            "name": "kr-demo",
            "mode": "demo",
            "account": "11112222",
            "product": "01",
            "market": "kr",
            "buy_amount_krw": 77777,
        },
        {
            "name": "us-demo-primary",
            "mode": "demo",
            "account": "33334444",
            "product": "01",
            "market": "us",
            "primary": True,
            "buy_amount_usd": 123.45,
        },
        {
            "name": "us-real",
            "mode": "real",
            "account": "55556666",
            "product": "01",
            "market": "us",
        },
    ]
    _patch_cfg(monkeypatch, cfg)

    us_demo_accounts = ka.get_configured_accounts(svr="demo", market="us")

    assert [account["name"] for account in us_demo_accounts] == ["us-demo-primary"]
    assert us_demo_accounts[0]["svr"] == "vps"
    assert us_demo_accounts[0]["account_key"] == "vps:33334444:01"
    assert us_demo_accounts[0]["primary"] is True
    assert us_demo_accounts[0]["buy_amount_usd"] == 123.45
    assert us_demo_accounts[0]["buy_percent_usd"] is None


def test_get_configured_accounts_does_not_cross_market_fallback(monkeypatch):
    cfg = _base_cfg()
    cfg["accounts"] = [
        {
            "name": "kr-demo",
            "mode": "demo",
            "account": "11112222",
            "product": "01",
            "market": "kr",
        }
    ]
    _patch_cfg(monkeypatch, cfg)

    assert ka.get_configured_accounts(svr="demo", market="us") == []


@pytest.mark.parametrize("market", ["kr", "us"])
def test_disabled_explicit_accounts_cannot_reactivate_legacy_account(monkeypatch, market):
    cfg = _base_cfg()
    cfg.update({
        "my_paper_stock": "12345678",
        "accounts": [{"name": "disabled", "mode": "demo", "account": "11112222",
                      "market": "all", "primary": True, "enabled": False}],
    })
    _patch_cfg(monkeypatch, cfg)

    assert ka.get_configured_accounts(svr="demo", market=market, primary_only=True) == []
    assert ka.get_configured_accounts(svr="demo", market=market) == []
    assert [a["name"] for a in ka.get_configured_accounts(include_disabled=True)] == ["disabled"]
    with pytest.raises(ValueError):
        ka.resolve_account("demo", market=market)


def test_get_configured_accounts_supports_legacy_fallback(monkeypatch):
    cfg = _base_cfg()
    cfg.update(
        {
            "my_acct_stock": "87654321",
            "my_paper_stock": "12345678",
            "my_prod": "01",
        }
    )
    _patch_cfg(monkeypatch, cfg)

    with pytest.warns(DeprecationWarning):
        accounts = ka.get_configured_accounts()

    assert [account["name"] for account in accounts] == [
        "legacy-real-stock",
        "legacy-demo-stock",
    ]
    assert accounts[0]["market"] == "all"
    assert accounts[0]["primary"] is True
    assert accounts[0]["buy_amount_krw"] == 100000
    assert accounts[0]["buy_amount_usd"] == 250.0
    assert accounts[0]["buy_percent_krw"] is None
    assert accounts[0]["buy_percent_usd"] is None
    assert accounts[1]["account_key"] == "vps:12345678:01"


def test_get_configured_accounts_preserves_percent_sizing(monkeypatch):
    cfg = _base_cfg()
    cfg.update({"default_unit_asset_percent": 1.5, "default_unit_asset_percent_usd": 2.5})
    cfg["accounts"] = [
        {
            "name": "kr-demo",
            "mode": "demo",
            "account": "11112222",
            "product": "01",
            "market": "kr",
            "buy_percent_krw": 3.0,
        },
        {
            "name": "us-demo",
            "mode": "demo",
            "account": "33334444",
            "product": "01",
            "market": "us",
        },
    ]
    _patch_cfg(monkeypatch, cfg)

    kr_account = ka.get_configured_accounts(svr="demo", market="kr")[0]
    us_account = ka.get_configured_accounts(svr="demo", market="us")[0]

    assert kr_account["buy_percent_krw"] == 3.0
    assert kr_account["buy_percent_usd"] == 2.5
    assert us_account["buy_percent_krw"] == 1.5
    assert us_account["buy_percent_usd"] == 2.5


def test_resolve_account_prefers_primary_then_first(monkeypatch):
    cfg = _base_cfg()
    cfg["accounts"] = [
        {
            "name": "first-us",
            "mode": "demo",
            "account": "10000001",
            "product": "01",
            "market": "us",
        },
        {
            "name": "primary-us",
            "mode": "demo",
            "account": "10000002",
            "product": "01",
            "market": "us",
            "primary": True,
        },
    ]
    _patch_cfg(monkeypatch, cfg)

    primary = ka.resolve_account(svr="vps", market="us")
    assert primary["name"] == "primary-us"

    cfg["accounts"][1]["primary"] = False
    _patch_cfg(monkeypatch, cfg)

    fallback = ka.resolve_account(svr="vps", market="us")
    assert fallback["name"] == "first-us"


def test_resolve_account_supports_account_key(monkeypatch):
    cfg = _base_cfg()
    cfg["accounts"] = [
        {
            "name": "acct-a",
            "mode": "demo",
            "account": "11110000",
            "product": "01",
            "market": "kr",
        },
        {
            "name": "acct-b",
            "mode": "demo",
            "account": "22220000",
            "product": "01",
            "market": "kr",
        },
    ]
    _patch_cfg(monkeypatch, cfg)

    resolved = ka.resolve_account(
        svr="vps",
        product="01",
        account_key="vps:22220000:01",
        market="kr",
    )

    assert resolved["name"] == "acct-b"
    assert resolved["account"] == "22220000"


def test_resolve_account_rejects_ambiguous_account_name(monkeypatch):
    cfg = _base_cfg()
    cfg["accounts"] = [
        {
            "name": "duplicate",
            "mode": "demo",
            "account": "11110000",
            "product": "01",
            "market": "us",
        },
        {
            "name": "duplicate",
            "mode": "demo",
            "account": "22220000",
            "product": "01",
            "market": "us",
        },
    ]
    _patch_cfg(monkeypatch, cfg)

    with pytest.raises(ValueError, match="ambiguous.*unique account names"):
        ka.resolve_account(
            svr="vps",
            product="01",
            account_name="duplicate",
            market="us",
        )


def test_authenticate_and_get_env_captures_each_account_atomically(monkeypatch):
    current_account = {"value": None}
    captured = {}

    def fake_auth(*, account_key, **kwargs):
        current_account["value"] = account_key
        time.sleep(0.02)

    monkeypatch.setattr(ka, "auth", fake_auth)
    monkeypatch.setattr(ka, "getTREnv", lambda: current_account["value"])

    def worker(account_key):
        captured[account_key] = ka.authenticate_and_get_env(account_key=account_key)

    threads = [
        threading.Thread(target=worker, args=(account_key,))
        for account_key in ("account-a", "account-b")
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=1)

    assert captured == {
        "account-a": "account-a",
        "account-b": "account-b",
    }


def test_get_configured_accounts_rejects_unknown_mode(monkeypatch):
    _patch_cfg(monkeypatch, _base_cfg())

    with pytest.raises(ValueError, match="Unknown server mode"):
        ka.get_configured_accounts(svr="staging")


def test_get_configured_accounts_rejects_too_many_accounts(monkeypatch):
    cfg = _base_cfg()
    cfg["accounts"] = [
        {
            "name": f"acct-{index}",
            "mode": "demo",
            "account": f"{10000000 + index}",
            "product": "01",
            "market": "kr",
        }
        for index in range(11)
    ]
    _patch_cfg(monkeypatch, cfg)

    with pytest.raises(ValueError, match="Too many accounts configured"):
        ka.get_configured_accounts()

class _FakeResponse:
    def __init__(self, status_code, payload):
        self.status_code = status_code
        self._payload = payload
        self.text = payload if isinstance(payload, str) else __import__("json").dumps(payload, ensure_ascii=False)
        self.headers = {}

    def json(self):
        if isinstance(self._payload, str):
            return __import__("json").loads(self._payload)
        return self._payload


def test_url_fetch_retries_kis_query_rate_limit_then_succeeds(monkeypatch):
    calls = []
    sleeps = []

    class Env:
        my_url = "https://example.com"

    monkeypatch.setattr(ka, "getTREnv", lambda: Env())
    monkeypatch.setattr(ka, "_getBaseHeader", lambda: {})
    monkeypatch.setattr(ka, "isPaperTrading", lambda: False)
    monkeypatch.setattr(ka, "KIS_RATE_LIMIT_RETRY_ATTEMPTS", 3)
    monkeypatch.setattr(ka, "KIS_RATE_LIMIT_RETRY_BASE_SECONDS", 0.25)
    monkeypatch.setattr(ka, "KIS_RATE_LIMIT_RETRY_MAX_SECONDS", 1.0)
    monkeypatch.setattr(ka.time, "sleep", lambda seconds: sleeps.append(seconds))

    def fake_get(url, headers, params, **kwargs):
        calls.append((url, headers, params))
        if len(calls) == 1:
            return _FakeResponse(
                500,
                {
                    "rt_cd": "1",
                    "msg_cd": "EGW00201",
                    "msg1": "원장에서 허용 가능한 초당 거래건수를 초과하였습니다.",
                },
            )
        return _FakeResponse(200, {"rt_cd": "0", "msg_cd": "0", "msg1": "OK", "output": {}})

    monkeypatch.setattr(ka.requests, "get", fake_get)

    response = ka._url_fetch("/uapi/test", "TTTC8434R", "", {"PDNO": "085620"})

    assert response.isOK()
    assert len(calls) == 2
    assert sleeps == [0.25]


@pytest.mark.parametrize(
    ("status_code", "error_code", "message"),
    [
        (500, "EGW00201", "request rate limit exceeded"),
        (500, "EGW00215", "ledger request rate limit exceeded"),
        (429, "EGW00201", "gateway timeout"),
        (503, "EGW00123", "expired"),
        (200, "EGW00201", "gateway timeout"),
    ],
)
def test_url_fetch_preserves_ambiguous_order_response_without_replaying(
    monkeypatch, status_code, error_code, message,
):
    calls = []
    sleeps = []
    refreshes = []

    class Env:
        my_url = "https://example.com"

    monkeypatch.setattr(ka, "getTREnv", lambda: Env())
    monkeypatch.setattr(ka, "_getBaseHeader", lambda: {})
    monkeypatch.setattr(ka, "isPaperTrading", lambda: False)
    monkeypatch.setattr(ka, "KIS_RATE_LIMIT_RETRY_ATTEMPTS", 3)
    monkeypatch.setattr(ka, "KIS_RATE_LIMIT_RETRY_BASE_SECONDS", 0.25)
    monkeypatch.setattr(ka, "KIS_RATE_LIMIT_RETRY_MAX_SECONDS", 1.0)
    monkeypatch.setattr(ka.time, "sleep", lambda seconds: sleeps.append(seconds))
    monkeypatch.setattr(ka, "_refresh_after_expired_token_response", lambda: refreshes.append(True))

    def fake_post(url, headers, data, **kwargs):
        calls.append((url, headers, data))
        if len(calls) == 1:
            return _FakeResponse(
                status_code,
                {
                    "rt_cd": "1",
                    "msg_cd": error_code,
                    "msg1": message,
                },
            )
        return _FakeResponse(200, {"rt_cd": "0", "msg_cd": "0", "msg1": "OK", "output": {}})

    monkeypatch.setattr(ka.requests, "post", fake_post)

    response = ka._url_fetch("/uapi/test", "TTTC0012U", "", {"PDNO": "085620"}, postFlag=True)

    assert rejection_is_ambiguous(response)
    assert len(calls) == 1
    assert sleeps == []
    assert refreshes == []


@pytest.mark.parametrize("status_code", [200, 422])
@pytest.mark.parametrize("order_output", [
    {"output": [{"ODNO": "00001234"}]},
    {"output": {"nested": {"ODNO": "00001234"}}},
    {"output": []},
    {"output": "unexpected"},
    {"Output": {"ODNO": "00001234"}},
    {"output1": [{"ODNO": "00001234"}]},
    {"broker_details": {"ODNO": "00001234"}},
    {"msg1": {"ODNO": "00001234"}},
    {"ODNO": "00001234"},
    '"output":{"ODNO":"00001234"},"output":{}',
    '"rt_cd":"0","rt_cd":"1"',
])
@pytest.mark.parametrize("error_code", ["EGW00201", "EGW00123"])
def test_order_post_does_not_replay_with_ambiguous_output(
    monkeypatch, status_code, order_output, error_code,
):
    calls = []
    refreshes = []
    sleeps = []
    payload = {"rt_cd": "1", "msg_cd": error_code, "msg1": "request refused"}
    if isinstance(order_output, str):
        import json

        payload = json.dumps(payload)[:-1] + "," + order_output + "}"
    else:
        payload.update(order_output)

    def fake_post(*args, **kwargs):
        calls.append(True)
        return _FakeResponse(status_code, payload)

    monkeypatch.setattr(ka, "getTREnv", lambda: type("Env", (), {"my_url": "https://example.com"})())
    monkeypatch.setattr(ka, "_getBaseHeader", lambda: {})
    monkeypatch.setattr(ka, "isPaperTrading", lambda: False)
    monkeypatch.setattr(ka, "KIS_RATE_LIMIT_RETRY_ATTEMPTS", 2)
    monkeypatch.setattr(ka, "_refresh_after_expired_token_response", lambda: refreshes.append(True))
    monkeypatch.setattr(ka.time, "sleep", lambda _: sleeps.append(True))
    monkeypatch.setattr(ka.requests, "post", fake_post)

    response = ka._url_fetch("/uapi/test", "TTTC0012U", "", {}, postFlag=True)

    assert rejection_is_ambiguous(response)
    assert calls == [True]
    assert refreshes == []
    assert sleeps == []

def test_order_post_does_not_follow_redirects(monkeypatch):
    options = []

    def fake_post(_url, **kwargs):
        options.append(kwargs)
        return _FakeResponse(307, "redirect")

    monkeypatch.setattr(ka.requests, "post", fake_post)
    response = ka._request_once("https://example.com/order", {}, {}, postFlag=True)

    assert response.status_code == 307
    assert options[0].get("allow_redirects") is False


def test_url_fetch_stops_after_configured_rate_limit_retries(monkeypatch):
    calls = []
    sleeps = []

    class Env:
        my_url = "https://example.com"

    monkeypatch.setattr(ka, "getTREnv", lambda: Env())
    monkeypatch.setattr(ka, "_getBaseHeader", lambda: {})
    monkeypatch.setattr(ka, "isPaperTrading", lambda: False)
    monkeypatch.setattr(ka, "KIS_RATE_LIMIT_RETRY_ATTEMPTS", 2)
    monkeypatch.setattr(ka, "KIS_RATE_LIMIT_RETRY_BASE_SECONDS", 0.5)
    monkeypatch.setattr(ka, "KIS_RATE_LIMIT_RETRY_MAX_SECONDS", 1.0)
    monkeypatch.setattr(ka.time, "sleep", lambda seconds: sleeps.append(seconds))

    def fake_get(url, headers, params, **kwargs):
        calls.append((url, headers, params))
        return _FakeResponse(
            500,
            {
                "rt_cd": "1",
                "msg_cd": "EGW00201",
                "msg1": "원장에서 허용 가능한 초당 거래건수를 초과하였습니다.",
            },
        )

    monkeypatch.setattr(ka.requests, "get", fake_get)

    response = ka._url_fetch("/uapi/test", "FHKST01010100", "", {"fid_input_iscd": "085620"})

    assert not response.isOK()
    assert response.getErrorCode() == "EGW00201"
    assert len(calls) == 2
    assert sleeps == [0.5]


def test_url_fetch_does_not_retry_non_rate_limit_errors(monkeypatch):
    calls = []

    class Env:
        my_url = "https://example.com"

    monkeypatch.setattr(ka, "getTREnv", lambda: Env())
    monkeypatch.setattr(ka, "_getBaseHeader", lambda: {})
    monkeypatch.setattr(ka, "isPaperTrading", lambda: False)
    monkeypatch.setattr(ka, "KIS_RATE_LIMIT_RETRY_ATTEMPTS", 3)
    monkeypatch.setattr(ka.time, "sleep", lambda seconds: pytest.fail("unexpected retry sleep"))

    def fake_get(url, headers, params, **kwargs):
        calls.append((url, headers, params))
        return _FakeResponse(500, {"rt_cd": "1", "msg_cd": "OTHER", "msg1": "other failure"})

    monkeypatch.setattr(ka.requests, "get", fake_get)

    response = ka._url_fetch("/uapi/test", "FHKST01010100", "", {})

    assert not response.isOK()
    assert response.getErrorCode() == "OTHER"
    assert len(calls) == 1


def test_token_expiry_timestamp_is_interpreted_as_korean_local_time():
    valid_date = ka.datetime.strptime("2026-06-12 09:51:28", "%Y-%m-%d %H:%M:%S")
    now_utc = ka.datetime(2026, 6, 12, 1, 2, 3, tzinfo=ka.ZoneInfo("UTC"))

    assert ka._is_token_expired(valid_date, now=now_utc)


def test_url_fetch_refreshes_expired_token_once(monkeypatch):
    calls = []
    refreshes = []

    class Env:
        my_url = "https://example.com"

    monkeypatch.setattr(ka, "getTREnv", lambda: Env())
    monkeypatch.setattr(ka, "_getBaseHeader", lambda: {"authorization": f"Bearer token-{len(refreshes)}"})
    monkeypatch.setattr(ka, "isPaperTrading", lambda: False)
    monkeypatch.setattr(ka, "_refresh_after_expired_token_response", lambda: refreshes.append("refresh"))
    monkeypatch.setattr(ka, "KIS_RATE_LIMIT_RETRY_ATTEMPTS", 3)

    def fake_get(url, headers, params, **kwargs):
        calls.append((url, dict(headers), params))
        if len(calls) == 1:
            return _FakeResponse(
                500,
                {
                    "rt_cd": "1",
                    "msg_cd": "EGW00123",
                    "msg1": "기간이 만료된 token 입니다.",
                },
            )
        return _FakeResponse(200, {"rt_cd": "0", "msg_cd": "0", "msg1": "OK", "output": {}})

    monkeypatch.setattr(ka.requests, "get", fake_get)

    response = ka._url_fetch("/uapi/test", "TTTC8434R", "", {"CANO": "12345678"})

    assert response.isOK()
    assert len(calls) == 2
    assert refreshes == ["refresh"]
    assert calls[0][1]["authorization"] == "Bearer token-0"
    assert calls[1][1]["authorization"] == "Bearer token-1"


def test_url_fetch_expired_token_retry_works_with_single_rate_limit_attempt(monkeypatch):
    calls = []
    refreshes = []

    class Env:
        my_url = "https://example.com"

    monkeypatch.setattr(ka, "getTREnv", lambda: Env())
    monkeypatch.setattr(ka, "_getBaseHeader", lambda: {"authorization": f"Bearer token-{len(refreshes)}"})
    monkeypatch.setattr(ka, "isPaperTrading", lambda: False)
    monkeypatch.setattr(ka, "_refresh_after_expired_token_response", lambda: refreshes.append("refresh"))
    monkeypatch.setattr(ka, "KIS_RATE_LIMIT_RETRY_ATTEMPTS", 1)

    def fake_get(url, headers, params, **kwargs):
        calls.append((url, dict(headers), params))
        if len(calls) == 1:
            return _FakeResponse(500, {"rt_cd": "1", "msg_cd": "EGW00123", "msg1": "expired"})
        return _FakeResponse(200, {"rt_cd": "0", "msg_cd": "0", "msg1": "OK", "output": {}})

    monkeypatch.setattr(ka.requests, "get", fake_get)

    response = ka._url_fetch("/uapi/test", "TTTC8434R", "", {})

    assert response.isOK()
    assert refreshes == ["refresh"]
    assert len(calls) == 2


def test_refresh_after_expired_token_discards_global_token_for_legacy_auth(monkeypatch):
    discarded = []
    auth_calls = []
    monkeypatch.setattr(
        ka,
        "_CURRENT_AUTH_CONTEXT",
        {
            "svr": "vps",
            "product": "01",
            "account_name": None,
            "account_index": None,
            "account_key": "vps:12345678:01",
            "token_account_key": None,
        },
    )
    monkeypatch.setattr(ka, "_discard_saved_token", lambda account_key=None: discarded.append(account_key))
    monkeypatch.setattr(ka, "auth", lambda **kwargs: auth_calls.append(kwargs))

    ka._refresh_after_expired_token_response()

    assert discarded == [None]
    assert auth_calls == [
        {
            "svr": "vps",
            "product": "01",
            "account_name": None,
            "account_index": None,
            "account_key": "vps:12345678:01",
        }
    ]


def test_discard_saved_token_masks_account_key_in_logs(monkeypatch, tmp_path, caplog):
    account_key = "vps:12345678:01"
    token_file = tmp_path / "KIS_acct_test.token"
    token_file.write_text("token", encoding="utf-8")
    monkeypatch.setattr(ka, "_token_file_for_account", lambda value: token_file)

    with caplog.at_level("INFO"):
        ka._discard_saved_token(account_key=account_key)

    assert "12345678" not in caplog.text
    assert "vps:12****78:01" in caplog.text
    assert not token_file.exists()


def test_request_once_applies_bounded_connect_and_read_timeouts(monkeypatch):
    captured = {}

    class Response:
        status_code = 200

    def fake_get(url, **kwargs):
        captured.update(kwargs)
        return Response()

    monkeypatch.setattr(ka.requests, "get", fake_get)
    ka._request_once("https://example.com", {}, {}, postFlag=False)

    assert captured["timeout"] == ka.KIS_HTTP_TIMEOUT


@pytest.mark.parametrize("value", ["nan", "inf", "-1"])
def test_timeout_environment_parser_rejects_unsafe_values(monkeypatch, value):
    monkeypatch.setenv("TEST_KIS_TIMEOUT", value)
    with pytest.raises(ValueError):
        ka._finite_float_env("TEST_KIS_TIMEOUT", 5.0, positive=True)


def test_retry_attempt_parser_rejects_negative_values(monkeypatch):
    monkeypatch.setenv("TEST_KIS_ATTEMPTS", "-1")
    with pytest.raises(ValueError):
        ka._nonnegative_int_env("TEST_KIS_ATTEMPTS", 10)


def test_token_filename_preserves_legacy_and_secure_mode_shapes(monkeypatch, tmp_path):
    monkeypatch.setattr(ka, "config_root", str(tmp_path))

    monkeypatch.delenv("KIS_SECURE_TOKEN", raising=False)
    legacy_path = Path(ka.get_token_filename())
    assert legacy_path.parent == tmp_path
    assert re.fullmatch(r"KIS\d{8}", legacy_path.name)

    monkeypatch.setenv("KIS_SECURE_TOKEN", "true")
    secure_path = Path(ka.get_token_filename())
    assert secure_path.parent == tmp_path
    assert re.fullmatch(r"KIS_\d{8}_[0-9a-f]{8}\.token", secure_path.name)


def test_url_fetch_retries_http_200_kis_rate_limit_then_succeeds(monkeypatch):
    calls = []
    sleeps = []

    class Env:
        my_url = "https://example.com"

    monkeypatch.setattr(ka, "getTREnv", lambda: Env())
    monkeypatch.setattr(ka, "_getBaseHeader", lambda: {})
    monkeypatch.setattr(ka, "isPaperTrading", lambda: False)
    monkeypatch.setattr(ka, "KIS_RATE_LIMIT_RETRY_ATTEMPTS", 3)
    monkeypatch.setattr(ka, "KIS_RATE_LIMIT_RETRY_BASE_SECONDS", 0.25)
    monkeypatch.setattr(ka, "KIS_RATE_LIMIT_RETRY_MAX_SECONDS", 1.0)
    monkeypatch.setattr(ka.time, "sleep", lambda seconds: sleeps.append(seconds))

    def fake_get(url, headers, params, **kwargs):
        calls.append((url, headers, params))
        if len(calls) == 1:
            return _FakeResponse(
                200,
                {
                    "rt_cd": "1",
                    "msg_cd": "EGW00215",
                    "msg1": "ledger request rate limit exceeded",
                },
            )
        return _FakeResponse(200, {"rt_cd": "0", "msg_cd": "0", "msg1": "OK", "output": {}})

    monkeypatch.setattr(ka.requests, "get", fake_get)

    response = ka._url_fetch("/uapi/test", "TTTC8434R", "", {"CANO": "12345678"})

    assert response.isOK()
    assert len(calls) == 2
    assert sleeps == [0.25]


def test_url_fetch_refreshes_http_200_expired_token_then_succeeds(monkeypatch):
    calls = []
    refreshes = []

    class Env:
        my_url = "https://example.com"

    monkeypatch.setattr(ka, "getTREnv", lambda: Env())
    monkeypatch.setattr(ka, "_getBaseHeader", lambda: {"authorization": f"Bearer token-{len(refreshes)}"})
    monkeypatch.setattr(ka, "isPaperTrading", lambda: False)
    monkeypatch.setattr(ka, "_refresh_after_expired_token_response", lambda: refreshes.append("refresh"))
    monkeypatch.setattr(ka, "KIS_RATE_LIMIT_RETRY_ATTEMPTS", 1)

    def fake_get(url, headers, params, **kwargs):
        calls.append((url, dict(headers), params))
        if len(calls) == 1:
            return _FakeResponse(200, {"rt_cd": "1", "msg_cd": "EGW00123", "msg1": "expired"})
        return _FakeResponse(200, {"rt_cd": "0", "msg_cd": "0", "msg1": "OK", "output": {}})

    monkeypatch.setattr(ka.requests, "get", fake_get)

    response = ka._url_fetch("/uapi/test", "TTTC8434R", "", {"CANO": "12345678"})

    assert response.isOK()
    assert refreshes == ["refresh"]
    assert len(calls) == 2
    assert calls[0][1]["authorization"] == "Bearer token-0"
    assert calls[1][1]["authorization"] == "Bearer token-1"


def test_global_token_scan_ignores_per_account_files(monkeypatch, tmp_path):
    """A global read_token must never load another account's KIS_acct token."""
    from datetime import datetime, timedelta
    import hashlib

    monkeypatch.setattr(ka, "config_root", str(tmp_path))
    monkeypatch.setattr(ka, "token_tmp", str(tmp_path / "KIS.token"))

    account_key = "vps:12345678:01"
    expiry = (datetime.now(ka.KIS_TOKEN_EXPIRY_TZ) + timedelta(hours=1)).strftime(
        "%Y-%m-%d %H:%M:%S"
    )
    ka.save_token("account-token-value", expiry, account_key=account_key)
    account_hash = hashlib.sha256(account_key.encode()).hexdigest()[:8]
    assert (tmp_path / f"KIS_acct_{account_hash}.token").exists()

    # Global read must not see the per-account file.
    assert ka.read_token() is None
    assert ka.read_token(account_key=account_key) == "account-token-value"


def test_global_token_discard_and_cleanup_spare_per_account_files(monkeypatch, tmp_path):
    """Global token cleanup must not touch KIS_acct_* files."""
    from datetime import datetime, timedelta
    import hashlib

    monkeypatch.setattr(ka, "config_root", str(tmp_path))
    monkeypatch.setattr(ka, "token_tmp", str(tmp_path / "KIS20990101"))

    account_key = "vps:12345678:01"
    expiry = (datetime.now(ka.KIS_TOKEN_EXPIRY_TZ) + timedelta(hours=1)).strftime(
        "%Y-%m-%d %H:%M:%S"
    )
    ka.save_token("account-token-value", expiry, account_key=account_key)
    account_hash = hashlib.sha256(account_key.encode()).hexdigest()[:8]
    acct_file = tmp_path / f"KIS_acct_{account_hash}.token"
    assert acct_file.exists()

    ka._discard_saved_token()
    assert acct_file.exists()

    # Age the file beyond the 1-day cleanup horizon.
    old = time.time() - 3 * 86400
    os.utime(acct_file, (old, old))
    ka.cleanup_old_tokens()
    assert acct_file.exists()


def test_auth_keys_token_files_by_resolved_account(monkeypatch, tmp_path):
    """auth(account_name=...) must read/save the per-account token, not global."""
    cfg = _base_cfg()
    cfg.update(
        {
            "paper_app": "PSVTdemokey123456",
            "paper_sec": "demosecret",
            "vps": "https://vps.example.com",
            "vops": "wss://vps.example.com",
            "my_htsid": "hts",
        }
    )
    cfg["accounts"] = [
        {
            "name": "acct-a",
            "mode": "demo",
            "account": "11110000",
            "product": "01",
            "market": "kr",
        },
        {
            "name": "acct-b",
            "mode": "demo",
            "account": "22220000",
            "product": "01",
            "market": "kr",
        },
    ]
    _patch_cfg(monkeypatch, cfg)
    monkeypatch.setattr(ka, "config_root", str(tmp_path))
    monkeypatch.setattr(ka, "token_tmp", str(tmp_path / "KIS20990101"))

    captured = {}

    def fake_request(url, params, headers):
        return {"access_token": "new-token-value-1234", "access_token_token_expired": "2099-01-01 00:00:00"}

    monkeypatch.setattr(ka, "_request_token_with_retry", fake_request)

    original_save = ka._save_token_inner

    def spy_save(token, expired, account_key=None):
        captured["account_key"] = account_key
        return original_save(token, expired, account_key=account_key)

    # auth() mints under the token-write lock via the lock-free inner save.
    monkeypatch.setattr(ka, "_save_token_inner", spy_save)

    ka.auth(svr="vps", account_name="acct-a")

    assert captured["account_key"] == "vps:11110000:01"
    # Token must have landed in acct-a's file, and no global token file exists.
    assert not list(tmp_path.glob("KIS20*"))
    assert ka._CURRENT_AUTH_CONTEXT["token_account_key"] == "vps:11110000:01"


def test_api_resp_error_honors_parent_accessors():
    error = ka.APIRespError(500, '{"msg_cd": "EGW00201", "msg1": "rate limit"}')

    assert error.getResCode() == 500
    assert error.getResponse() is None
    assert error.isOK() is False
    assert error.getErrorCode() == "EGW00201"
    assert error.getErrorMessage() == "rate limit"


def test_api_resp_tolerates_body_without_error_fields():
    class Response:
        status_code = 200
        headers = {}

        def json(self):
            return {"rt_cd": "0", "output": {"x": 1}}

    response = ka.APIResp(Response())

    assert response.isOK() is True
    assert response.getErrorCode() == ""
    assert response.getErrorMessage() == ""


@pytest.mark.parametrize(
    "response",
    [
        ka.APIRespError(422, '{"code":"APBK0918","message":"upstream error"}'),
        ka.APIResp(_FakeResponse(200, {"msg_cd": "APBK0918", "msg1": "invalid order"})),
        ka.APIResp(_FakeResponse(200, {
            "rt_cd": "1", "msg_cd": "APBK0918", "msg1": "invalid order",
            "output": {"ODNO": "00001234"},
        })),
    ],
)
def test_kis_order_rejection_requires_consistent_broker_envelope(response):
    assert rejection_is_ambiguous(response)


def test_kis_order_rejection_preserves_proven_business_failure():
    response = ka.APIResp(_FakeResponse(200, {
        "rt_cd": "1", "msg_cd": "APBK0918", "msg1": "invalid order", "output": {},
    }))
    assert not rejection_is_ambiguous(response)


def test_api_response_normalizes_pagination_headers_and_tolerates_content_type():
    raw = _FakeResponse(200, {"rt_cd": "0"})
    raw.headers = {"content-type": "application/json", "Tr_Cont": "F"}

    response = ka.APIResp(raw)

    assert response.isOK() is True
    assert response.getHeader().tr_cont == "F"


def test_resolve_account_rejects_unmatched_product(monkeypatch):
    cfg = _base_cfg()
    cfg["accounts"] = [
        {
            "name": "acct-a",
            "mode": "demo",
            "account": "11110000",
            "product": "29",
            "market": "kr",
        },
    ]
    _patch_cfg(monkeypatch, cfg)

    with pytest.raises(ValueError, match="product '01'"):
        ka.resolve_account(svr="vps", product="01", market="kr")


def test_safe_delete_never_raises(monkeypatch, tmp_path):
    assert ka._safe_delete(tmp_path / "missing") is True

    stubborn = tmp_path / "stubborn"
    stubborn.write_text("x")
    monkeypatch.setattr(
        Path, "unlink", lambda self, *a, **k: (_ for _ in ()).throw(PermissionError("denied"))
    )
    assert ka._safe_delete(stubborn) is False
