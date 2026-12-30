import logging
import re
import time

from fastapi.testclient import TestClient

# Load the dispatcher during collection, before the offline socket guard starts.
from trading.dispatch import DispatchResult
from webui.app import WebUISettings, create_app
from webui.services import account_service, trade_service
from webui.services.masking import mask_text


def client():
    return TestClient(create_app(WebUISettings(csrf_token="csrf", force_dry_run=True)), base_url="http://127.0.0.1", raise_server_exceptions=False)


def test_config_fields_and_numeric_values_round_trip(monkeypatch, tmp_path):
    path = tmp_path / "config.yaml"
    path.write_text("default_mode: demo\ndefault_unit_amount: 10000000\nmulti_account_trading:\n  enabled: false\n")
    monkeypatch.setattr(account_service, "CONFIG_PATH", path)
    c = client()
    page = c.get("/readiness")
    assert page.status_code == 200
    assert 'name="default_unit_amount" value="10000000"' in page.text
    for name in account_service.EDITABLE_TOP_LEVEL_FIELDS:
        assert f'name="{name}"' in page.text
    response = c.post("/readiness/config", data={"x_webui_csrf": "csrf", "default_mode": "demo", "default_unit_amount": "10000000", "multi_account_trading_enabled": "true", "default_unit_asset_percent": "25", "auto_exchange_usd_on_buy": "false"})
    assert response.status_code == 200
    saved = account_service.load_config()
    assert saved["default_unit_amount"] == 10000000
    assert saved["multi_account_trading"]["enabled"] is True
    assert saved["default_unit_asset_percent"] == 25
    assert saved["auto_exchange_usd_on_buy"] is False


def test_masked_account_selector_resolves_original_and_rejects_stale(monkeypatch, tmp_path):
    name = "demo-account-12345678"
    path = tmp_path / "config.yaml"
    path.write_text(f"default_mode: demo\naccounts:\n  - name: {name}\n    market: us\n")
    monkeypatch.setattr(account_service, "CONFIG_PATH", path)
    seen = []
    class Dispatcher:
        def __init__(self, **kwargs):
            seen.append(kwargs["account_name"])
        async def dispatch(self, signal):
            return DispatchResult("dry-run", "ok", "BUY", "US", [])
    monkeypatch.setattr(trade_service, "TradeDispatcher", Dispatcher)
    c = client()
    page = c.get("/trading")
    assert name not in page.text
    selector = re.search(r'<option value="([0-9a-f]{64})">demo-account-', page.text).group(1)
    data = {"x_webui_csrf": "csrf", "action": "BUY", "ticker": "AAPL", "price": "1", "account_name": selector}
    assert c.post("/trading/order", data=data).status_code == 200
    assert seen == [name]
    path.write_text("default_mode: demo\naccounts:\n  - name: different\n")
    assert c.post("/trading/order", data=data).status_code == 400
    assert seen == [name]


def test_repeated_secret_identifier_is_bounded():
    for prefix, word in (("", "secret"), ("prefix ", "secret"), ("prefix ", "secret-")):
        started = time.monotonic()
        mask_text(prefix + word * 10000, {})
        assert time.monotonic() - started < 2


def test_dispatch_failure_logs_traceback_and_correlation_id(monkeypatch, caplog):
    class Broken:
        def __init__(self, **kwargs):
            raise RuntimeError("private dispatch marker")
    monkeypatch.setattr(trade_service, "TradeDispatcher", Broken)
    with caplog.at_level(logging.ERROR, logger="webui.errors"):
        response = client().post("/trading/order", data={"x_webui_csrf": "csrf", "action": "BUY", "ticker": "AAPL", "price": "1"})
    assert response.status_code == 500
    assert "private dispatch marker" not in response.text
    assert "private dispatch marker" in caplog.text
    assert response.json()["correlation_id"] in caplog.text
    assert any(record.exc_info for record in caplog.records)


def test_account_id_fallback_and_invalid_selector(monkeypatch, tmp_path):
    path = tmp_path / "config.yaml"
    path.write_text("default_mode: demo\naccounts:\n  - id: demo-account-12345678\n")
    monkeypatch.setattr(account_service, "CONFIG_PATH", path)
    selector = account_service.list_accounts()["accounts"][0]["selector"]
    assert account_service.resolve_account_selector(selector) == "demo-account-12345678"
    assert client().post("/trading/order", data={"x_webui_csrf": "csrf", "price": "1", "account_name": "é"}).status_code == 400


def test_lowercase_environment_assignment_masks_entire_value():
    assert "fragment" not in mask_text("api_secret=secret fragment", {})


def test_account_amounts_are_visible_and_account_number_remains_masked(monkeypatch, tmp_path):
    path = tmp_path / "config.yaml"
    path.write_text(
        "default_mode: demo\naccounts:\n  - name: demo\n"
        "    account: '12345678'\n    buy_amount_krw: 10000000\n"
        "    buy_amount_usd: 10000000\n    buy_percent_krw: 25\n"
        "    buy_percent_usd: 30\n"
    )
    monkeypatch.setattr(account_service, "CONFIG_PATH", path)

    account = account_service.list_accounts()["accounts"][0]
    assert account["buy_amount_krw"] == 10000000
    assert account["buy_amount_usd"] == 10000000
    assert account["buy_percent_krw"] == 25
    assert account["buy_percent_usd"] == 30
    assert "12345678" not in account["account_masked"]
    assert "12********78" in account["account_masked"]

    page = client().get("/trading")
    assert page.status_code == 200
    assert "KRW 10000000 · USD 10000000" in page.text
    assert "12345678" not in page.text
    assert "12********78" in page.text
