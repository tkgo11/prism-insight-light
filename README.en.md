# PRISM-INSIGHT Light Guide

PRISM-INSIGHT Light is a lightweight fork of the original **PRISM-INSIGHT** project that keeps only the trading execution runtime.

```text
GCP Pub/Sub -> signal validation -> Korea Investment & Securities (KIS) Korean/US stock orders
```

> Automated trading can lose money. Start with `demo` mode and `--dry-run` before using real accounts. The example configuration intentionally uses aggressive 100% sizing and automatic USD exchange; review [the strategy guide](trading/STRATEGIES.md) and set explicit limits before live trading.

## Respect the original creator

This repository is based on the original PRISM-INSIGHT project by **dragon1086**.

- Original project: <https://github.com/dragon1086/prism-insight>
- Sponsor the original creator: <https://github.com/sponsors/dragon1086>

If this lightweight version helps you, please also visit the original project and consider sponsoring the original creator.

## Purpose of this fork

This fork removes analysis, reporting, and broad integration features so the remaining code is easier to run and understand.

It focuses on:

- receiving Pub/Sub messages and validating them as trading signals;
- routing Korean and US stock orders through the KIS API;
- checking market hours and off-hours policy;
- queueing demo trades outside market hours;
- running with Docker and optional cron automation;
- optionally fetching signal-like posts from a public Telegram channel.

## Main files

| Path | Purpose |
| --- | --- |
| `subscriber.py` | Main Pub/Sub subscriber entrypoint |
| `trading/` | KIS auth, Korean/US order routing, signal validation, market-hours logic, off-hours policy |
| `trading/config/kis_devlp.yaml.example` | Example KIS configuration |
| `check_pubsub_readiness.py` | Pub/Sub configuration readiness check |
| `install_prism_docker.sh` | Linux one-click Docker installer |
| `setup_subscriber_docker_crontab.sh` | Docker container and cron automation helper |
| `tests/` | Regression tests for the remaining runtime |

## Removed scope

This lightweight fork does not include:

- analysis/orchestration/report generation;
- the legacy Telegram delivery pipeline, Firebase, Redis, dashboards, or mobile integrations;
- trigger screening and publisher flows;
- non-trading documentation, examples, and tests.

## Quick start

### 1. Install Python dependencies

```bash
pip install -r requirements.txt
```

### 2. Configure environment variables

Copy `.env.example` to `.env`, then fill in the values.

```bash
cp .env.example .env
chmod 600 .env
```

Then configure:

```bash
GCP_PROJECT_ID=your-project-id
GCP_PUBSUB_SUBSCRIPTION_ID=your-subscription-id
GCP_CREDENTIALS_PATH=/absolute/path/to/service-account.json
TELEGRAM_SIGNAL_CHANNEL_URL=https://t.me/stock_ai_agent
TELEGRAM_FETCH_PAGES=3
KIS_RATE_LIMIT_RETRY_ATTEMPTS=10
KIS_RATE_LIMIT_RETRY_BASE_SECONDS=1.0
KIS_RATE_LIMIT_RETRY_MAX_SECONDS=5.0
```

Telegram posts are processed oldest first within the newest fetched batch.
Seen-post state is scoped by channel. On upgrade, an old ID-only state file is
bound to the first configured channel; keep the original channel for that first
startup, or reconcile its history before switching. Polling pauses if this state
cannot be read or durably saved. The broker execution ledger remains the order
deduplication boundary when multiple subscribers run concurrently.

The required Pub/Sub identifiers are:

- `GCP_PROJECT_ID`
- `GCP_PUBSUB_SUBSCRIPTION_ID`

`GCP_CREDENTIALS_PATH` is optional when the host already has valid Google Application Default Credentials (ADC). The one-click Docker installer still asks for an explicit service-account file so it can mount that credential into the container.

### 3. Configure KIS

Copy the example KIS config to the live config path.

```bash
cp trading/config/kis_devlp.yaml.example trading/config/kis_devlp.yaml
chmod 600 trading/config/kis_devlp.yaml
```

The bundled example defaults to **demo**, but `auto_trading: true` can still
submit **paper** orders. Use `--dry-run` or set `auto_trading: false`
until ready. If no operator KIS configuration exists, the runtime will not
infer live trading from the example. An explicitly missing config path is an
error; real trading requires an explicit configuration selecting `real`.

Recommended first-run flow:

1. keep `default_mode: demo`;
2. enter a paper-trading account and paper App Key/Secret;
3. confirm `auto_trading` and account settings;
4. run with `--dry-run`;
5. only then configure real accounts if needed.

### Multi-account automatic trading

Existing deployments remain **single-account by default**. To execute each validated automatic signal independently across every configured, enabled account that matches the selected mode and signal market, opt in explicitly:

```yaml
multi_account_trading:
  enabled: true

accounts:
  - name: "Demo KR A"
    enabled: true
    mode: demo
    market: kr
    account: "12345678"
    product: "01"
    app_key: "..."
    app_secret: "..."
    buy_amount_krw: 100000

  - name: "Demo KR B"
    enabled: true
    mode: demo
    market: kr
    account: "87654321"
    product: "01"
    app_key: "..."
    app_secret: "..."
    buy_amount_krw: 300000
```

The dispatcher filters disabled, wrong-mode, and market-incompatible accounts before execution. Each eligible account runs the existing strategy with its own account-bound KIS environment, credentials, balance/positions, risk and sizing settings. Broker work is serialized intentionally because KIS environment activation is shared; failure or authentication loss for one account is collected as a per-account result and does not stop the remaining eligible accounts.

Off-hours queue records preserve opaque target-account identities and replay only the original eligible targets. Automatic signal/account executions use a durable seven-day execution ledger to suppress duplicate Pub/Sub deliveries, restarts, retries, and ambiguous network replays. A queued target that has since been disabled, removed, or made market-incompatible is skipped deterministically. Dry-run exercises the same account selection and returns a per-account simulation without placing orders.

### USD auto-exchange for US buys

US stock buy sizes are configured in USD. The aggressive example configuration enables KIS KRW-to-USD exchange buying power by default. Disable `auto_exchange_usd_on_buy` or set a finite `max_auto_exchange_krw` before live trading if that exposure is not intended:

```yaml
auto_exchange_usd_on_buy: true
max_auto_exchange_krw: 500000   # optional per-order KRW cap
```

The implementation uses the KIS overseas stock buyable-amount inquiry field `echm_af_ord_psbl_amt` (amount orderable after exchange) and then submits the normal US stock order. Test with `default_mode: demo` or a small real order before relying on it.

## Pub/Sub readiness check

Run this from the repository root on the host/source tree:

```bash
python check_pubsub_readiness.py
```

Set `GCP_PROJECT_ID` and `GCP_PUBSUB_SUBSCRIPTION_ID` first. Also set `GCP_CREDENTIALS_PATH` unless the host already has valid ADC.
The Docker image also includes the checker. Override its default subscriber command and mount the configured service-account file, for example:

```bash
docker run --rm --env-file .env \
  -e GCP_CREDENTIALS_PATH=/app/runtime/gcp-credentials.json \
  -v /absolute/path/to/service-account.json:/app/runtime/gcp-credentials.json:ro \
  pubsub-trader python check_pubsub_readiness.py
```

## Running the subscriber

### Dry run, no live orders

```bash
python subscriber.py --dry-run
```

### Live mode

```bash
python subscriber.py
```

Before live mode, verify your KIS accounts, App Key/Secret values, Pub/Sub subscription, and service-account permissions.

### Optional raw Pub/Sub payload log

The normal subscriber log records message metadata, validation, dispatch, and acknowledgement events. To keep unparsed Pub/Sub payloads in a separate file for debugging, opt in with either the CLI flag or environment variable:

```bash
python subscriber.py --raw-pubsub-log-file logs/raw_pubsub.log
# or
RAW_PUBSUB_LOG_FILE=logs/raw_pubsub.log python subscriber.py
```

Raw Pub/Sub logging is disabled by default because payloads may contain sensitive signal metadata. When enabled, each raw payload is written to the separate KST-rotated log file as one JSON object containing the Pub/Sub context, byte count, and UTF-8 decoded payload.

## Signal message contract

Inbound Pub/Sub messages may use these fields.

| Field | Meaning |
| --- | --- |
| `type` | `BUY`, `SELL`, or `EVENT` |
| `ticker` | Stock code or ticker |
| `company_name` | Company name |
| `market` | `KR` or `US` |
| `price` | Current/reference price |
| `target_price` | Target price |
| `stop_loss` | Stop-loss price |
| `buy_score` | Buy score |
| `rationale` | Signal rationale |
| `profit_rate` | Profit rate |
| `sell_reason` | Sell reason |
| `buy_price` | Buy price |
| `event_type` | Event category |
| `source` | Source URL |
| `event_description` | Event description |
| `signal_id` / `event_id` / `id` | Optional stable upstream identifiers; used for durable duplicate suppression in preference order `signal_id` → `event_id` → `id` |
| `timestamp` | Optional signal generation time (ISO-8601 or epoch seconds/ms/µs); naive ISO strings are read as KST |
| `published_at` | Optional publish timestamp; used as a fallback when `timestamp` is absent |
| `valid_until` | Optional absolute expiry; a signal is never executed after this instant |
| `schema_version` | Optional publisher schema marker; logged but not required |

Behavior:

- `BUY` / `SELL`
  - market open: execute;
  - market closed + demo mode: queue until the next market open;
  - market closed + real mode: submit only during a broker-supported off-hours window; otherwise queue without dropping the acknowledged signal;
  - failed queued attempts are quarantined for operator review instead of being retried blindly.
- `EVENT`: log and ack, with no trade.
- malformed or unsupported payload: log and ack.
- signals rejected by the receiver-side safety gate: log, audit, and ack — redelivery cannot make stale or contradictory data valid.

### Receiver-side signal safety gate

Because the upstream publisher is not modified and cannot be fully trusted, every inbound signal passes a two-stage safety gate (`trading/signal_safety.py`) before any KIS order is submitted.

**At receipt** (per Pub/Sub message):

- ticker/market consistency — a six-digit code must be labelled `KR`, a numeric-only ticker labelled `US` (or a malformed symbol) is rejected;
- semantic sanity — positive finite reference price, plausible `target_price`/`stop_loss`/`buy_price`/`profit_rate` values, and no contradictory BUY brackets (e.g. `stop_loss >= price` or `target_price <= price`);
- timestamp sanity — `timestamp`/`published_at`/`valid_until` are parsed when present; expired `valid_until`, timestamps beyond `SIGNAL_MAX_FUTURE_SKEW_SECONDS` in the future, and signals older than the coarse queued bound are rejected;
- missing timestamp metadata never rejects by itself unless `SIGNAL_STRICT_TIMESTAMP=true`; the Pub/Sub `publish_time` still bounds staleness when present.

**Immediately before broker submission** (including off-hours queue replay):

- expiry and staleness are re-checked — a signal that was valid at intake but aged past `SIGNAL_MAX_AGE_*_SECONDS` (live path) or `SIGNAL_QUEUED_MAX_AGE_SECONDS` (queued path) is never submitted;
- when `SIGNAL_FRESH_QUOTE_ENABLED=true` (default), the signal's claimed `price` is compared against a fresh KIS quote fetched through the existing KR/US quote methods: `abs(quote - price) / price` must stay within `SIGNAL_PRICE_DEVIATION_BUY` / `SIGNAL_PRICE_DEVIATION_SELL`;
- a failed or unavailable quote lookup is treated as transient — the order is deferred and Pub/Sub redelivers (or the queued item stays pending); nothing is submitted on an unverifiable price;
- dry-run mode never performs quote lookups, so it stays fully testable offline.

The quote provider caches per-market traders and short-TTL quotes (`SIGNAL_QUOTE_CACHE_SECONDS`, default 5 s) so duplicate deliveries and multi-account fan-out do not multiply KIS traffic.

**ACK/NACK model**: permanently invalid or suspicious input (malformed payload, semantic/ticker mismatch, stale, excessive price deviation) is acknowledged after being logged and audited — redelivery cannot fix it. Transient pre-submission failures (busy broker serialization lock, unavailable fresh quote, full durable queue) are nacked so Pub/Sub retries. Ambiguous post-submission outcomes stay fail-closed in the execution ledger (`unknown`) and are never retried automatically.

Rejected or suppressed signals are appended to a bounded JSONL audit file (`runtime/signal_rejections.jsonl` by default; `SIGNAL_AUDIT_ENABLED`/`SIGNAL_AUDIT_PATH`/`SIGNAL_AUDIT_MAX_ENTRIES`) with reason codes such as `stale_signal`, `future_timestamp`, `invalid_market`, `semantic_validation_failed`, `price_deviation`, `fresh_quote_unavailable`, `duplicate_signal`, and `expired_queued_signal`. No secrets or account identifiers are recorded.

**Limitations**: validation is only as strong as the metadata supplied — a payload without any timestamp can only be bounded by the Pub/Sub `publish_time` and the queue `enqueued_at`; a fresh-quote check validates price sanity, not signal quality; and the gate cannot detect a fabricated but internally consistent signal. Keep `SIGNAL_SAFETY_ENABLED=true` (default); `SIGNAL_SAFETY_ENABLED=false` is an emergency kill switch only.

### Automatic execution safety

Automatic Pub/Sub, off-hours queue replay, and stop-loss signals are claimed in a durable execution ledger before the broker call. Redelivery or process restart therefore cannot place a second automatic order for the same signal/account identity. The execution identity prefers stable upstream identifiers (`signal_id` → `event_id` → `id`) and otherwise falls back to a canonical payload fingerprint with transport-only fields (`message_id`, `published_at`, `delivery_attempt`, …) scrubbed, so a replayed delivery of the same logical signal still dedupes while distinct signals for the same ticker do not collapse.

- An explicit KIS rejection is recorded as `failed`.
- Timeouts, connection loss, response-parsing failures, and other outcomes where broker acceptance cannot be proven are recorded as `unknown` and are **not retried automatically**.
- Broker workflows from sibling processes such as the subscriber, standalone WebUI, or cron jobs are serialized with a shared file lock.
- The stop-loss watcher blocks SELL when the actual holding quantity cannot be confirmed; a damaged stop-loss ledger is not treated as an empty ledger.
- WebUI manual orders are intentionally outside the seven-day automatic-signal dedupe because users may deliberately repeat them. Existing CSRF, single-use ticket, and arming-phrase protections still apply.

If an `unknown` outcome appears, inspect KIS order/execution history before taking operator action. The runtime deliberately does not auto-retry it.

## Telegram signal poller and supplementary helper

`trading.telegram_fetch` and the subscriber's `TelegramSignalWorker` can fetch, parse, and periodically ingest signal posts from Telegram public preview pages.

- Default channel: `https://t.me/stock_ai_agent` (Korean), publicly readable at <https://t.me/s/stock_ai_agent> without Telegram login.
- Fetch source format: `https://t.me/s/<channel>`
- Runtime behavior:
  - When `subscriber.py` runs, `TelegramSignalWorker` starts in the background and polls the Telegram channel periodically (default: 60s).
  - Signals already processed via Pub/Sub or prior runs are automatically deduplicated and suppressed by `multi_account_execution_ledger.json`.
  - **New or missed signals not seen on Pub/Sub are validated through `SignalSafetyGate` and dispatched or queued automatically**.
  - Can be disabled via `--disable-telegram-poller` CLI flag or `TELEGRAM_POLLER_ENABLED=false` in `.env`.
- Supported parsed post shapes:
  - JSON bodies matching the signal contract above;
  - labeled English text posts such as `New Buy`, `Sell`, and `Event`.
  - Korean `신규 매수 | 종목명 (코드)` and `매도: 종목명(코드)` posts, including Korean price labels and initial slot allocation. For example, `1슬롯의 24%로 시작` maps to `position_fraction=0.24` of the locally configured order budget. Korean new buys without a recognized initial allocation are rejected.

Korean hold notices (`매수 보류`), additional-buy updates, stop adjustments, partial-sell notices, portfolio reports, and conditional trading prose are not interpreted as new trade instructions. Public history pagination keeps the latest requested posts in chronological order. Existing English and JSON inputs remain supported.

If an existing `.env` selects the previous channel, change it to `TELEGRAM_SIGNAL_CHANNEL_URL=https://t.me/stock_ai_agent`; explicit environment settings still override the default.

### Other language channels and preview backups

The [upstream README](https://github.com/dragon1086/prism-insight/blob/e137c14e65690aa7bb312bad572c2ea2c7512e9e/README.md#L136-L140) lists these official channels:

| Language | Channel |
| --- | --- |
| Korean (primary) | <https://t.me/stock_ai_agent> |
| English | <https://t.me/prism_insight_global_en> |
| Japanese | <https://t.me/prism_insight_ja> |
| Chinese | <https://t.me/prism_insight_zh> |
| Spanish | <https://t.me/prism_insight_es> |

The read-only WebUI preview tries English, Japanese, Chinese, and Spanish in that order if its configured official source cannot be fetched. It selects the first readable source and reports the actual channel and whether a backup was used. It does not switch sources simply because a readable page has no recognized trading signals. An explicit channel override checks only that channel, and a custom primary does not inherit the official backups automatically.

Set `TELEGRAM_PREVIEW_BACKUP_CHANNEL_URLS` to a comma-separated list to customize the order; set it blank to disable preview backups. At most four distinct backups are attempted, each with the displayed per-source page/post limits. A public-preview failure may also use the separately configured authenticated reader. This does not establish that a backup is currently available: on 2026-11-10, all four alternate public-history URLs redirected to landing pages without readable posts, while the Korean primary worked.

Automatic trading ingestion remains on `TELEGRAM_SIGNAL_CHANNEL_URL`. Translated copies have different channel IDs, message IDs, text, and publication times, and no verified shared event ID was found. Automatic failover and recovery could therefore submit the same logical trade twice. The existing trade deduplication is not weakened to enable that switch. English and Korean labeled trade parsing is supported; Japanese, Chinese, and Spanish posts are available for manual preview, and unrecognized text is not translated into orders.

Example:

```python
from trading.telegram_fetch import fetch_signal_messages

signals = fetch_signal_messages(pages=3)
for item in signals:
    print(item.signal.signal_type, item.signal.ticker, item.signal.price)
```

Notes:

- The canonical validation target remains the JSON signal contract above.
- Telegram public previews may hide post history depending on the requesting environment.
- A channel can exist in Telegram while its public web history redirects or embeds say “Please open Telegram to view this post.” In that case, configure authenticated history below. Without a configured account, fetching raises `TelegramFetchError` and the WebUI shows **Unavailable**.
- The WebUI preview uses `TELEGRAM_SIGNAL_CHANNEL_URL` when no channel override is entered, falling back to the default channel when unset or blank.
- The Telegram post URL is treated as the canonical `source`; a message-provided `Source:` line is preserved only as additional content metadata.

### Authenticated history for channels without public web previews

The fetcher can fall back to Telegram's API using a user account that can read the same public broadcast channel. Private conversations, Saved Messages, groups, and invite links are not accepted. This retrieves actual recent messages and their original timestamps; it does not use search snippets or post-description metadata as trading signals.

1. Create your own Telegram application credentials at <https://my.telegram.org/apps>.
2. Set these values in your local `.env` (keep real credentials private):

   ```dotenv
   TELEGRAM_API_ID=your-numeric-api-id
   TELEGRAM_API_HASH=your-api-hash
   TELEGRAM_SESSION_PATH=/absolute/private/path/telegram-history.session
   ```

3. Install the requirements, then run `python -m trading.telegram_login` in your own terminal. Complete Telegram's phone/code/2FA prompts there. This setup command signs in; it does not start the subscriber or trading runtime.
4. Configure those same three variables on the runtime host and securely place the generated session file at `TELEGRAM_SESSION_PATH`. For Docker, mount it as a read-only secret file; never bake it into the image. Restart the WebUI/subscriber to load environment changes.
5. Use the WebUI's read-only Telegram preview with the channel override left blank. It still uses `https://t.me/stock_ai_agent` unless you configure another source.

The session file grants access to your Telegram account. Keep it outside the repository, restrict file permissions, and never paste it, login codes, or API credentials into chat. If exposed, revoke that session in Telegram's Devices settings. Runtime fetching never prompts for login, joins channels, sends messages, or marks messages read. It reads the session into memory without rewriting the file, so the WebUI and poller can share a read-only mount. Missing authorization, inaccessible history, timeouts, and API errors fail closed. The existing subscriber still validates and handles fetched signals through its normal trading controls.

Outbound connectivity to Telegram's MTProto servers is required in addition to HTTPS access to `t.me`. Authenticating a real account must be completed by the operator; automated tests use an injected client and do not establish account access.

## Docker usage

### Linux one-click installer

On a Linux host, download, inspect, and run the installer:

```bash
curl -fsSLO https://raw.githubusercontent.com/tkgo11/prism-insight-light/main/install_prism_docker.sh
less install_prism_docker.sh
bash install_prism_docker.sh
```

By default, the installer downloads the current `main` branch archive.

Installer flow:

```mermaid
flowchart TD
    A[Run install_prism_docker.sh] --> B[Check Linux host and required tools]
    B --> C[Download or reuse PRISM-INSIGHT Light checkout]
    C --> D[Create or preserve .env]
    D --> E[Create or preserve kis_devlp.yaml]
    E --> F{KIS setup mode}
    F -->|guided| G[Prompt for default account and App Key/Secret]
    F -->|manual| H[Edit YAML manually]
    G --> I[Collect Docker image, container, log, and runtime options]
    H --> I
    I --> J[Prepare Docker runtime]
    J --> K{Install cron automation?}
    K -->|yes| L[Install market-hours schedule]
    K -->|no| M[Print manual docker start/stop instructions]
    L --> N[Done]
    M --> N[Done]
```

The installer can handle:

- project download;
- `.env` creation from `.env.example`;
- KIS config preparation from `trading/config/kis_devlp.yaml.example`;
- Docker image and container definition;
- optional crontab automation.

You still need to verify:

- the real GCP service-account JSON path;
- real KIS account numbers, App Keys, and App Secrets;
- whether the system timezone should be set to `Asia/Seoul`;
- whether cron automation should be installed.

Supported environment:

- Linux host only;
- requires `bash`, `tar`, `curl` or `wget`, and `docker`;
- cron automation may also require `crontab`, `timedatectl`, and `sudo`.

### KIS setup modes

The installer supports two KIS setup modes.

1. `guided`: quick setup for one default account and shared App Key/Secret values.
2. `manual`: advanced setup by editing `kis_devlp.yaml` directly. Recommended for multiple accounts.

If you edit `.env` or `kis_devlp.yaml` in an existing installation, rerun the installer to regenerate the container definition.

### Full Docker runtime uninstall

This removes cron, the container, the image, default runtime/log directories, and the install directory.

```bash
bash install_prism_docker.sh --install-dir /path/to/prism-insight-light --uninstall --non-interactive
```

### Remove only cron automation

This keeps the install directory and Docker runtime but removes cron entries.

```bash
bash install_prism_docker.sh --install-dir /path/to/prism-insight-light --uninstall-cron --non-interactive
```

### Manual Docker fallback

```bash
docker build -t pubsub-trader .
docker run --rm --env-file .env \
  -e GCP_CREDENTIALS_PATH=/app/runtime/gcp-credentials.json \
  -e PRISM_KIS_CONFIG_PATH=/app/trading/config/kis_devlp.yaml \
  -v /absolute/path/to/service-account.json:/app/runtime/gcp-credentials.json:ro \
  -v /absolute/path/to/kis_devlp.yaml:/app/trading/config/kis_devlp.yaml:ro \
  pubsub-trader
```

To run the container automatically only during market hours:

```bash
bash setup_subscriber_docker_crontab.sh
```

`setup_subscriber_docker_crontab.sh` creates the container once with the current settings, then uses `docker start` / `docker stop --time -1` on the market-hours schedule so in-flight orders are never force-killed. If you change `.env`, rerun the script to regenerate the container definition.


## Local WebUI

The WebUI is a local operator console for readiness, signal validation, dry-run simulation, Telegram preview, bounded masked logs, read-only queue visibility, guarded manual BUY/SELL orders, and selected operational config fields. It does not provide queue mutation, broker login, token refresh, or subscriber lifecycle controls.

Manual broker orders are locked by default. The safe deployment uses the default loopback-only bind; each live order also requires `WEBUI_ENABLE_LIVE_TRADING=true`, the exact arming phrase shown in the UI, a valid CSRF token, and a one-time order ticket. Reusing a submitted ticket is rejected to prevent browser refreshes or retries from duplicating an order.

An explicitly enabled non-loopback bind is diagnostic and read-only: broker orders and configuration changes are rejected because host allowlisting is not authentication. Keep mutable trading controls on a trusted local machine.

Non-loopback binding requires `WEBUI_AUTH_USERNAME` and a random
`WEBUI_AUTH_PASSWORD` of at least 16 characters; the WebUI refuses to start
without them. HTTP Basic authentication protects every page, API and static
asset, and is optional on loopback. Use it behind HTTPS or an SSH tunnel.
Authentication does not unlock remote orders or config changes. Keep actual
credentials only in the deployment `.env`, outside Git.

Install the web dependencies with the normal requirements file, then start the subscriber and UI together explicitly:


### Operator workspace

- **Appearance:** responsive navigation, dark/light/system themes, compact density, `Ctrl+K` / `Cmd+K` page search, and Seoul/New York clocks.
- **Queue:** ticker/company/date search, market/state/action filters, timezone-aware date sorting, pagination, due-time labels, failure details, and filtered CSV export.
- **Execution activity:** `/activity` shows status totals and up to 500 recent automatic deduplication records. This read-only view is not broker fills or complete order history; it does not infer account or ticker metadata.
- **Logs:** source, severity and text filters, up to 500 lines within a 64 KB tail, masked download/copy, and line wrapping.
- **Signals:** illustrative KR/US examples, JSON formatting/copy/clear, and direct validated-payload handoff to the isolated simulator.
- **Inspection:** account-route search, manual refresh, and opt-in 30/60-second refresh on read-only pages. Refresh pauses when the tab is hidden or filters/forms are being edited.

Only theme/density preferences persist in local storage. Refresh handoff stores only a path and interval in session storage; payloads, accounts and logs are not saved to browser storage. Native server-rendered pages and forms remain usable without JavaScript. Filters and CSV cover the bounded records loaded on the page. Configuration readiness does not prove subscriber liveness or broker connectivity.


```bash
pip install -r requirements.txt
python subscriber.py --web-ui
```

For hosting panels that run `python subscriber.py` without configurable arguments,
set `WEBUI_ENABLED=true` in `.env` and restart the subscriber. It remains disabled
by default. `WEBUI_ALLOWED_HOSTS` accepts hostnames such as `node.example.com`,
without a URL scheme or port. Non-loopback access remains read-only.

The direct module entrypoint `python -m webui` remains available for advanced use.

Defaults are intentionally local-only:

```env
WEBUI_HOST=127.0.0.1
WEBUI_PORT=8765
WEBUI_ALLOW_NON_LOOPBACK=false
WEBUI_ALLOWED_HOSTS=
WEBUI_AUTH_USERNAME=
WEBUI_AUTH_PASSWORD=
WEBUI_ENABLE_LIVE_TRADING=false
# Embedded WebUI instances inherit subscriber --dry-run and --queue-path.
WEBUI_FORCE_DRY_RUN=false
WEBUI_QUEUE_PATH=runtime/off_hours_queue.json
# Blank generates a new token at process startup.
WEBUI_CSRF_TOKEN=
```

Open <http://127.0.0.1:8765>. If you later run it in Docker, bind ports as `127.0.0.1:8765:8765` unless a separate security review approves remote exposure.

For API POSTs from scripts, configure a long random `WEBUI_CSRF_TOKEN` and include the same value in the header:

```bash
curl -H 'Content-Type: application/json' -H 'X-WebUI-CSRF: replace-with-long-random-token' \
  -d '{"payload":{"type":"BUY","ticker":"005930","company_name":"Samsung Electronics","market":"KR","price":70000}}' \
  http://127.0.0.1:8765/dry-run/simulate
```

## Verification

Run the full test suite:

```bash
python -m pip install -r requirements-dev.txt
pytest
```

Run focused runtime tests:

```bash
pytest tests/test_signal_schema.py tests/test_dispatch.py tests/test_market_hours.py tests/test_off_hours_policy.py tests/test_subscriber_smoke.py tests/test_multi_account_domestic.py tests/test_multi_account_kis_auth.py tests/test_multi_account_us.py tests/test_telegram_fetch.py
```

Run Docker installer smoke tests:

```bash
pytest tests/test_docker_installer_smoke.py
```

## Pre-flight checklist

- [ ] `.env` contains Pub/Sub values and Telegram settings.
- [ ] `trading/config/kis_devlp.yaml` contains KIS account and API credentials.
- [ ] You tested with `default_mode: demo` or `--dry-run` first.
- [ ] The Pub/Sub readiness check passed.
- [ ] You understand the off-hours policy and demo/real account separation.
- [ ] If using Docker/cron, you regenerated the container definition after `.env` changes.

## More links

- Korean guide: [README.ko.md](README.ko.md)
- Original project: <https://github.com/dragon1086/prism-insight>
- Sponsor the original creator: <https://github.com/sponsors/dragon1086>


### Optional browser regression check

The browser smoke test uses synthetic queue/ledger data and a forced dry-run app. In an isolated test environment, run `python tests/webui_fixture_server.py`, then in another terminal run `node tests/webui_browser_smoke.cjs` with Playwright available to Node (for example via `NODE_PATH`). Install Chromium through Playwright first. `PRISM_WEBUI_TEST_PORT` and `PRISM_WEBUI_TEST_URL` can select another loopback port; `PRISM_SCREENSHOT_DIR` optionally saves screenshots. The fixture server uses a temporary runtime and never uses deployment credentials.

The check covers all nine pages, desktop/mobile overflow, theme persistence, navigation search, table filters/pagination, timezone-aware sorting, CSV formula escaping, validation-to-simulation handoff, browser errors, and JavaScript-disabled fallback.

## Upstream signal sizing compatibility

`BUY.position_fraction` (default 1.0; valid (0, 1]) scales the configured per-order budget; an unknown fractional budget never falls back to a full-size order. `SELL.sell_denominator` (default 1; positive integer) reduces the held quantity by that denominator. When the publisher supplies `SELL.sell_fraction` (exact four-decimal share, (0, 1]), it takes precedence over the legacy denominator; an invalid explicit fraction is rejected, not treated as a full sell. A full fraction of 1 is incompatible with a denominator greater than 1. If an exit strategy specifies its own sell fraction, multiply it by the publisher fraction exactly once. Whole-share quantities are rounded down.

Optional `SELL.sell_fraction` must be finite and within (0, 1]. It takes
precedence over `sell_denominator`: fraction 0.6 with denominator 2 requests
60%, not 30%. A local strategy fraction of 0.4 then yields 0.24 exactly once.
Malformed explicit fractions are rejected before submission.

Upstream `ADD` (micro-split position top-up) remains unsupported: without holding checks, durable signal-level idempotency and position caps, it must never be treated as a new BUY. Unsupported signals are acknowledged without placing an order. BTC trading and publisher/analysis features are outside the light fork's scope. Verify with demo and `--dry-run` before trading live.
