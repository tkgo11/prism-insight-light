import base64
import os
import re
import threading
from concurrent.futures import ThreadPoolExecutor

import pytest
from fastapi.testclient import TestClient

from webui.app import WebUISettings, create_app

CSRF = {"X-WebUI-CSRF": "local-webui"}


def client():
    return TestClient(
        create_app(WebUISettings(csrf_token="local-webui")),
        base_url="http://127.0.0.1",
    )


def issue_order_nonce(test_client: TestClient) -> str:
    response = test_client.get("/trading")
    match = re.search(r'name="order_nonce" value="([^"]+)"', response.text)
    assert match is not None
    return match.group(1)


def test_dashboard_and_pages_return_200():
    c = client()
    for path in [
        "/",
        "/trading",
        "/readiness",
        "/signals",
        "/dry-run",
        "/telegram",
        "/logs",
        "/queue",
    ]:
        response = c.get(path)
        assert response.status_code == 200
        assert "Trading Console" in response.text


def test_security_headers_disable_caching_and_framing():
    response = client().get("/readiness")
    assert response.headers["cache-control"] == "no-store"
    assert response.headers["x-frame-options"] == "DENY"
    assert "frame-ancestors 'none'" in response.headers["content-security-policy"]


def test_dashboard_uses_embedded_queue_and_forced_dry_run(monkeypatch, tmp_path):
    import json

    monkeypatch.setenv("WEBUI_ENABLE_LIVE_TRADING", "true")
    queue_path = tmp_path / "custom-queue.json"
    queue_path.write_text(
        json.dumps(
            [
                {
                    "execute_at": "2026-01-01T00:00:00+00:00",
                    "created_at": "2025-12-31T00:00:00+00:00",
                    "signal": {
                        "signal_type": "BUY",
                        "market": "US",
                        "ticker": "CUSTOM",
                        "company_name": "Custom Queue",
                    },
                }
            ]
        ),
        encoding="utf-8",
    )
    c = TestClient(
        create_app(
            WebUISettings(
                force_dry_run=True,
                queue_path=queue_path,
                csrf_token="local-webui",
            )
        ),
        base_url="http://127.0.0.1",
    )

    response = c.get("/")

    assert "CUSTOM" in response.text
    assert "Live trading armed" not in response.text
    assert "Local guarded session" in response.text


def test_live_guard_chip_is_global_across_pages(monkeypatch):
    monkeypatch.setenv("WEBUI_ENABLE_LIVE_TRADING", "true")
    response = client().get("/readiness")
    assert "Live trading armed" in response.text


def test_navigation_marks_current_page_for_assistive_tech():
    c = client()
    response = c.get("/trading")
    assert response.status_code == 200
    assert (
        'href="/trading" class="nav-item active" aria-current="page"' in response.text
    )
    assert 'href="/" class="nav-item active"' not in response.text


def test_dashboard_readiness_icon_reflects_missing_status(monkeypatch):
    monkeypatch.delenv("GCP_PROJECT_ID", raising=False)
    monkeypatch.delenv("GCP_PUBSUB_SUBSCRIPTION_ID", raising=False)
    c = client()
    response = c.get("/")
    assert response.status_code == 200
    assert "Runtime readiness" in response.text
    assert "missing" in response.text
    assert 'metric-icon warning' in response.text


def test_sidebar_safety_chip_reflects_non_loopback_and_live_trading(monkeypatch):
    monkeypatch.delenv("WEBUI_ENABLE_LIVE_TRADING", raising=False)
    c = TestClient(
        create_app(
            WebUISettings(
                host="0.0.0.0",
                allow_non_loopback=True,
                allowed_hosts=("testserver",),
                auth_username="test-operator",
                auth_password="test-network-password-1234",
                csrf_token="local-webui",
            )
        ),
        headers={"Authorization": "Basic " + base64.b64encode(b"test-operator:test-network-password-1234").decode()},
    )
    response = c.get("/")
    assert response.status_code == 200
    assert "Network read-only" in response.text
    assert "Local guarded session" not in response.text

    monkeypatch.setenv("WEBUI_ENABLE_LIVE_TRADING", "true")
    c = client()
    response = c.get("/")
    assert response.status_code == 200
    assert "Live trading armed" in response.text
    assert "Local guarded session" not in response.text


def test_validation_endpoint_requires_csrf_and_validates():
    c = client()
    payload = {
        "payload": {
            "type": "BUY",
            "ticker": "005930",
            "company_name": "Samsung",
            "market": "KR",
            "price": 70000,
        }
    }
    assert c.post("/signals/validate", json=payload).status_code == 403
    response = c.post("/signals/validate", json=payload, headers=CSRF)
    assert response.status_code == 200
    data = response.json()
    assert data["ok"] is True
    assert data["signal"]["ticker"] == "005930"


def test_dry_run_endpoint_requires_csrf_and_never_live():
    c = client()
    payload = {
        "payload": {
            "type": "SELL",
            "ticker": "AAPL",
            "company_name": "Apple",
            "market": "US",
            "price": 190.5,
        }
    }
    assert c.post("/dry-run/simulate", json=payload).status_code == 403
    response = c.post("/dry-run/simulate", json=payload, headers=CSRF)
    assert response.status_code == 200
    data = response.json()
    assert data["ok"] is True
    assert data["result"]["status"] == "dry-run"
    assert "no trade executed" in data["result"]["message"]


def test_config_and_log_responses_do_not_expose_fake_secrets(monkeypatch, tmp_path):
    fake_secret = "fake-secret-value-1234567890"
    monkeypatch.setenv("GCP_CREDENTIALS_PATH", f"{tmp_path}/service-account.json")
    monkeypatch.setenv("KIS_APP_SECRET", fake_secret)

    c = client()
    readiness = c.get("/readiness/config/api")
    assert readiness.status_code == 200
    assert fake_secret not in readiness.text
    assert str(tmp_path) not in readiness.text


def test_queue_api_read_only_shape():
    c = client()
    response = c.get("/queue/api")
    assert response.status_code == 200
    assert response.json().keys() >= {"ok", "count", "items", "error"}


def test_telegram_api_fetch_error_is_safe(monkeypatch):
    from webui.services import telegram_service

    def fail_fetch(*args, **kwargs):
        return {"ok": False, "channel": "default", "items": [], "error": "safe failure"}

    monkeypatch.setattr(telegram_service, "preview_telegram", fail_fetch)
    c = client()
    assert c.get("/telegram/api").status_code == 405
    response = c.post("/telegram/api", headers=CSRF)
    assert response.status_code == 200
    assert "Traceback" not in response.text


def test_telegram_api_uses_preview_service_monkeypatch(monkeypatch):
    from webui.services import telegram_service

    def fake_preview(channel=None, *, pages=1, max_posts=20):
        return {
            "ok": False,
            "channel": channel or "default",
            "items": [],
            "error": "safe failure",
        }

    monkeypatch.setattr(telegram_service, "preview_telegram", fake_preview)
    c = client()
    response = c.post("/telegram/api", headers=CSRF)
    assert response.status_code == 200
    assert response.json()["error"] == "safe failure"


def test_telegram_landing_page_is_unavailable_in_api_and_form(monkeypatch):
    import trading.telegram_fetch as telegram_fetch

    class LandingPage:
        text = '<html><title>Telegram: View @channel</title></html>'

        def raise_for_status(self):
            pass

    monkeypatch.setattr(telegram_fetch.requests.Session, "get", lambda *args, **kwargs: LandingPage())
    c = client()
    response = c.post("/telegram/api", headers=CSRF)
    assert response.status_code == 200
    assert response.json()["ok"] is False
    assert "No readable public posts" in response.json()["error"]

    response = c.post("/telegram/preview", data={"x_webui_csrf": "local-webui"})
    assert response.status_code == 200
    assert "Unavailable" in response.text
    assert "No readable public posts" in response.text
    assert ">Complete</span>" not in response.text


def test_telegram_preview_lists_language_sources_and_identifies_backup(monkeypatch):
    from webui.services import telegram_service
    monkeypatch.setattr(telegram_service, "preview_telegram", lambda *args, **kwargs: {
        "ok": True, "items": [], "error": None,
        "channel": "https://t.me/prism_insight_global_en",
        "requested_channel": "https://t.me/stock_ai_agent", "fallback_used": True,
    })
    response = client().post("/telegram/preview", data={"x_webui_csrf": "local-webui"})
    assert response.status_code == 200
    assert "Backup source: https://t.me/prism_insight_global_en" in response.text
    assert "prism_insight_ja" in response.text
    assert "prism_insight_zh" in response.text
    assert "prism_insight_es" in response.text


def test_trading_accounts_and_guard_apis_are_safe():
    c = client()
    accounts = c.get("/trading/accounts/api")
    assert accounts.status_code == 200
    rendered = accounts.text
    assert "12345678" not in rendered
    assert accounts.json().keys() >= {"ok", "accounts", "count"}
    assert "path" not in accounts.json()

    guard = c.get("/trading/guard/api")
    assert guard.status_code == 200
    assert guard.json()["enabled"] is False


def test_manual_order_requires_csrf_and_live_unlock():
    c = client()
    form = {"action": "BUY", "ticker": "AAPL", "price": "190.5", "market": "auto"}
    assert c.post("/trading/order", data=form).status_code == 403
    response = c.post("/trading/order", data=form | {"x_webui_csrf": "local-webui"})
    assert response.status_code == 200
    assert "Live trading is disabled" in response.text
    assert "AAPL" in response.text


def test_configured_csrf_token_is_rendered_in_trading_and_system_forms():
    token = "configured-token-with-sufficient-entropy"
    c = TestClient(
        create_app(WebUISettings(csrf_token=token)), base_url="http://127.0.0.1"
    )

    trading = c.get("/trading")
    system = c.get("/readiness")

    assert trading.status_code == 200
    assert system.status_code == 200
    assert trading.text.count(f'name="x_webui_csrf" value="{token}"') == 1
    assert system.text.count(f'name="x_webui_csrf" value="{token}"') == 2
    assert "local-webui" not in trading.text
    assert "local-webui" not in system.text


def test_configured_csrf_token_is_rendered_in_dry_run_form():
    token = "configured-dry-run-token-with-entropy"
    c = TestClient(
        create_app(WebUISettings(csrf_token=token)), base_url="http://127.0.0.1"
    )

    response = c.get("/dry-run")

    assert response.status_code == 200
    assert f'name="x_webui_csrf" value="{token}"' in response.text


def test_live_manual_order_awaits_dispatcher(monkeypatch):
    from trading.dispatch import DispatchResult
    from webui.services import trade_service

    reached = False

    class FakeDispatcher:
        def __init__(self, **kwargs):
            assert kwargs["dry_run"] is False

        async def dispatch(self, signal):
            nonlocal reached
            reached = True
            return DispatchResult(
                status="executed",
                message="done",
                signal_type=signal.signal_type,
                market=signal.market,
            )

    monkeypatch.setenv("WEBUI_ENABLE_LIVE_TRADING", "true")
    monkeypatch.setattr(trade_service, "TradeDispatcher", FakeDispatcher)
    c = client()
    response = c.post(
        "/trading/order",
        data={
            "x_webui_csrf": "local-webui",
            "order_nonce": issue_order_nonce(c),
            "action": "BUY",
            "ticker": "AAPL",
            "price": "190.5",
            "market": "auto",
            "arm_phrase": trade_service.ARM_PHRASE,
        },
    )

    assert response.status_code == 200
    assert reached is True
    assert "Order accepted" in response.text


def test_live_manual_order_nonce_blocks_replay(monkeypatch):
    from trading.dispatch import DispatchResult
    from webui.services import trade_service

    calls = 0

    class FakeDispatcher:
        def __init__(self, **kwargs):
            pass

        async def dispatch(self, signal):
            nonlocal calls
            calls += 1
            return DispatchResult("executed", "done", signal.signal_type, signal.market)

    monkeypatch.setenv("WEBUI_ENABLE_LIVE_TRADING", "true")
    monkeypatch.setattr(trade_service, "TradeDispatcher", FakeDispatcher)
    c = client()
    form = {
        "x_webui_csrf": "local-webui",
        "order_nonce": issue_order_nonce(c),
        "action": "BUY",
        "ticker": "AAPL",
        "price": "190.5",
        "market": "US",
        "arm_phrase": trade_service.ARM_PHRASE,
    }

    first = c.post("/trading/order", data=form)
    replay = c.post("/trading/order", data=form)

    assert first.status_code == 200
    assert replay.status_code == 409
    assert "already submitted" in replay.text
    assert calls == 1


def test_live_manual_order_nonce_is_atomic_under_concurrent_submit(monkeypatch):
    from trading.dispatch import DispatchResult
    from webui.services import trade_service

    calls = 0
    calls_lock = threading.Lock()

    class FakeDispatcher:
        def __init__(self, **kwargs):
            pass

        async def dispatch(self, signal):
            nonlocal calls
            with calls_lock:
                calls += 1
            return DispatchResult("executed", "done", signal.signal_type, signal.market)

    monkeypatch.setenv("WEBUI_ENABLE_LIVE_TRADING", "true")
    monkeypatch.setattr(trade_service, "TradeDispatcher", FakeDispatcher)
    app = create_app(WebUISettings(csrf_token="local-webui"))
    first_client = TestClient(app, base_url="http://127.0.0.1")
    second_client = TestClient(app, base_url="http://127.0.0.1")
    form = {
        "x_webui_csrf": "local-webui",
        "order_nonce": issue_order_nonce(first_client),
        "action": "BUY",
        "ticker": "AAPL",
        "price": "190.5",
        "market": "US",
        "arm_phrase": trade_service.ARM_PHRASE,
    }

    with ThreadPoolExecutor(max_workers=2) as executor:
        responses = list(
            executor.map(
                lambda test_client: test_client.post("/trading/order", data=form),
                (first_client, second_client),
            )
        )

    assert sorted(response.status_code for response in responses) == [200, 409]
    assert calls == 1


def test_non_loopback_webui_blocks_order_and_config_mutations(monkeypatch):
    from webui.services import trade_service

    monkeypatch.setenv("WEBUI_ENABLE_LIVE_TRADING", "true")
    c = TestClient(
        create_app(
            WebUISettings(
                host="0.0.0.0",
                allow_non_loopback=True,
                allowed_hosts=("testserver",),
                auth_username="test-operator",
                auth_password="test-network-password-1234",
                csrf_token="local-webui",
            )
        ),
        headers={"Authorization": "Basic " + base64.b64encode(b"test-operator:test-network-password-1234").decode()},
    )
    page = c.get("/trading")
    system_page = c.get("/readiness")
    assert "diagnostic and read-only" in page.text
    assert "Network read-only" in page.text
    assert '<fieldset class="contents" disabled>' in system_page.text
    assert 'name="order_nonce"' not in page.text
    assert c.get("/trading/guard/api").json()["enabled"] is False

    order = c.post(
        "/trading/order",
        data={
            "x_webui_csrf": "local-webui",
            "action": "BUY",
            "ticker": "AAPL",
            "price": "190.5",
            "market": "US",
            "arm_phrase": trade_service.ARM_PHRASE,
        },
    )
    config = c.post(
        "/readiness/config",
        data={
            "x_webui_csrf": "local-webui",
            "default_mode": "real",
            "signal_strategy_split_count": "2",
        },
    )

    assert order.status_code == 403
    assert config.status_code == 403


def test_embedded_manual_order_is_included_in_shutdown_tracking(monkeypatch):
    from trading.dispatch import DispatchResult
    from webui.services import trade_service

    events = []

    class FakeTracker:
        def begin(self):
            events.append("begin")
            return True

        def end(self):
            events.append("end")

    class FakeDispatcher:
        def __init__(self, **kwargs):
            pass

        async def dispatch(self, signal):
            events.append("dispatch")
            return DispatchResult("executed", "done", signal.signal_type, signal.market)

    monkeypatch.setenv("WEBUI_ENABLE_LIVE_TRADING", "true")
    monkeypatch.setattr(trade_service, "TradeDispatcher", FakeDispatcher)
    c = TestClient(
        create_app(
            WebUISettings(csrf_token="local-webui"),
            work_tracker=FakeTracker(),
        ),
        base_url="http://127.0.0.1",
    )
    response = c.post(
        "/trading/order",
        data={
            "x_webui_csrf": "local-webui",
            "order_nonce": issue_order_nonce(c),
            "action": "BUY",
            "ticker": "AAPL",
            "price": "190.5",
            "market": "US",
            "arm_phrase": trade_service.ARM_PHRASE,
        },
    )

    assert response.status_code == 200
    assert events == ["begin", "dispatch", "end"]


def test_manual_order_is_rejected_after_shutdown_admission_closes(monkeypatch):
    import subscriber
    from webui.services import trade_service

    class MustNotDispatch:
        def __init__(self, **kwargs):
            raise AssertionError("dispatcher must not be created during shutdown")

    tracker = subscriber.ActiveWorkTracker()
    tracker.close()
    monkeypatch.setenv("WEBUI_ENABLE_LIVE_TRADING", "true")
    monkeypatch.setattr(trade_service, "TradeDispatcher", MustNotDispatch)
    c = TestClient(
        create_app(WebUISettings(csrf_token="local-webui"), work_tracker=tracker),
        base_url="http://127.0.0.1",
    )
    response = c.post(
        "/trading/order",
        data={
            "x_webui_csrf": "local-webui",
            "order_nonce": issue_order_nonce(c),
            "action": "BUY",
            "ticker": "AAPL",
            "price": "190.5",
            "market": "US",
            "arm_phrase": trade_service.ARM_PHRASE,
        },
    )

    assert response.status_code == 200
    assert "shutdown is in progress" in response.text


def test_manual_order_rejects_malformed_or_nonpositive_price(monkeypatch):
    from webui.services import trade_service

    monkeypatch.setenv("WEBUI_ENABLE_LIVE_TRADING", "true")
    c = client()
    base = {
        "x_webui_csrf": "local-webui",
        "action": "BUY",
        "ticker": "AAPL",
        "market": "auto",
        "arm_phrase": trade_service.ARM_PHRASE,
    }

    for price in ("not-a-number", "0", "-1", "nan", "inf"):
        response = c.post("/trading/order", data=base | {"price": price})
        assert response.status_code == 400
        assert "Invalid order" in response.text


def test_embedded_dry_run_overrides_live_unlock_and_uses_selected_queue(monkeypatch, tmp_path):
    from trading.dispatch import DispatchResult
    from webui.services import trade_service

    monkeypatch.delenv("WEBUI_ENABLE_LIVE_TRADING", raising=False)
    queue_path = tmp_path / "subscriber-queue.json"
    captured = {}

    class FakeDispatcher:
        def __init__(self, **kwargs):
            captured.update(kwargs)

        async def dispatch(self, signal):
            return DispatchResult("dry-run", "Dry-run mode; no trade executed", signal.signal_type, signal.market)

    monkeypatch.setattr(trade_service, "TradeDispatcher", FakeDispatcher)
    c = TestClient(
        create_app(
            WebUISettings(
                csrf_token="local-webui",
                force_dry_run=True,
                queue_path=queue_path,
            )
        ),
        base_url="http://127.0.0.1",
    )

    response = c.post(
        "/trading/order",
        data={
            "x_webui_csrf": "local-webui",
            "action": "BUY",
            "ticker": "AAPL",
            "price": "190.5",
            "market": "US",
        },
    )

    assert response.status_code == 200
    assert "Dry-run completed; no order sent" in response.text
    assert captured["dry_run"] is True
    assert captured["queue_path"] == queue_path


def test_sell_all_requires_distinct_explicit_phrase(monkeypatch):
    from trading.dispatch import DispatchResult
    from webui.services import trade_service

    class FakeDispatcher:
        def __init__(self, **kwargs):
            pass

        async def dispatch(self, signal):
            return DispatchResult("executed", "done", signal.signal_type, signal.market)

    monkeypatch.setenv("WEBUI_ENABLE_LIVE_TRADING", "true")
    monkeypatch.setattr(trade_service, "TradeDispatcher", FakeDispatcher)
    c = client()
    base = {
        "x_webui_csrf": "local-webui",
        "action": "SELL",
        "ticker": "AAPL",
        "price": "190.5",
        "market": "US",
    }

    blocked = c.post(
        "/trading/order",
        data=base
        | {
            "order_nonce": issue_order_nonce(c),
            "arm_phrase": trade_service.ARM_PHRASE,
        },
    )
    accepted = c.post(
        "/trading/order",
        data=base
        | {
            "order_nonce": issue_order_nonce(c),
            "arm_phrase": trade_service.SELL_ALL_PHRASE,
        },
    )

    assert "SELL ALL POSITION" in blocked.text
    assert "Order not sent" in blocked.text
    assert "Order accepted" in accepted.text


def test_dispatch_result_message_is_masked(monkeypatch):
    from trading.dispatch import DispatchResult
    from webui.services import trade_service

    secret = "broker-secret-value-1234567890"

    class FakeDispatcher:
        def __init__(self, **kwargs):
            pass

        async def dispatch(self, signal):
            return DispatchResult("failed", f"KIS_APP_SECRET={secret}", signal.signal_type, signal.market)

    monkeypatch.setenv("WEBUI_ENABLE_LIVE_TRADING", "true")
    monkeypatch.setenv("KIS_APP_SECRET", secret)
    monkeypatch.setattr(trade_service, "TradeDispatcher", FakeDispatcher)

    c = client()
    response = c.post(
        "/trading/order",
        data={
            "x_webui_csrf": "local-webui",
            "order_nonce": issue_order_nonce(c),
            "action": "BUY",
            "ticker": "AAPL",
            "price": "190.5",
            "market": "US",
            "arm_phrase": trade_service.ARM_PHRASE,
        },
    )

    assert secret not in response.text
    assert "Order failed or outcome uncertain" in response.text


def test_manual_sell_all_with_default_account_targets_only_primary(monkeypatch):
    from trading.dispatch import DispatchResult, TradeDispatcher
    from webui.services import trade_service

    accounts = [
        {"name": name, "account_key": f"vps:{i:08d}:01", "product": "01",
         "account": f"{i:08d}", "market": "us", "svr": "vps", "enabled": True,
         "primary": i == 1}
        for i, name in enumerate(("primary", "secondary"), start=1)
    ]
    monkeypatch.setenv("WEBUI_ENABLE_LIVE_TRADING", "true")
    monkeypatch.setattr(TradeDispatcher, "_load_runtime_config", staticmethod(
        lambda: {"multi_account_trading": {"enabled": True}},
    ))
    monkeypatch.setattr("trading.dispatch.is_market_open", lambda _: True)
    monkeypatch.setattr("trading.dispatch.ka.get_configured_accounts", lambda **_: accounts)
    monkeypatch.setattr("trading.dispatch.ka.resolve_account", lambda **_: accounts[0])
    attempts = []

    async def mock_broker(self, signal, *, account=None):
        selected = account or self._resolve_single_account(signal)
        attempts.append(selected["name"])
        return DispatchResult("unknown", "mock submission uncertain", signal.signal_type, signal.market)

    monkeypatch.setattr(TradeDispatcher, "_execute_legacy_trade", mock_broker)
    c = client()
    response = c.post("/trading/order", data={
        "x_webui_csrf": "local-webui", "order_nonce": issue_order_nonce(c), "action": "SELL",
        "ticker": "AAPL", "price": "190.5", "market": "US", "trading_mode": "demo",
        "arm_phrase": trade_service.SELL_ALL_PHRASE,
    })

    assert response.status_code == 200
    assert attempts == ["primary"]


@pytest.mark.parametrize("status", ["unknown", "partial_success"])
def test_uncertain_manual_order_masks_account_errors_and_prompts_reconciliation(monkeypatch, status):
    from trading.dispatch import AccountDispatchResult, DispatchResult
    from webui.services import trade_service

    secret = "example-nested-broker-secret-12345"

    class FakeDispatcher:
        def __init__(self, **kwargs):
            pass

        async def dispatch(self, signal):
            return DispatchResult(status, "Mock broker outcome", signal.signal_type, signal.market, [
                AccountDispatchResult("demo", "opaque", "unknown", f"Bearer {secret}",
                                      error=f"KIS_APP_SECRET={secret}"),
            ])

    monkeypatch.setenv("WEBUI_ENABLE_LIVE_TRADING", "true")
    monkeypatch.setenv("KIS_APP_SECRET", secret)
    monkeypatch.setattr(trade_service, "TradeDispatcher", FakeDispatcher)
    c = client()
    response = c.post("/trading/order", data={
        "x_webui_csrf": "local-webui", "order_nonce": issue_order_nonce(c), "action": "BUY",
        "ticker": "AAPL", "price": "190.5", "market": "US", "arm_phrase": trade_service.ARM_PHRASE,
    })

    assert secret not in response.text
    assert "Reconciliation required" in response.text
    assert "No new order" not in response.text


def test_oversized_form_body_is_rejected():
    response = client().post(
        "/trading/order",
        content=b"x_webui_csrf=local-webui&ticker=" + b"A" * (65 * 1024),
        headers={"content-type": "application/x-www-form-urlencoded"},
    )
    assert response.status_code == 413


def test_oversized_streamed_json_without_content_length_is_rejected():
    def chunks():
        yield b'{"payload":{"type":"EVENT","ticker":"AAPL","event_description":"'
        yield b"A" * (65 * 1024)
        yield b'"}}'

    response = client().post(
        "/signals/validate",
        content=chunks(),
        headers={"content-type": "application/json", "X-WebUI-CSRF": "local-webui"},
    )
    assert response.status_code == 413


def test_malformed_urlencoded_body_returns_400():
    c = client()
    response = c.post(
        "/trading/order",
        content=b"x_webui_csrf=local-webui&ticker=%FF",
        headers={"content-type": "application/x-www-form-urlencoded"},
    )
    assert response.status_code == 400


def test_config_update_is_transactional_and_secret_permissions(monkeypatch, tmp_path):
    from webui.services import account_service

    config_path = tmp_path / "kis_devlp.yaml"
    config_path.write_text("default_mode: demo\ndefault_unit_amount: 1000\n", encoding="utf-8")
    monkeypatch.setattr(account_service, "CONFIG_PATH", config_path)
    monkeypatch.setattr(account_service, "EXAMPLE_CONFIG_PATH", tmp_path / "missing.yaml")
    before = config_path.read_text(encoding="utf-8")

    c = client()
    response = c.post(
        "/trading/config",
        data={
            "x_webui_csrf": "local-webui",
            "default_mode": "demo",
            "default_unit_amount": "12.5",
            "signal_strategy_split_count": "2",
        },
    )

    assert response.status_code == 400
    assert config_path.read_text(encoding="utf-8") == before

    response = c.post(
        "/trading/config",
        data={
            "x_webui_csrf": "local-webui",
            "default_mode": "demo",
            "default_unit_amount": "2000",
            "signal_strategy_split_count": "3",
        },
    )
    assert response.status_code == 200
    if os.name == "posix":
        # Windows chmod/stat cannot represent POSIX owner-only permissions.
        assert config_path.stat().st_mode & 0o777 == 0o600


def test_config_update_rejects_blank_mode_and_preserves_omitted_fields(
    monkeypatch, tmp_path
):
    from webui.services import account_service

    config_path = tmp_path / "kis_devlp.yaml"
    config_path.write_text(
        "default_mode: demo\nauto_trading: true\ndefault_unit_amount: 1000\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(account_service, "CONFIG_PATH", config_path)
    monkeypatch.setattr(account_service, "EXAMPLE_CONFIG_PATH", tmp_path / "missing.yaml")
    c = client()

    blank = c.post(
        "/readiness/config",
        data={
            "x_webui_csrf": "local-webui",
            "default_mode": "",
            "signal_strategy_split_count": "2",
        },
    )
    assert blank.status_code == 400
    assert "default_mode is required" in blank.text

    partial = account_service.update_config_fields(
        {"default_unit_amount": "2000"},
        None,
    )
    assert partial["ok"] is True
    saved = account_service.load_config()
    assert saved["default_mode"] == "demo"
    assert saved["auto_trading"] is True
    assert saved["default_unit_amount"] == 2000


def test_partial_config_route_preserves_strategy(monkeypatch, tmp_path):
    from webui.services import account_service

    config_path = tmp_path / "kis_devlp.yaml"
    config_path.write_text(
        "default_mode: demo\n"
        "default_unit_amount: 1000\n"
        "signal_strategy:\n"
        "  name: balanced_risk\n"
        "  split_count: 3\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(account_service, "CONFIG_PATH", config_path)
    monkeypatch.setattr(account_service, "EXAMPLE_CONFIG_PATH", tmp_path / "missing.yaml")

    response = client().post(
        "/readiness/config",
        data={
            "x_webui_csrf": "local-webui",
            "default_unit_amount": "2000",
        },
    )

    assert response.status_code == 200
    saved = account_service.load_config()
    assert saved["default_unit_amount"] == 2000
    assert saved["signal_strategy"] == {
        "name": "balanced_risk",
        "split_count": 3,
    }


def test_read_only_deployment_disables_and_rejects_config_editor(monkeypatch, tmp_path):
    from webui.services import account_service

    config_path = tmp_path / "kis_devlp.yaml"
    config_path.write_text("default_mode: demo\n", encoding="utf-8")
    monkeypatch.setattr(account_service, "CONFIG_PATH", config_path)
    monkeypatch.setattr(account_service, "EXAMPLE_CONFIG_PATH", tmp_path / "missing.yaml")
    monkeypatch.setenv("WEBUI_CONFIG_READ_ONLY", "true")

    c = client()
    page = c.get("/readiness")
    assert page.status_code == 200
    assert "Read-only deployment" in page.text
    assert "<fieldset class=\"contents\" disabled>" in page.text

    response = c.post(
        "/readiness/config",
        data={
            "x_webui_csrf": "local-webui",
            "default_mode": "real",
            "signal_strategy_split_count": "2",
        },
    )
    assert response.status_code == 400
    assert config_path.read_text(encoding="utf-8") == "default_mode: demo\n"


def test_config_editor_preserves_supported_strategy_names(monkeypatch, tmp_path):
    from webui.services import account_service

    config_path = tmp_path / "kis_devlp.yaml"
    config_path.write_text(
        "default_mode: demo\nsignal_strategy:\n  name: stop_loss_sell\n  fallback_to_signal_price: false\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(account_service, "CONFIG_PATH", config_path)
    monkeypatch.setattr(account_service, "EXAMPLE_CONFIG_PATH", tmp_path / "missing.yaml")

    result = account_service.update_config_fields(
        {"default_unit_amount": "2000"},
        {"name": "stop_loss_sell", "split_count": "2"},
    )

    assert result["ok"] is True
    saved = account_service.load_config()
    assert saved["signal_strategy"]["name"] == "stop_loss_sell"
    assert saved["signal_strategy"]["fallback_to_signal_price"] is False


def test_malformed_config_is_reported_and_not_overwritten(monkeypatch, tmp_path):
    from webui.services import account_service

    config_path = tmp_path / "kis_devlp.yaml"
    malformed = "default_mode: [unterminated\n"
    config_path.write_text(malformed, encoding="utf-8")
    monkeypatch.setattr(account_service, "CONFIG_PATH", config_path)
    monkeypatch.setattr(account_service, "EXAMPLE_CONFIG_PATH", tmp_path / "missing.yaml")

    page = client().get("/readiness")
    update = client().post(
        "/readiness/config",
        data={
            "x_webui_csrf": "local-webui",
            "default_mode": "demo",
            "signal_strategy_split_count": "2",
        },
    )

    assert page.status_code == 200
    assert "Repair the YAML" in page.text
    assert update.status_code == 400
    assert config_path.read_text(encoding="utf-8") == malformed


def test_signal_studio_form_validates_and_renders_normalized_signal():
    response = client().post(
        "/signals/validate-form",
        data={
            "x_webui_csrf": "local-webui",
            "payload": '{"type":"BUY","ticker":"AAPL","company_name":"Apple","price":190.5}',
        },
    )

    assert response.status_code == 200
    assert "Normalized signal" in response.text
    assert "Ready for review" in response.text
    assert "AAPL" in response.text
    assert "No broker call" in response.text


def test_safe_simulator_form_renders_dry_run_without_execution():
    response = client().post(
        "/dry-run/simulate-form",
        data={
            "x_webui_csrf": "local-webui",
            "payload": '{"type":"BUY","ticker":"AAPL","company_name":"Apple","price":190.5}',
        },
    )

    assert response.status_code == 200
    assert "Simulation complete" in response.text
    assert "No execution" in response.text
    assert "AAPL" in response.text


def test_telegram_preview_form_renders_bounded_read_only_candidates(monkeypatch):
    from webui.routes import telegram

    monkeypatch.setattr(
        telegram.telegram_service,
        "preview_telegram",
        lambda channel, *, pages, max_posts: {
            "ok": True,
            "items": [
                {
                    "message_id": "42",
                    "source": "https://example.test/post/42",
                    "text": "BUY AAPL at 190.5",
                    "parsed": True,
                    "signal": {
                        "signal_type": "BUY",
                        "market": "US",
                        "ticker": "AAPL",
                        "company_name": "Apple",
                    },
                }
            ],
            "error": None,
        },
    )

    response = client().post(
        "/telegram/preview",
        data={
            "x_webui_csrf": "local-webui",
            "channel": "example_channel",
            "pages": "1",
            "max_posts": "20",
        },
    )

    assert response.status_code == 200
    assert "1 posts returned" in response.text
    assert "Signal recognized" in response.text
    assert "BUY AAPL at 190.5" in response.text
    assert "Read-only" in response.text


def test_telegram_preview_form_rejects_oversized_channel_override(monkeypatch):
    from webui.routes import telegram

    calls = []
    monkeypatch.setattr(
        telegram.telegram_service,
        "preview_telegram",
        lambda *args, **kwargs: calls.append((args, kwargs)),
    )

    response = client().post(
        "/telegram/preview",
        data={
            "x_webui_csrf": "local-webui",
            "channel": "x" * 257,
            "pages": "1",
            "max_posts": "20",
        },
    )

    assert response.status_code == 200
    assert "must not exceed 256 characters" in response.text
    assert calls == []


def test_validation_api_rejects_duplicate_keys_in_raw_json_body():
    # FastAPI's normal JSON body parser silently keeps the final key value.
    # The validation endpoint must inspect raw bytes before accepting sizing.
    raw = b'{"payload":{"type":"BUY","ticker":"AAPL","price":100,"position_fraction":0.1,"position_fraction":1}}'
    response = client().post(
        "/signals/validate",
        content=raw,
        headers={"content-type": "application/json", "X-WebUI-CSRF": "local-webui"},
    )
    assert response.status_code == 200
    data = response.json()
    assert data["ok"] is False
    assert "Duplicate" in data["error"]


def test_validation_api_rejects_rounded_integer_literal_in_raw_body():
    # Pydantic's parsed request has already lost decimal precision.
    # The endpoint must inspect the original JSON before accepting it.
    raw = b'{"payload":{"type":"SELL","ticker":"AAPL","price":100,"sell_denominator":8.0000000000000001}}'
    response = client().post(
        "/signals/validate",
        content=raw,
        headers={"content-type": "application/json", "X-WebUI-CSRF": "local-webui"},
    )
    assert response.status_code == 200
    data = response.json()
    assert data["ok"] is False
    assert "sell_denominator" in data["error"]


def test_non_ascii_csrf_token_is_rejected_without_server_error():
    response = client().post("/signals/validate-form", data={"x_webui_csrf": "한"})
    assert response.status_code == 403


def test_configured_unicode_csrf_token_can_be_submitted():
    c = TestClient(
        create_app(WebUISettings(csrf_token="local-한-token")),
        base_url="http://127.0.0.1",
    )
    response = c.post(
        "/signals/validate-form",
        data={"x_webui_csrf": "local-한-token", "payload": ""},
    )
    assert response.status_code == 200


def test_validation_api_accepts_utf16_json_without_losing_duplicate_protection():
    for raw, valid in [
        ('{"payload":{"type":"BUY","ticker":"AAPL","price":100}}', True),
        ('{"payload":{"type":"BUY","ticker":"AAPL","price":100,"price":200}}', False),
    ]:
        response = client().post(
            "/signals/validate", content=raw.encode("utf-16"),
            headers={"content-type": "application/json", "X-WebUI-CSRF": "local-webui"},
        )
        assert response.status_code == 200
        assert response.json()["ok"] is valid


@pytest.mark.parametrize("primary_flags", [(False, False), (True, True)])
@pytest.mark.parametrize("multi", [False, True])
@pytest.mark.parametrize("market_open", [False, True])
@pytest.mark.parametrize("action", ["BUY", "SELL"])
def test_blank_webui_selector_rejects_ambiguous_primary(
    monkeypatch, primary_flags, multi, market_open, action,
):
    from trading.dispatch import TradeDispatcher
    from webui.services import trade_service

    accounts = [
        {"name": f"acct-{i}", "account_key": f"vps:{i:08d}:01", "product": "01",
         "account": f"{i:08d}", "market": "us", "svr": "vps", "enabled": True,
         "primary": flag}
        for i, flag in enumerate(primary_flags, start=1)
    ]
    monkeypatch.setenv("WEBUI_ENABLE_LIVE_TRADING", "true")
    monkeypatch.setattr(TradeDispatcher, "_load_runtime_config", staticmethod(
        lambda: {"multi_account_trading": {"enabled": multi}},
    ))
    monkeypatch.setattr("trading.dispatch.is_market_open", lambda _: market_open)
    monkeypatch.setattr("trading.dispatch.ka.get_configured_accounts", lambda **_: accounts)
    monkeypatch.setattr("trading.dispatch.ka.resolve_account", lambda **_: accounts[0])

    async def forbidden(*args, **kwargs):
        pytest.fail("ambiguous manual order reached broker")

    monkeypatch.setattr(TradeDispatcher, "_execute_legacy_trade", forbidden)
    c = client()
    response = c.post("/trading/order", data={
        "x_webui_csrf": "local-webui", "order_nonce": issue_order_nonce(c), "action": action,
        "ticker": "AAPL", "price": "190.5", "market": "US", "trading_mode": "demo",
        "arm_phrase": trade_service.SELL_ALL_PHRASE if action == "SELL" else trade_service.ARM_PHRASE,
    })
    assert response.status_code == 200
    assert "Primary account could not be verified" in response.text


@pytest.mark.parametrize('multi', [False, True])
@pytest.mark.parametrize('market_open', [False, True])
@pytest.mark.parametrize('action', ['BUY', 'SELL'])
def test_manual_primary_rejects_duplicate_canonical_identity(monkeypatch, multi, market_open, action):
    from trading.dispatch import TradeDispatcher
    from webui.services import trade_service

    accounts = [
        {'name': name, 'account_key': 'vps:00000001:01', 'product': '01',
         'account': '00000001', 'market': 'us', 'svr': 'vps', 'enabled': True,
         'primary': primary}
        for name, primary in [('selected-primary', True), ('other-credentials', False)]
    ]
    monkeypatch.setenv('WEBUI_ENABLE_LIVE_TRADING', 'true')
    monkeypatch.setattr(TradeDispatcher, '_load_runtime_config', staticmethod(
        lambda: {'multi_account_trading': {'enabled': multi}},
    ))
    monkeypatch.setattr('trading.dispatch.is_market_open', lambda _: market_open)
    monkeypatch.setattr('trading.dispatch.ka.get_configured_accounts', lambda **_: accounts)
    monkeypatch.setattr('trading.dispatch.ka.resolve_account', lambda **_: accounts[0])
    attempts = []
    async def mock_broker(self, signal, *, account=None):
        from trading.dispatch import DispatchResult
        attempts.append(account['name'] if account else 'single')
        return DispatchResult('unknown', 'mock submission uncertain', signal.signal_type, signal.market)
    monkeypatch.setattr(TradeDispatcher, '_execute_legacy_trade', mock_broker)
    c = client()
    response = c.post('/trading/order', data={
        'x_webui_csrf': 'local-webui', 'order_nonce': issue_order_nonce(c), 'action': action,
        'ticker': 'AAPL', 'price': '190.5', 'market': 'US', 'trading_mode': 'demo',
        'arm_phrase': trade_service.SELL_ALL_PHRASE if action == 'SELL' else trade_service.ARM_PHRASE,
    })
    assert response.status_code == 200
    assert attempts == []
    assert 'Primary account could not be verified' in response.text
