# Trading Strategy Guide

This file explains every strategy in `trading/strategies` in simple words.

Think of a **strategy** like a rule that tells the trading bot what to do when a signal arrives.
A signal can say things like:

- **BUY**: buy a stock.
- **SELL**: sell a stock.
- **EVENT**: remember that something important happened.

Only one strategy is selected by `signal_strategy.name` in `trading/config/kis_devlp.yaml`.
If `name` is empty, the bot uses the normal old behavior.
The maintained example uses aggressive pass-through defaults: BUY and SELL
signals are not filtered by score, reward/risk, cooldown, or risk-off rules.
Enabled sizing constraints still fail closed, and the broker can reject an
order when the account has no cash/position or the order itself is invalid.

## Quick list

| Strategy name | Easy idea | Works with |
| --- | --- | --- |
| `balance_split` | Split the cash into equal pieces and buy with one piece. | BUY |
| `balanced_risk` | Execute every trade signal, using risk data when available. | BUY and SELL |
| `score_max_capital` | Always act on valid BUY and SELL signals, using score-selected fractions of available cash or current holdings. | BUY and SELL |
| `score_weighted` | Weight BUY size by score; accept scoreless signals only when `min_score` is zero. | BUY |
| `score_risk` | Size from stop-loss risk when possible, otherwise use the broker default. | BUY |
| `risk_bracket` | Decide the buy size by how much money you are willing to risk. | BUY |
| `bracket_exit` | Sell only when an incoming signal reaches its target or stop-loss bracket. | SELL |
| `signal_trailing_stop` | Track signal prices and sell after a configured drawdown from the highest tracked price. | BUY and SELL |
| `profit_ladder` | Sell in steps as profit gets bigger, like climbing a ladder. | SELL |
| `protective_exit` | Exit urgent risks fully and take ordinary profits in steps. | SELL |
| `stop_loss_sell` | Sell at the stop-loss price sent by Pub/Sub. | SELL |
| `limit_buffer` | Move the limit price a little to help the order price. | BUY and SELL |
| `cooldown` | Optional duplicate guard; pass everything through by default. | BUY and SELL |
| `event_risk_off` | Optional event guard; never blocks or shrinks by default. | EVENT and BUY |

## How to choose a strategy

In `trading/config/kis_devlp.yaml`, set:

```yaml
signal_strategy:
  name: "balanced_risk"
```

The example config defaults to `balanced_risk`. Its defaults are intentionally
aggressive: score and reward/risk thresholds are disabled, missing optional
risk fields fall back to the broker's configured buy size, position caps are
disabled, and every SELL signal exits the full position.
Each strategy also has its own settings under `signal_strategy`.
The example config file shows the available setting names, but this guide explains what they mean.

## `balanced_risk` (recommended)

### In one sentence

`balanced_risk` uses `score_risk` for BUY signals and `protective_exit` for SELL signals.

### What it does

- Sends every otherwise valid BUY and SELL signal to the broker.
- Uses full score weight even when `buy_score` is missing.
- Uses stop-loss risk sizing when a usable stop is present.
- Falls back to the broker/config buy size when risk sizing is unavailable; an enabled constraint that permits less than one whole share rejects the BUY.
- Does not require `stop_loss` or `target_price`.
- Does not impose a position cap.
- Sells the full position for every SELL reason by default.

### Recommended defaults

```yaml
signal_strategy:
  name: "balanced_risk"
  min_score: 0
  score_bands:
    0: 1.0
  risk_amount_krw: 1000000
  risk_amount_usd: 2000
  max_position_amount_krw: 0
  max_position_amount_usd: 0
  require_stop_loss: false
  require_target_price: false
  min_reward_risk: 0
  profit_bands: {}
  default_sell_percent: 1.0
  full_exit_reasons:
    - stop_loss
    - risk_off
    - manual_exit
  use_stop_loss_price: true
```

These defaults are deliberately aggressive. The example remains in `demo`
mode so the operator still chooses when to connect the same policy to a real
account.

## `score_risk`

### In one sentence

`score_risk` uses signal risk data when available and otherwise still places the BUY. It never bypasses an enabled constraint by substituting an unconstrained broker default.

### Main settings

- `risk_amount_krw` / `risk_amount_usd`: maximum configured loss budget before score weighting. Finite inputs that overflow during risk-unit, position-cap, or order-notional calculations are rejected before broker submission.
- `max_position_amount_krw` / `max_position_amount_usd`: position notional caps.
- `min_score`: lowest accepted `buy_score` (0–100); default `0`. A positive minimum rejects a missing score before any broker call.
- `score_bands`: score thresholds mapped to a 0–1 risk-budget multiplier. Omitted or null mappings use the documented default `{0: 1.0}`; explicitly empty/non-mapping values and thresholds that collide after numeric normalization (such as `"05"` and `"5"`) are rejected before broker submission.
- A non-unit score weight requires usable risk-derived sizing; otherwise the BUY is rejected rather than ignoring the configured weight and using the broker default.
- `min_reward_risk`: minimum `(target_price - price) / (price - stop_loss)`; default `0` disables this filter. A positive minimum requires both a usable stop-loss and a target price even if `require_target_price` is `false`; missing data rejects before broker submission.
- `require_stop_loss` / `require_target_price`: both default to `false`.
- A risk budget constrains size only when the signal supplies a usable stop
  below the entry price. If the stop is absent or unusable and is not required,
  a risk budget by itself falls back to the broker/config default size.
- A maximum-position cap and a zero score weight remain fail-closed. If either
  applies and the combined constrained size is zero—including a maximum cap
  combined with a missing usable stop—the BUY is rejected.

### When it is useful

Use it when BUY signals sometimes contain useful risk fields and configured constraints must fail closed.

## `protective_exit`

### In one sentence

`protective_exit` sends every SELL signal and sells 100% by default.

### Main settings

- `full_exit_reasons`: reasons that immediately sell the full position.
- `stop_loss_sell_percent`: stop-loss fraction when `stop_loss` is not listed as a full-exit reason.
- `profit_bands`: optional profit thresholds; empty by default. The mapping may be empty but cannot be a list, have boolean thresholds, or contain numeric aliases (such as `"5"` and `"5.0"`) that would overwrite a SELL fraction.
- `default_sell_percent`: fallback fraction when no band or urgent reason matches.
- `use_stop_loss_price`: prefer the lower of `price` and `stop_loss` for a triggered stop-loss SELL.

### When it is useful

Use it when BUY signals should keep the legacy path but all SELL signals should share one protective exit policy.


## `stop_loss_sell`

### In one sentence

`stop_loss_sell` sells at the stop-loss price included in the incoming Pub/Sub signal.

### Kid-friendly example

You tell the bot, "If this stock falls to 180, sell it there."
In demo mode, an eligible SELL signal with `stop_loss: 180` uses 180 as the limit price.

### What it does

- It only handles **SELL** signals.
- It prefers `stop_loss` over `price` for the sell limit price.
- **Demo watcher exception:** a stop-loss SELL with the watcher-generated stable `stop_loss_{market}_{ticker}_{20-hex}` identity and `stop_loss` reason is submitted as a **market order** through the broker market-order path (bypassing optional signal strategies). This avoids leaving an emergency exit as an unfilled limit. Ordinary publisher SELLs retain their configured limit semantics; the ID format is not an authentication mechanism.
- For US stop-loss SELL signals where `price` has already moved below `stop_loss`, it uses the lower signal `price` so the KIS limit order is marketable instead of waiting for a recovery.
- If `stop_loss` is missing and `fallback_to_signal_price` is `true`, it uses the signal `price` instead.
- If neither usable price exists, it rejects the strategy execution instead of sending an unpriced sell.

### Main setting

- `fallback_to_signal_price`: whether to use `price` when `stop_loss` is missing, or when a US SELL arrives after `price` has already crossed below `stop_loss`.
  - Default: `true`.

### When it is useful

Use this when Pub/Sub already calculates a stop-loss price and you want the bot's default SELL behavior to honor that stop-loss.

## `balance_split`

### In one sentence

`balance_split` buys with one equal piece of the cash currently available.

### Kid-friendly example

You have 10 cookies. With the default `split_count: 1`, the strategy uses the
whole available cash balance for the signal.

### What it does

- It only handles **BUY** signals.
- It checks how much cash is available in the account.
- It divides that cash by `split_count`.
- It buys using that divided amount.

### Main setting

- `split_count`: how many equal pieces to split your available cash into.
  - Default: `1`, meaning all available cash.
  - Example: `2` means use about half the cash.
  - Example: `4` means use about one quarter of the cash.

### When it is useful

Use this when you do not want one BUY signal to spend all your cash.

## `score_max_capital`

### In one sentence

`score_max_capital` always submits valid BUY and SELL signals, using the signal score to choose what fraction of currently available cash to spend or what fraction of the current holding to sell.

### What it does

- It handles **BUY** and **SELL** signals. Valid trade signals are not rejected because their score is low or missing.
- For BUY, it reads current available cash and spends the positive fraction selected by `buy_score_bands`.
- For SELL, it sells the positive fraction of the current holding selected by `sell_score_bands`.
- The existing cash-reservation logic is used for BUY signals, so a stale broker cash balance is not repeatedly allocated to rapid successful buys.
- `buy_score` is the only score field in the current signal schema. A SELL signal without `buy_score` uses `missing_sell_score_ratio`.
- This is intentionally a high-risk strategy. It has no stop-loss, target-price, reward/risk, position-cap, cooldown, or risk-off filter of its own.

### Main settings

- `buy_score_bands`: score thresholds mapped to a **strictly positive** `0–1` fraction of available cash.
- `sell_score_bands`: score thresholds mapped to a **strictly positive** `0–1` fraction of the current holding. Both score-band maps reject explicit empty/non-mapping values, boolean thresholds, and duplicate normalized numeric keys; omitted/null maps retain the `{0: 1.0}` default.
- `missing_buy_score_ratio`: strictly positive cash fraction for a BUY without `buy_score`; default `1.0`.
- `missing_sell_score_ratio`: strictly positive holding fraction for a SELL without `buy_score`; default `1.0`.

Scores use the current `0–10` signal scale. A score selects the largest configured threshold that is less than or equal to the supplied score. Scores below the first threshold use that first threshold's ratio. Ratios of `0` are rejected at configuration time so a valid BUY or SELL is never silently suppressed.

### High-risk example

```yaml
signal_strategy:
  name: "score_max_capital"
  buy_score_bands:
    0: 0.60
    6: 0.85
    8: 1.00
  sell_score_bands:
    0: 0.25
    6: 0.60
    8: 1.00
  missing_buy_score_ratio: 1.00
  missing_sell_score_ratio: 1.00
```

With this example, every valid BUY executes. A score below 6 spends 60% of available cash; a score of 8 or higher spends all available cash. Every valid SELL also executes; a score below 6 sells 25% of the holding while a score of 8 or higher sells all of it. A SELL without a score sells all by default.

### When it is useful

Use it only when the incoming signal stream is deliberately trusted, the operator accepts high concentration and rapid turnover, and the goal is aggressive score-weighted deployment rather than risk filtering.

## `score_weighted`

### In one sentence

`score_weighted` buys a small, medium, or large amount depending on the signal's `buy_score`.

### Kid-friendly example

Imagine a teacher gives a stock idea a score.
A score of 60 gets a small snack.
A score of 90 gets a big snack.
Better score, bigger buy.

### What it does

- It only handles **BUY** signals.
- It reads `buy_score` from the signal.
- A missing score receives full weight **only when `min_score` is `0`**; a positive minimum rejects it before broker submission.
- Scores below the first configured band use that band's weight instead of being skipped.
- An explicitly selected `0.0` score-band weight rejects the BUY before broker submission, including when no base amount is configured; it never falls back to the broker's default order size.
- With the default `0: 1.0` band, every score uses the full base amount.
- A non-unit score weight without a configured positive base amount is rejected rather than silently using the unweighted broker default.

### Main settings

- `base_amount_krw`: base buy amount for Korean stocks.
- `base_amount_usd`: base buy amount for U.S. stocks.
- `min_score`: minimum accepted score (0–100); default `0`. When positive, missing and lower scores reject before broker submission.
- `score_bands`: score levels (integer thresholds from 0 to 100) and their weights. An omitted/null mapping uses `{0: 1.0}`; an explicit empty/non-mapping value, out-of-range/boolean threshold, or duplicate normalized numeric key is invalid and never silently falls back to full-size BUY.
  - Example: `60: 0.25` means buy 25% of the base amount when the score is at least 60.
  - Example: `90: 1.0` means buy 100% of the base amount when the score is at least 90.

### When it is useful

Use this when your signal has a confidence score and you want stronger ideas to get more money.

## `risk_bracket`

### In one sentence

`risk_bracket` chooses the buy size by looking at how much you could lose if the stop loss is hit.

### Kid-friendly example

You are playing a game and say, "I can lose only 1 sticker on this round."
The strategy checks the entry price and stop-loss price, then decides how many shares fit that sticker limit.

### What it does

- It only handles **BUY** signals.
- It needs an entry `price`.
- It usually needs `stop_loss` too.
- It calculates the gap between the buy price and the stop-loss price.
- If risk sizing is unavailable or produces no whole share, it falls back to the broker/config default buy size.
- It uses your risk budget to decide the buy amount.
- It can save bracket information like entry price, stop loss, and target price.

### Main settings

- `risk_amount_krw`: how much Korean won you are willing to risk.
- `risk_amount_usd`: how many U.S. dollars you are willing to risk.
- `max_position_amount_krw`: biggest Korean-stock position allowed by this strategy.
- `max_position_amount_usd`: biggest U.S.-stock position allowed by this strategy.
- A configured maximum-position cap is a hard limit: if no valid capped whole-share order can be sized, the signal is rejected before broker submission. A usable stop-loss risk budget smaller than one share's risk is also rejected, rather than falling back to an unconstrained broker default. When no hard cap is set and stop-loss data is unusable, the documented optional-stop broker fallback remains available.
- `require_stop_loss`: whether the signal must include `stop_loss`; even when this is `false`, include a meaningful `stop_loss` if you want normal stop-loss-based sizing.
- `require_target_price`: whether the signal must include `target_price`.

### When it is useful

Use this when you care more about "how much can I lose if I am wrong?" than "how much should I spend?"

## `bracket_exit`

### In one sentence

`bracket_exit` releases a SELL order only when the incoming signal price has reached its own `target_price` or `stop_loss`.

### What it does

- It only handles **SELL** signals.
- A price at or below `stop_loss` uses `stop_loss_sell_percent`.
- A price at or above `target_price` uses `target_sell_percent`.
- A `sell_reason` listed in `full_exit_reasons` always exits the full position.
- A signal still inside both brackets is rejected, unless `fallback_sell_percent` is set above `0`.
- It uses no quote feed, indicator, or external market-data lookup; it evaluates only the values carried by each incoming signal.

### Main settings

- `target_sell_percent`: fraction to sell when `price >= target_price`; default `0.5`.
- `stop_loss_sell_percent`: fraction to sell when `price <= stop_loss`; default `1.0`.
- `fallback_sell_percent`: optional fraction to sell when neither bracket is hit; default `0.0`, which rejects the signal.
- `full_exit_reasons`: optional `sell_reason` values that always sell the full position. The default list is `risk_off` and `manual_exit`.
- `use_bracket_limit_price`: when true, target exits use `target_price` and stop-loss exits use the lower of `price` and `stop_loss` as the submitted limit price.

### Example

```yaml
signal_strategy:
  name: "bracket_exit"
  target_sell_percent: 0.50
  stop_loss_sell_percent: 1.0
  fallback_sell_percent: 0.0
```

### When it is useful

Use it when the signal producer already supplies price, target, and stop-loss values and should decide when an exit is eligible.

## `signal_trailing_stop`

### In one sentence

`signal_trailing_stop` records the highest observed BUY or SELL signal price for each market/ticker pair, then releases a SELL only after the incoming price falls to the configured trailing-stop level.

### What it does

- It handles **BUY** and **SELL** signals.
- A successful BUY stores its signal price as the initial high-water mark.
- Later BUY or SELL signals can raise that high-water mark, but never lower it.
- A SELL signal is rejected until `price <= high_price × (1 - trail_percent / 100)`.
- A fully executed trailing-stop SELL removes the stored high-water mark. Partial sells retain it for later signals.
- Its state is stored locally in `runtime/signal_trailing_stops.json`; it does not fetch prices, calculate indicators, or change broker behavior.

### Main settings

- `trail_percent`: drawdown percentage from the highest tracked signal price that releases a SELL; default `8.0` and must be greater than `0` and less than `100`.
- `sell_fraction`: position fraction to sell after the trailing stop is crossed; default `1.0`.
- `require_tracked_entry`: require a successful BUY signal recorded by this strategy before considering a SELL; default `true`.
- `runtime_path`: optional local path for the high-water-mark state file.

### Example

```yaml
signal_strategy:
  name: "signal_trailing_stop"
  trail_percent: 8.0
  sell_fraction: 1.0
  require_tracked_entry: true
```

### When it is useful

Use it when signals arrive frequently enough to update a local high-water mark and you want the signal stream itself, rather than a price-data integration, to decide when a trailing exit becomes eligible.

## `profit_ladder`

### In one sentence

`profit_ladder` sells different portions as profit reaches different levels.

### Kid-friendly example

Imagine climbing stairs.
At the first stair, you sell a little.
At the next stair, you sell more.
At the top stair, you may sell all.

### What it does

- It only handles **SELL** signals.
- It reads `profit_rate` from the signal when available.
- It chooses a sell fraction from `profit_bands` when configured.
- It sells everything for configured full-exit reasons such as risk off.
- Stop-loss and configured full-exit reasons take precedence over profit bands.

### Main settings

- `profit_bands`: profit levels and how much to sell. Empty mappings remain valid; malformed non-mappings, boolean keys, and duplicate normalized numeric thresholds are rejected rather than silently choosing a different SELL fraction.
  - Example: `5: 0.25` means sell 25% when profit is at least 5%.
  - Example: `20: 1.0` means sell 100% when profit is at least 20%.
- `stop_loss_sell_percent`: how much to sell when the reason is `stop_loss`.
- `default_sell_percent`: how much to sell if no special band or reason applies.
- `full_exit_reasons`: reasons that always sell the whole position, even when `profit_rate` also matches a partial profit band.

### When it is useful

Use this when you want to take profit step by step instead of selling everything at once.
The default `profit_bands: {}` and `default_sell_percent: 1.0` sell everything.

## `limit_buffer`

### In one sentence

`limit_buffer` changes the limit price a tiny bit before placing the order.

### Kid-friendly example

If a toy costs 100 coins and you really want to buy it, you might offer 100.1 coins.
If you want to sell a toy, you might accept 99.9 coins.
That tiny change is the buffer.

### What it does

- It handles **BUY** and **SELL** signals.
- It requires the signal to include `price`.
- For BUY, it can raise the limit price by a small percent.
- For SELL, it can lower the limit price by a small percent.
- It rounds prices for U.S. and Korean markets.
- For Korean stocks, tick rounding happens after the buffer is added or subtracted, so a small buffer can round back to the original price when `kr_tick_rounding` is larger than the buffered price change.

### Main settings

- `buy_buffer_percent`: how much to raise the BUY limit price.
- `sell_buffer_percent`: how much to lower the SELL limit price.
  - Both default to `5.0` for aggressive fill probability.
- `us_price_decimals`: how many decimal places to keep for U.S. prices.
- `kr_tick_rounding`: how to round Korean stock prices by tick size; choose a buffer large enough to survive this rounding if you need the limit price to move.

### When it is useful

Use this when you want limit orders but also want a small cushion so they are more likely to fill.

## `cooldown`

### In one sentence

`cooldown` can stop duplicate trades, but its default is full pass-through.

### Kid-friendly example

After eating candy, a parent says, "Wait one hour before eating more candy."
That waiting time is the cooldown.

### What it does

- `apply_to_signal_types` is empty by default, so every signal passes.
- It checks whether the same key traded recently.
- If the key is still cooling down, it rejects the trade.
- If enough time has passed, a **verified resolved** entry may permit a new trade. Accepted/unknown orders remain pending regardless of age until broker-authoritative reconciliation.
- Existing state records that lack a boolean `pending` field are ambiguous legacy evidence. They block new protected orders and require operator reconciliation; do not delete or mark them resolved solely because the cooldown expired.

### Main settings

- `window_minutes`: how long to wait before allowing the same key again.
- `apply_to_signal_types`: signal types protected by cooldown, such as `BUY`.
- `scope`: what counts as "the same thing".
  - `market_ticker` uses market, ticker, and signal type together.
  - `ticker` uses only the ticker.

### When it is useful

Add signal types explicitly only when duplicate suppression is desired.

## `event_risk_off`

### In one sentence

`event_risk_off` can react to danger events, but its default never blocks or shrinks BUY orders.

### Kid-friendly example

If the playground is wet, the teacher writes "wet playground" on the board.
Until the note is old, kids cannot run there, or they must be extra careful.

### What it does

- It handles **EVENT** signals and **BUY** signals.
- `risk_off_event_types` is empty by default, so no blocking state is recorded.
- `buy_size_multiplier` defaults to `1.0`, preserving the full BUY size.

### Main settings

- `risk_off_event_types`: event names that mean danger, such as `RISK_OFF`.
- `risk_off_window_minutes`: how long the danger note stays active.
- `buy_size_multiplier`: how much to multiply BUY size while risk-off is active.
  - `0.0` means block the BUY.
  - `0.5` means use half of the explicit `buy_amount` in the signal.
  - If the BUY signal does not include `raw.buy_amount`, the multiplier cannot shrink the broker/config default order size; it passes no custom buy amount.

### When it is useful

Use this when news, market stress, or another event should temporarily stop new buying.

## `stop_loss_watcher` (Real-Time Background Stop-Loss Monitor)

### In one sentence

The watcher can trigger an automatic SELL in demo mode after account and position checks. Real-mode automatic stop SELLs require verified cross-channel broker execution. Until that requirement is met, the dispatcher also rejects real-mode BUYs with a positive `stop_loss` or an automatic trailing-stop strategy before queueing or submission, including during replay.

### What it does

- Tracks positions purchased with a positive `stop_loss` in `runtime/stop_loss_positions.json`.
- Does **not** clear protection when a SELL order is merely accepted. A fresh confirmed zero holding and no unresolved BUY attribution are required before cleanup.
- Polls current market prices via KIS API during market hours (KR & US).
- Protects KIS API rate limits by enforcing an interval delay (`request_interval_seconds: 0.2`) between ticker price queries.
- Reuses one trader per market across poll cycles and only queries the account balance (`inquire-balance`) when a stop is hit or every `holding_check_interval_seconds` (default: 60) to reconcile already-sold positions, instead of on every 5-second poll.
- When `current_price <= stop_loss`, the watcher may generate an internal `SELL` signal with `sell_reason="stop_loss"` only for an explicitly confirmed tracker and only when the durable ledger contains no unresolved or un-attributable BUY risk. A broker receipt is not a fill.

### Configuration

```yaml
stop_loss_watcher:
  enabled: true                 # enable background stop-loss monitoring
  poll_seconds: 5.0             # check interval in seconds (default: 5.0)
  request_interval_seconds: 0.2 # delay between quotes for rate-limit protection (default: 0.2)
  holding_check_interval_seconds: 60.0 # how often to reconcile holdings via balance inquiry (default: 60.0)
```

## Adding a new strategy

When developers add a new strategy in `trading/strategies`, they must also update this file.
Users should be able to open this guide and understand every available strategy without reading Python code.




### Watcher-origin stop SELL trust boundary

An inbound signal's `signal_id` and `sell_reason` are **not** proof that it came from the internal stop-loss watcher. Only a runtime-only marker set by `StopLossWatcher` after its persisted-position checks may bypass configured signal strategies for an emergency market SELL. The JSON parser deliberately ignores any publisher-supplied `internal_watcher_stop` field. Broker order acceptance still does not prove a fill; unresolved BUY attribution remains blocked pending authoritative reconciliation.

The watcher `stop_loss_<market>_<ticker>_<20-hex>` signal-ID namespace is reserved across `signal_id`, `event_id`, and legacy `id`. Inbound BUY/SELL/EVENT payloads cannot reserve or replay this namespace; the internal watcher must supply the trusted runtime marker. This also prevents a publisher from poisoning a future watcher's durable deduplication claim.


### Legacy opaque execution-ledger quarantine (broker fill safety)

Historical ledger entries created before per-order BUY intent provenance may contain
only an opaque execution identity and a protected status (`in_progress`,
`unknown`, `executed`, etc.). Such a record cannot establish whether an old
BUY will fill later, which instrument it affected, or which account owns it.
**Do not infer that an absent `order_intent` means no pending BUY.** The
stop-loss watcher and its dispatch preflight conservatively block automatic
stop SELL and zero-holdings tracker deletion for *all* instruments while any
protected opaque legacy record remains. This is an availability limitation,
not automatic fill reconciliation or proof of protected exposure.

New SELL attempts persist `order_side="SELL"` in the same atomic pre-submit
claim so that their protected ledger entries do not trigger this global
legacy-BUY quarantine. New BUY attempts continue to persist non-actionable
`order_intent` with hashed account scope. No legacy record is silently
migrated to SELL, cleared, or treated as broker-authoritatively filled.

Before enabling automated trading on an upgraded installation, an operator
must reconcile each historical opaque protected order with broker order IDs,
fills, cancellations, remaining quantities and account-specific holdings,
then follow a separately reviewed recovery procedure. Never delete ledger
claims or re-enable automatic stops solely because a timeout has elapsed.
No real/demo KIS broker integration is established by mock-only tests.

### WebUI manual-order durable intent (mock-tested only)

An explicitly armed WebUI order receives a server-generated, per-ticket signal ID
so a second intentional manual ticket is not suppressed as a replay of the first.
The WebUI uses the same durable execution claim and per-account BUY intent
fencing as the automatic dispatcher; disabling automatic signal deduplication
must never bypass the pre-submit BUY provenance write. A failed ledger write
blocks broker submission. A timeout or accepted order remains unresolved even
if aggregate holdings are zero or positive; no automatic stop SELL is justified
without broker-authoritative fill attribution. Manual re-arming is a new order
and may duplicate an unresolved broker order: reconcile first. These rules do
not constitute real or demo KIS fill verification or permission for live trading.
