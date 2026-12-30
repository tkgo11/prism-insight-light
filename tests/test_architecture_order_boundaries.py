"""Guard the production routes to broker submission without importing trading."""

from __future__ import annotations

import ast
from collections import defaultdict
from pathlib import Path


TRADING = Path(__file__).resolve().parents[1] / "trading"


def _order_boundaries() -> dict[str, set[tuple[str, ...]]]:
    """Record the callers at each layer, down to the broker order endpoints."""
    owners: dict[str, set[tuple[str, ...]]] = defaultdict(set)

    def allow(module: str, scope: str, *references: str) -> None:
        location = (module, *scope.split(".")) if scope else (module,)
        for reference in references:
            owners[reference].add(location)

    for module, adapter, buys, sells, inquiries in (
        (
            "domestic.py", "DomesticStockTrading",
            ("buy_market_price", "buy_limit_price", "buy_closing_price", "buy_reserved_order"),
            ("sell_all_market_price", "sell_all_closing_price", "sell_all_reserved_order"),
            ("get_current_price", "get_portfolio", "get_account_summary"),
        ),
        (
            "us.py", "USStockTrading",
            ("buy_market_price", "buy_limit_price", "buy_reserved_order"),
            ("sell_all_market_price", "sell_reserved_order"),
            ("_lookup_overseas_master_exchange", "get_current_price",
             "get_overseas_buyable_amount", "get_portfolio", "get_account_summary"),
        ),
    ):
        allow(module, f"{adapter}._request", "_url_fetch")
        for method in buys + sells:
            allow(module, f"{adapter}.{method}", "KIS order endpoint", "KIS POST", "_request")
        for method in inquiries:
            allow(module, f"{adapter}.{method}", "_request")
        allow(module, f"{adapter}.smart_buy", *buys)
        allow(module, f"{adapter}.smart_sell_all", *sells)
        for side, route in (("buy", "smart_buy"), ("sell", "smart_sell_all")):
            entry = f"async_{side}_stock"
            execution = f"_execute_{side}_stock"
            allow(module, f"{adapter}.{entry}", execution)
            allow(module, f"{adapter}.{execution}", route)
            allow(module, f"MultiAccount{adapter}.{entry}", entry)

    allow("stop_loss_quote.py", "StopLossQuoteSource._read", "_request")
    allow("kis_auth.py", "_url_fetch", "_request_once", "KIS POST")
    allow("kis_auth.py", "_request_once", "post")
    allow("kis_auth.py", "_request_token_with_retry", "post")

    allow("dispatch.py", "TradeDispatcher.__init__", "MultiAccountTradeDispatcher")
    for name in ("dispatch", "execute_queued_signal"):
        allow("dispatch.py", f"TradeDispatcher.{name}", "multi_account_dispatcher")
    allow("dispatch.py", "TradeDispatcher.dispatch", "_dispatch_serialized")
    allow("dispatch.py", "MultiAccountTradeDispatcher.dispatch", "_dispatch_serialized")
    allow("dispatch.py", "TradeDispatcher._dispatch_serialized", "_execute_legacy_trade",
          "_resolve_event_strategy", "_resolve_strategy", "execute")
    allow("dispatch.py", "TradeDispatcher._execute_legacy_trade", "async_buy_stock", "async_sell_stock")
    allow("dispatch.py", "TradeDispatcher._queue_strategy_name", "_resolve_strategy")

    allow("strategies/common.py", "execute_order", "async_buy_stock", "async_sell_stock")
    allow("strategies/balance_split.py", "BalanceSplitStrategy.execute", "_execute_kr", "_execute_us")
    for name in ("_execute_kr", "_execute_us"):
        allow("strategies/balance_split.py", f"BalanceSplitStrategy.{name}", "async_buy_stock")
    allow("strategies/balanced_risk.py", "BalancedRiskStrategy.execute", "execute")
    allow("strategies/score_max_capital.py", "ScoreMaxCapitalStrategy.execute", "execute")

    for filename, cls, methods in (
        ("bracket_exit", "BracketExitStrategy", ("execute",)),
        ("cooldown", "CooldownStrategy", ("execute",)),
        ("event_risk_off", "EventRiskOffStrategy", ("execute",)),
        ("limit_buffer", "LimitBufferStrategy", ("execute",)),
        ("profit_ladder", "ProfitLadderStrategy", ("execute",)),
        ("protective_exit", "ProtectiveExitStrategy", ("execute",)),
        ("risk_bracket", "RiskBracketStrategy", ("execute",)),
        ("score_max_capital", "ScoreMaxCapitalStrategy", ("execute",)),
        ("score_risk", "ScoreRiskStrategy", ("execute",)),
        ("score_weighted", "ScoreWeightedStrategy", ("execute",)),
        ("signal_trailing_stop", "SignalTrailingStopStrategy", ("_record_buy_and_execute", "_handle_sell")),
        ("stop_loss_sell", "StopLossSellStrategy", ("execute",)),
    ):
        module = f"strategies/{filename}.py"
        allow(module, "", "execute_order")
        for method in methods:
            allow(module, f"{cls}.{method}", "execute_order")

    return owners


def _references(node: ast.AST, scope: tuple[str, ...]):
    if isinstance(node, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
        # Decorators and default arguments run in the enclosing scope.
        for field, value in ast.iter_fields(node):
            if field != "body":
                values = value if isinstance(value, list) else (value,)
                for item in values:
                    if isinstance(item, ast.AST):
                        yield from _references(item, scope)
        for statement in node.body:
            yield from _references(statement, (*scope, node.name))
        return

    if isinstance(node, ast.Attribute) and isinstance(node.ctx, ast.Load):
        yield scope, node.lineno, node.attr
    elif isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load) and node.id != "post":
        yield scope, node.lineno, node.id
    elif isinstance(node, ast.ImportFrom):
        for alias in node.names:
            yield scope, node.lineno, alias.name
    elif isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "getattr":
        if len(node.args) >= 2 and isinstance(node.args[1], ast.Constant):
            yield scope, node.lineno, node.args[1].value
    elif isinstance(node, ast.Constant) and isinstance(node.value, str) and "/trading/order" in node.value:
        yield scope, node.lineno, "KIS order endpoint"
    elif isinstance(node, ast.keyword) and node.arg == "postFlag":
        if not (isinstance(node.value, ast.Constant) and node.value.value is False):
            yield scope, node.lineno, "KIS POST"

    for child in ast.iter_child_nodes(node):
        yield from _references(child, scope)


def _bypasses(source: str, module: str) -> list[str]:
    owners = _order_boundaries()
    return [
        f"{module}:{line} {'.'.join(scope[1:]) or '<module>'} references {reference}"
        for scope, line, reference in _references(ast.parse(source, filename=module), (module,))
        if reference in owners and scope not in owners[reference]
    ]


def test_order_submission_references_stay_on_guarded_routes():
    paths = sorted([*TRADING.glob("*.py"), *TRADING.glob("strategies/*.py")])
    violations = [
        violation
        for path in paths
        for violation in _bypasses(path.read_text(encoding="utf-8"), path.relative_to(TRADING).as_posix())
    ]
    assert not violations, "Use the dispatcher for signal execution:\n" + "\n".join(violations)


def test_order_boundary_scan_detects_direct_aliased_and_same_module_bypasses():
    examples = (
        ("stop_loss_watcher.py", "async def replay(trader):\n    await trader.async_sell_stock()", "async_sell_stock"),
        ("off_hours_queue.py", "from .kis_auth import _url_fetch as send", "_url_fetch"),
        ("dispatch.py", "class TradeDispatcher:\n    def replay(self):\n        return self._execute_legacy_trade", "_execute_legacy_trade"),
        ("domestic.py", "def replay(trader):\n    return getattr(trader, 'buy_market_price')", "buy_market_price"),
        ("new_order.py", "endpoint = '/uapi/overseas-stock/v1/trading/order-resv'", "KIS order endpoint"),
    )
    for module, source, reference in examples:
        violations = _bypasses(source, module)
        assert len(violations) == 1 and violations[0].endswith(f"references {reference}"), violations
