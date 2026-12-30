"""Offline parity checks for the strategy registry and its user guides."""

import dataclasses
import importlib
import inspect
import re
from pathlib import Path

import pytest

from trading import strategies
from trading.strategy_names import SUPPORTED_STRATEGY_NAMES, WEBUI_EDITABLE_STRATEGY_NAMES

ROOT = Path(__file__).resolve().parents[1]
PACKAGE = ROOT / "trading" / "strategies"
GUIDE = ROOT / "trading" / "STRATEGIES.md"
README = PACKAGE / "README.md"


def discover():
    result = []
    for path in sorted(PACKAGE.glob("*.py")):
        if path.stem in {"__init__", "common"}:
            continue
        module = importlib.import_module(f"trading.strategies.{path.stem}")
        configs = [obj for _, obj in inspect.getmembers(module, inspect.isclass)
                   if obj.__module__ == module.__name__ and dataclasses.is_dataclass(obj)
                   and hasattr(obj, "from_mapping")]
        assert len(configs) == 1, f"{path.name}: expected one config class"
        name_constant = path.stem.upper()
        result.append((path.stem, name_constant, getattr(module, name_constant), configs[0], module))
    return result


STRATEGIES = discover()


def options(config):
    # balanced_risk forwards the same mapping to its two component configs.
    if config is strategies.BalancedRiskStrategyConfig:
        return options(strategies.ScoreRiskStrategyConfig) | options(strategies.ProtectiveExitStrategyConfig)
    return {field.name for field in dataclasses.fields(config)}


def sections(text):
    matches = list(re.finditer(r"^## `([^`]+)`[^\n]*$", text, re.MULTILINE))
    return {match.group(1): text[match.end():matches[i + 1].start() if i + 1 < len(matches) else len(text)]
            for i, match in enumerate(matches)}


def test_registry_matches_discovered_modules():
    names = [name for _, _, name, _, _ in STRATEGIES]
    assert len(names) == len(set(names))
    assert len(SUPPORTED_STRATEGY_NAMES) == len(set(SUPPORTED_STRATEGY_NAMES))
    assert set(names) == set(SUPPORTED_STRATEGY_NAMES)
    for stem, constant, name, config, module in STRATEGIES:
        assert name == stem
        assert getattr(strategies, constant) == name
        assert getattr(strategies, config.__name__) is config
        strategy = getattr(module, config.__name__.removesuffix("Config"))
        assert getattr(strategies, strategy.__name__) is strategy
        assert {constant, config.__name__, strategy.__name__} <= set(strategies.__all__)


@pytest.mark.parametrize("stem,constant,name,config,module", STRATEGIES, ids=[x[0] for x in STRATEGIES])
def test_config_selection(stem, constant, name, config, module):
    assert config.from_mapping(None) is None
    assert config.from_mapping({"name": "another_strategy"}) is None
    assert isinstance(config.from_mapping({"name": name}), config)


# Record only the known field-level drift so unrelated defaults still fail normally.
DEFAULT_DRIFT = {
    ("score_risk", "score_bands"), ("score_weighted", "score_bands"),
    ("score_max_capital", "buy_score_bands"), ("score_max_capital", "sell_score_bands"),
    ("profit_ladder", "full_exit_reasons"), ("protective_exit", "full_exit_reasons"),
    ("balanced_risk", "score_bands"), ("balanced_risk", "full_exit_reasons"),
}


def default_cases():
    cases = []
    for _, _, name, config, _ in STRATEGIES:
        defaults = (config(buy=strategies.ScoreRiskStrategyConfig(), sell=strategies.ProtectiveExitStrategyConfig())
                    if name == "balanced_risk" else config())
        for field, expected in values(defaults).items():
            case = (name, config, field, expected)
            if (name, field) in DEFAULT_DRIFT:
                case = pytest.param(*case, marks=pytest.mark.xfail(strict=True, reason="Parser and dataclass defaults differ"))
            cases.append(case)
    return cases


def sample(option):
    if option in {"score_bands", "buy_score_bands", "sell_score_bands", "profit_bands"}:
        return {5: 0.5}
    if option in {"full_exit_reasons", "apply_to_signal_types", "risk_off_event_types"}:
        return ["CUSTOM"]
    if option == "runtime_path":
        return "parity-test-state.json"
    if option == "scope":
        return "ticker"
    if option.startswith("require_") or option.startswith("use_") or option == "fallback_to_signal_price":
        return False if option in {"use_stop_loss_price", "use_bracket_limit_price", "fallback_to_signal_price", "require_tracked_entry"} else True
    if option.endswith("percent") or option.endswith("fraction") or option.endswith("ratio") or option == "buy_size_multiplier":
        return 0.25
    return 3


def values(config):
    if isinstance(config, strategies.BalancedRiskStrategyConfig):
        return {**values(config.buy), **values(config.sell)}
    return {field.name: getattr(config, field.name) for field in dataclasses.fields(config)}


@pytest.mark.parametrize("name,config,field,expected", default_cases())
def test_parser_defaults_match_dataclass(name, config, field, expected):
    defaults = (config(buy=strategies.ScoreRiskStrategyConfig(), sell=strategies.ProtectiveExitStrategyConfig())
                if name == "balanced_risk" else config())
    assert values(config.from_mapping({"name": name}))[field] == values(defaults)[field]


@pytest.mark.parametrize("stem,constant,name,config,module", STRATEGIES, ids=[x[0] for x in STRATEGIES])
def test_guide_options_are_documented_and_consumed(stem, constant, name, config, module):
    guide = sections(GUIDE.read_text(encoding="utf-8"))
    assert name in guide
    for option in options(config):
        assert re.search(rf"(?:`{re.escape(option)}(?:`|:)|^\s+{re.escape(option)}:)", guide[name], re.MULTILINE), (name, option)
        baseline = values(config.from_mapping({"name": name}))
        changed = values(config.from_mapping({"name": name, option: sample(option)}))
        assert changed[option] != baseline[option], (name, option)


def test_webui_names_are_registered_and_documented():
    names = set(WEBUI_EDITABLE_STRATEGY_NAMES)
    assert names <= set(SUPPORTED_STRATEGY_NAMES)
    assert names <= set(sections(GUIDE.read_text(encoding="utf-8")))
    readme = README.read_text(encoding="utf-8")
    assert all(f"`{name}`" in readme for name in names)


def readme_cases():
    cases = []
    for _, _, name, config, _ in STRATEGIES:
        for item in {name} | options(config):
            case = (name, item)
            if (item != name and (name, item) != ("score_weighted", "min_score")) or name == "score_max_capital":
                case = pytest.param(*case, marks=pytest.mark.xfail(strict=True, reason="Missing from package README strategy entry"))
            cases.append(case)
    return cases


@pytest.mark.parametrize("name,item", readme_cases())
def test_package_readme_documents_strategy_options(name, item):
    text = README.read_text(encoding="utf-8")
    entry = re.search(rf"^- `{re.escape(name)}`:[^\n]*$", text, re.MULTILINE)
    assert entry and re.search(rf"`{re.escape(item)}(?:`|:)", entry.group())


@pytest.mark.parametrize("stem,constant,name,config,module", [pytest.param(*x, marks=pytest.mark.xfail(strict=True, reason="stop_loss_sell config is mutable")) if x[0] == "stop_loss_sell" else x for x in STRATEGIES], ids=[x[0] for x in STRATEGIES])
def test_configs_are_frozen(stem, constant, name, config, module):
    assert config.__dataclass_params__.frozen
