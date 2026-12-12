# PRISM-INSIGHT Light 사용 가이드

PRISM-INSIGHT Light는 원본 **PRISM-INSIGHT** 프로젝트에서 매매 실행에 필요한 최소 런타임만 분리한 경량 버전입니다.

```text
GCP Pub/Sub -> 신호 검증 -> 한국투자증권(KIS) 한국/미국 주식 주문
```

> 투자 및 자동매매에는 손실 위험이 있습니다. 먼저 모의투자(`demo`)와 `--dry-run`으로 충분히 확인한 뒤 사용하세요. 예시 설정은 100% 비중과 USD 자동환전을 사용하는 공격형 기본값이므로, 실거래 전 [전략 가이드](trading/STRATEGIES.md)를 확인하고 한도를 명시하세요.

## 원 제작자 존중

이 저장소는 **dragon1086** 님의 원본 PRISM-INSIGHT 프로젝트를 기반으로 합니다.

- 원본 프로젝트: <https://github.com/dragon1086/prism-insight>
- 원 제작자 스폰서 링크: <https://github.com/sponsors/dragon1086>

이 경량 버전이 도움이 되었다면 원본 프로젝트도 확인해 주시고, 가능하다면 원 제작자를 후원해 주세요.

## 이 버전의 목표

원본 프로젝트의 분석, 리포트, 여러 외부 연동 기능을 제거하고 아래 기능에 집중합니다.

- Pub/Sub 메시지를 받아 매매 신호로 검증
- 한국투자증권(KIS) API로 한국/미국 주식 주문 라우팅
- 장 시간 확인 및 장외 정책 처리
- 모의투자 장외 대기열 처리
- Docker 기반 실행과 cron 자동화
- Telegram 공개 채널 게시글을 신호 형식으로 가져오는 보조 도구

## 남아 있는 주요 파일

| 경로 | 설명 |
| --- | --- |
| `subscriber.py` | Pub/Sub 메시지를 구독하고 매매 실행으로 연결하는 메인 진입점 |
| `trading/` | KIS 인증, 국내/미국 주문, 신호 검증, 라우팅, 장 시간, 장외 정책 |
| `trading/config/kis_devlp.yaml.example` | KIS 설정 예시 파일 |
| `check_pubsub_readiness.py` | Pub/Sub 설정 점검 스크립트 |
| `install_prism_docker.sh` | Linux용 Docker 원클릭 설치 스크립트 |
| `setup_subscriber_docker_crontab.sh` | Docker 컨테이너와 cron 자동화 설정 스크립트 |
| `tests/` | 현재 남아 있는 런타임 중심 회귀 테스트 |

## 제거된 범위

이 경량 버전에는 아래 기능이 포함되어 있지 않습니다.

- 분석/오케스트레이션/리포트 생성
- 기존 Telegram 발송 파이프라인, Firebase, Redis, 대시보드, 모바일 연동
- 트리거 선별 및 발행자 흐름
- 비매매 관련 문서, 예제, 테스트

## 빠른 시작

### 1. Python 패키지 설치

```bash
pip install -r requirements.txt
```

### 2. 환경 변수 설정

`.env.example`을 `.env`로 복사한 뒤 값을 채웁니다.

```bash
cp .env.example .env
chmod 600 .env
```

그다음 값을 설정합니다.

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

Telegram 게시물은 가져온 최신 묶음 안에서 오래된 순서로 처리합니다.
처리한 게시물 ID는 채널별로 저장합니다. 업그레이드 시 채널 정보가 없는 기존
ID 목록은 처음 설정된 채널에 연결되므로, 첫 시작에는 원래 채널을 유지하거나
채널 변경 전에 처리 이력을 확인하세요. 상태를 읽거나 안전하게 저장할 수 없으면
폴링을 중단합니다. 여러 구독자를 동시에 실행할 때 주문 중복 방지는 브로커
실행 원장에 의존합니다.

필수 Pub/Sub 식별자는 다음 두 가지입니다.

- `GCP_PROJECT_ID`
- `GCP_PUBSUB_SUBSCRIPTION_ID`

호스트에 유효한 Google Application Default Credentials(ADC)가 이미 있다면 `GCP_CREDENTIALS_PATH`는 선택 사항입니다. 단, 원클릭 Docker 설치기는 자격증명을 컨테이너에 마운트하기 위해 명시적인 서비스 계정 파일을 요구합니다.

### 3. KIS 설정

예시 파일을 실제 설정 파일로 복사합니다.

```bash
cp trading/config/kis_devlp.yaml.example trading/config/kis_devlp.yaml
chmod 600 trading/config/kis_devlp.yaml
```

동봉된 예시 설정은 **demo**가 기본값이지만, `auto_trading: true`이면
**모의계좌 주문**은 전송될 수 있습니다. 준비 전에는 `--dry-run` 또는
`auto_trading: false`를 사용하세요. 운영자가 별도 설정 파일을 만들지
않았다면 예시 파일만으로 실거래 모드를 선택하지 않으며, 명시적으로
지정한 설정 파일이 없으면 오류가 발생합니다.

처음에는 안전하게 아래 흐름을 권장합니다.

1. `default_mode: demo` 유지
2. 모의투자 계좌와 모의투자 App Key/Secret 입력
3. `auto_trading` 값과 계좌 설정 확인
4. `--dry-run`으로 실행 확인
5. 충분히 검증한 뒤 실전 계좌 설정

### 다계정 자동매매

기존 설치는 **기본적으로 단일 계좌 동작을 유지**합니다. 검증된 자동 신호를 같은 모드·시장에 맞는 활성 계좌마다 독립적으로 실행하려면 아래 설정을 명시적으로 켜세요.

```yaml
multi_account_trading:
  enabled: true

accounts:
  - name: "모의 KR A"
    enabled: true
    mode: demo
    market: kr
    account: "12345678"
    product: "01"
    app_key: "..."
    app_secret: "..."
    buy_amount_krw: 100000

  - name: "모의 KR B"
    enabled: true
    mode: demo
    market: kr
    account: "87654321"
    product: "01"
    app_key: "..."
    app_secret: "..."
    buy_amount_krw: 300000
```

분배기는 비활성 계좌, 다른 모드 계좌, 시장이 맞지 않는 계좌를 주문 전에 제외합니다. 적격 계좌는 각자의 KIS 환경·자격 증명·잔고/보유 종목·위험 제한·매수 금액/비율을 사용해 기존 전략을 독립 실행합니다. KIS 환경 활성화가 공유 상태이므로 브로커 작업은 의도적으로 직렬화되며, 한 계좌의 인증 또는 주문 실패는 계좌별 결과로 기록될 뿐 다른 적격 계좌의 실행을 중단하지 않습니다.

장외 대기열은 원래의 대상 계좌를 식별 가능한 비밀 정보 없이 보존하고 해당 대상에만 재생합니다. 자동 신호/계좌 조합은 7일 보존 실행 원장으로 관리되어 Pub/Sub 재전달, 재시작, 재시도, 네트워크 불확실성으로 인한 중복 주문을 차단합니다. 대기 중인 계좌가 이후 비활성화·삭제·시장 비호환 상태가 되면 결정적으로 건너뜁니다. 드라이런도 동일한 계좌 선택을 적용해 계좌별 예상 결과를 반환하며 실제 주문은 전송하지 않습니다.

### 미국 주식 매수 USD 자동환전

미국 주식 매수 금액은 USD 기준입니다. 공격형 예시 설정은 KIS의 원화→USD 환전 이후 주문 가능 금액을 기본적으로 사용합니다. 이 노출을 원하지 않으면 실거래 전에 `auto_exchange_usd_on_buy: false`로 바꾸거나 `max_auto_exchange_krw`에 유한한 1회 한도를 설정하세요.

## Pub/Sub 설정 점검

저장소 루트에서 실행합니다.

```bash
python check_pubsub_readiness.py
```

실행 전에 `GCP_PROJECT_ID`, `GCP_PUBSUB_SUBSCRIPTION_ID`를 설정하세요. 호스트에 유효한 ADC가 없다면 `GCP_CREDENTIALS_PATH`도 설정해야 합니다.
Docker 이미지에도 점검 스크립트가 포함됩니다. 기본 subscriber 명령을 덮어쓰고 설정한 서비스 계정 파일을 마운트해 실행할 수 있습니다.

```bash
docker run --rm --env-file .env \
  -e GCP_CREDENTIALS_PATH=/app/runtime/gcp-credentials.json \
  -v /absolute/path/to/service-account.json:/app/runtime/gcp-credentials.json:ro \
  pubsub-trader python check_pubsub_readiness.py
```

## 실행 방법

### 주문 없이 흐름만 확인

```bash
python subscriber.py --dry-run
```

### 실제 실행

```bash
python subscriber.py
```

실제 실행 전에는 KIS 계좌, App Key/Secret, Pub/Sub 구독, 서비스 계정 권한을 모두 확인하세요.

### 선택: 원본 Pub/Sub 페이로드 로그

원본 신호 메타데이터에는 민감한 내용이 들어갈 수 있으므로 기본값은 비활성화입니다. 디버깅이 꼭 필요할 때만 별도 KST 일별 로그를 명시적으로 켜세요.

```bash
python subscriber.py --raw-pubsub-log-file logs/raw_pubsub.log
# 또는
RAW_PUBSUB_LOG_FILE=logs/raw_pubsub.log python subscriber.py
```

subscriber는 생성·회전되는 로그를 Unix 계열에서 소유자 전용 `0600`으로 보정합니다.

## 신호 메시지 형식

Pub/Sub 메시지는 아래 필드를 사용할 수 있습니다.

| 필드 | 설명 |
| --- | --- |
| `type` | `BUY`, `SELL`, `EVENT` |
| `ticker` | 종목 코드 또는 티커 |
| `company_name` | 종목명 |
| `market` | `KR` 또는 `US` |
| `price` | 현재가 또는 기준 가격 |
| `target_price` | 목표가 |
| `stop_loss` | 손절가 |
| `buy_score` | 매수 점수 |
| `rationale` | 신호 근거 |
| `profit_rate` | 수익률 |
| `sell_reason` | 매도 사유 |
| `buy_price` | 매수가 |
| `event_type` | 이벤트 종류 |
| `source` | 신호 출처 URL |
| `event_description` | 이벤트 설명 |
| `signal_id` / `event_id` / `id` | 선택적 업스트림 안정 식별자 — `signal_id` → `event_id` → `id` 순으로 중복 주문 억제에 사용 |
| `timestamp` | 선택적 신호 생성 시각(ISO-8601 또는 epoch 초/밀리초/마이크로초). 타임존이 없는 ISO 문자열은 KST로 해석 |
| `published_at` | 선택적 발행 시각 — `timestamp`가 없을 때 대체로 사용 |
| `valid_until` | 선택적 절대 만료 시각 — 이 시각 이후의 신호는 절대 실행하지 않음 |
| `schema_version` | 선택적 발행자 스키마 표시 — 로그에만 사용되며 필수 아님 |

처리 방식은 다음과 같습니다.

- `BUY` / `SELL`
  - 장중: 주문 실행
  - 장외 + 모의투자: 다음 장 시작까지 대기열에 저장
  - 장외 + 실전투자: 브로커가 지원하는 장외 주문 시간에만 즉시 제출하고, 그 외에는 ack된 신호를 버리지 않고 대기열에 저장
  - 대기열 주문 실패: 자동 재시도하지 않고 운영자 확인용 실패 상태로 격리
- `EVENT`: 로그 기록 후 ack 처리, 주문 없음
- 잘못된 메시지 또는 지원하지 않는 메시지: 로그 기록 후 ack 처리
- 수신측 안전 게이트에 의해 거부된 신호: 로그·감사 기록 후 ack 처리 — 재전달돼도 오래되거나 모순된 데이터는 유효해지지 않음

### 수신측 신호 안전 게이트

업스트림 발행자는 이 저장소에서 수정할 수 없고 완전히 신뢰할 수도 없으므로, 모든 수신 신호는 KIS 주문 제출 전에 2단계 안전 게이트(`trading/signal_safety.py`)를 통과합니다.

**수신 시점**(Pub/Sub 메시지별):

- 종목/시장 일관성 — 6자리 숫자 코드는 `KR`이어야 하며, 숫자로만 이뤄진 티커가 `US`로 표시되거나 형식이 잘못된 심볼은 거부됩니다.
- 의미적 정합성 — 기준가는 양의 유한값이어야 하고 `target_price`/`stop_loss`/`buy_price`/`profit_rate`는 허용 범위를 검사하며, 모순된 BUY 브라켓(예: `stop_loss >= price`, `target_price <= price`)은 거부됩니다.
- 시각 메타데이터 — `timestamp`/`published_at`/`valid_until`이 있으면 파싱합니다. 지난 `valid_until`, `SIGNAL_MAX_FUTURE_SKEW_SECONDS` 이상 미래로 치우친 시각, 대기열 상한을 넘는 오래된 신호는 거부됩니다.
- 시각 메타데이터가 없어도 `SIGNAL_STRICT_TIMESTAMP=true`가 아니면 그것만으로 거부하지 않습니다. Pub/Sub `publish_time`이 있으면 그것으로 신선도 하한을 대신 계산합니다.

**브로커 주문 직전**(장외 대기열 재생 포함):

- 만료·신선도를 다시 검사합니다 — 수신 시에는 유효했어도 `SIGNAL_MAX_AGE_*_SECONDS`(실시간 경로) 또는 `SIGNAL_QUEUED_MAX_AGE_SECONDS`(대기열 경로)를 넘은 신호는 제출되지 않습니다.
- `SIGNAL_FRESH_QUOTE_ENABLED=true`(기본값)이면 신호가 주장하는 `price`를 기존 KR/US 시세 조회로 가져온 최신 KIS 가격과 비교합니다. `abs(quote - price) / price`가 `SIGNAL_PRICE_DEVIATION_BUY` / `SIGNAL_PRICE_DEVIATION_SELL` 범위를 벗어나면 거부됩니다.
- 시세 조회 실패·불가는 일시적 오류로 취급합니다 — 주문을 지연시키고 Pub/Sub가 재전달하도록(또는 대기열 항목을 보류하도록) 합니다. 검증할 수 없는 가격으로는 아무것도 제출하지 않습니다.
- dry-run 모드는 시세 조회를 수행하지 않으므로 오프라인에서도 완전히 테스트 가능합니다.

시세 제공자는 시장별 트레이더와 짧은 TTL의 시세를 캐시(`SIGNAL_QUOTE_CACHE_SECONDS`, 기본 5초)해 중복 전달·다계좌 분산이 KIS 호출을 증폭시키지 않습니다.

**ACK/NACK 모델**: 영구적으로 잘못되었거나 의심스러운 입력(깨진 페이로드, 의미/티커 불일치, 오래된 신호, 과도한 가격 이탈)은 로그·감사 후 ack합니다 — 재전달해도 고쳐지지 않기 때문입니다. 일시적 주문 전 실패(브로커 직렬화 락 바쁨, 최신 시세 불가, 대기열 용량 초과)는 nack해 Pub/Sub가 재시도합니다. 제출 후의 애매한 결과(`unknown`)는 실행 원장에 fail-closed로 남으며 자동 재시도되지 않습니다.

거부되거나 억제된 신호는 크기 제한이 있는 JSONL 감사 파일(기본 `runtime/signal_rejections.jsonl`; `SIGNAL_AUDIT_ENABLED`/`SIGNAL_AUDIT_PATH`/`SIGNAL_AUDIT_MAX_ENTRIES`로 설정)에 `stale_signal`, `future_timestamp`, `invalid_market`, `semantic_validation_failed`, `price_deviation`, `fresh_quote_unavailable`, `duplicate_signal`, `expired_queued_signal` 같은 사유 코드와 함께 기록됩니다. 비밀 정보·계좌 식별자는 기록되지 않습니다.

**한계**: 검증 강도는 제공된 메타데이터에 의존합니다 — 타임스탬프가 없는 페이로드는 Pub/Sub `publish_time`과 대기열 `enqueued_at`으로만 상한을 둘 수 있고, 최신 시세 검사는 가격 정합성만 검증할 뿐 신호 품질은 보증하지 않습니다. 내부적으로 일관된 위조 신호는 게이트가 감지할 수 없습니다. `SIGNAL_SAFETY_ENABLED=true`(기본값)를 유지하세요. `false`는 비상용 킬 스위치일 뿐입니다.

### 자동 주문 안전 처리

자동으로 들어오는 Pub/Sub, 장외 대기열 재생, stop-loss 신호는 broker 호출 전에 영속 실행 원장에 claim됩니다. 같은 신호/계좌 조합이 재전달되거나 프로세스가 재시작되어도 두 번째 자동 주문은 차단됩니다. 실행 식별자는 안정적인 업스트림 식별자(`signal_id` → `event_id` → `id`)를 우선 사용하고, 없으면 전송 전용 필드(`message_id`, `published_at`, `delivery_attempt` 등)를 제외한 정규화된 페이로드 지문을 사용합니다 — 같은 논리 신호의 재전달은 중복 억제되면서도 같은 종목의 서로 다른 합법적 신호는 하나로 합쳐지지 않습니다.

- KIS가 명시적으로 주문을 거절하면 `failed`로 기록합니다.
- timeout, 연결 종료, 응답 파싱 중단 등 broker 접수 여부를 확정할 수 없는 결과는 `unknown`으로 기록하며 **자동 재주문하지 않습니다**.
- subscriber, 별도 WebUI/cron 등 여러 프로세스의 broker workflow는 공용 파일 락으로 직렬화됩니다.
- stop-loss watcher가 실제 보유수량을 확인하지 못하면 보유 중이라고 추정하지 않고 SELL을 차단합니다. stop-loss 원장이 손상되어도 빈 원장으로 간주하지 않습니다.
- WebUI 수동 주문은 사용자가 의도적으로 반복할 수 있으므로 이 7일 자동 신호 dedupe에서는 제외됩니다. 대신 기존 CSRF, 일회용 주문 티켓, 확인 문구 보호를 그대로 사용합니다.

`unknown` 상태가 발생하면 KIS 주문/체결 내역을 확인한 뒤 운영자가 조치하세요. 자동 retry는 안전상 수행하지 않습니다.

## Telegram 신호 보완 및 자동 수집 도구

`trading.telegram_fetch`와 `subscriber.py`의 `TelegramSignalWorker`는 Telegram 공개 미리보기 페이지에서 신호 후보를 가져오고 주기적으로 보완하는 도구입니다.

- 기본 채널: `https://t.me/stock_ai_agent` (한국어). <https://t.me/s/stock_ai_agent>에서 Telegram 로그인 없이 공개 게시글을 읽습니다.
- 가져오기 URL 형식: `https://t.me/s/<channel>`
- 동작 방식:
  - `subscriber.py` 실행 시 백그라운드 스레드(`TelegramSignalWorker`)가 함께 시작되어 주기적으로(기본 60초) Telegram 채널을 폴링합니다.
  - Pub/Sub을 통해 이미 체결되었거나 대기열에 들어간 신호는 실행 원장(`multi_account_execution_ledger.json`)에 의해 자동으로 중복 억제(`suppressed duplicate`)됩니다.
  - **Pub/Sub에서 누락되었거나 새로 유입된 신호만 안전 게이트(`SignalSafetyGate`)를 거쳐 즉시 집행 또는 대기열에 자동 적재**됩니다.
  - 비활성화가 필요한 경우 `--disable-telegram-poller` 옵션이나 `.env`에 `TELEGRAM_POLLER_ENABLED=false`를 지정할 수 있습니다.
- 지원 형식:
  - JSON 본문 형식
  - `New Buy`, `Sell`, `Event` 같은 라벨 기반 영어 게시글
  - `신규 매수 | 종목명 (코드)`, `매도: 종목명(코드)` 형식의 한국어 게시글. 매수가·목표가·손절가를 읽고, `1슬롯의 24%로 시작`은 로컬 주문 예산의 `position_fraction=0.24`로 전달합니다. 신규 매수의 최초 비중을 확인할 수 없으면 신호를 거부합니다.

매수 보류, 추가 매수, 손절가 조정, 부분 매도 알림, 포트폴리오 보고서, 조건부 매매 설명은 새 거래 지시로 해석하지 않습니다. 페이지를 거슬러 올라가 요청한 범위의 최신 게시글을 모은 뒤 시간순으로 처리하며 원래 게시 시각과 기존 신호 안전 검증을 유지합니다. 기존 `.env`에 이전 채널이 지정돼 있다면 `TELEGRAM_SIGNAL_CHANNEL_URL=https://t.me/stock_ai_agent`로 변경하세요.

### 다른 언어 채널과 미리보기 백업

[원본 저장소 README](https://github.com/dragon1086/prism-insight/blob/e137c14e65690aa7bb312bad572c2ea2c7512e9e/README.md#L136-L140)에 안내된 공식 채널입니다.

| 언어 | 채널 |
| --- | --- |
| 한국어 (기본) | <https://t.me/stock_ai_agent> |
| 영어 | <https://t.me/prism_insight_global_en> |
| 일본어 | <https://t.me/prism_insight_ja> |
| 중국어 | <https://t.me/prism_insight_zh> |
| 스페인어 | <https://t.me/prism_insight_es> |

읽기 전용 WebUI 미리보기는 설정한 공식 채널을 가져오지 못하면 영어 → 일본어 → 중국어 → 스페인어 순서로 조회하고, 처음 읽히는 채널을 사용합니다. 실제 조회한 채널과 백업 사용 여부를 표시하며, 읽을 수 있는 게시글에 거래 신호가 없다는 이유만으로 다른 채널로 바꾸지는 않습니다. 채널을 직접 입력하면 해당 채널만 조회하고, 별도로 지정한 개인 채널에는 공식 백업 목록을 자동 적용하지 않습니다.

`TELEGRAM_PREVIEW_BACKUP_CHANNEL_URLS`에 쉼표로 구분한 주소를 넣어 순서를 바꾸거나 공백으로 설정해 백업을 끌 수 있습니다. 최대 네 개 백업에 화면의 페이지·게시글 제한을 각각 적용합니다. 계정 인증을 설정했다면 공개 미리보기를 읽지 못할 때 인증 방식도 사용할 수 있습니다. 2026-11-10 확인 당시 네 개 외국어 채널의 공개 기록 URL은 모두 게시글 없는 소개 페이지로 이동했고 한국어 기본 채널은 정상 조회됐습니다. 목록 등록 자체가 현재 접근 가능함을 뜻하지는 않습니다.

자동 거래 수집은 `TELEGRAM_SIGNAL_CHANNEL_URL`을 유지합니다. 번역본은 채널·메시지 ID, 문구, 게시 시각이 다르고 공통 이벤트 ID가 확인되지 않아, 자동 전환 후 기본 채널 복구 시 같은 거래가 중복 실행될 수 있습니다. 이를 피하려고 기존 중복 방지 기준을 완화하지 않습니다. 한국어·영어 거래 문구를 파싱하며, 일본어·중국어·스페인어 게시글은 수동 검토용으로 표시하고 인식하지 못한 문구를 주문으로 번역하지 않습니다.

Python 코드에서 직접 조회하는 예시:

```python
from trading.telegram_fetch import fetch_signal_messages

signals = fetch_signal_messages(pages=3)
for item in signals:
    print(item.signal.signal_type, item.signal.ticker, item.signal.price)
```

주의할 점:

- 최종 검증 기준은 여전히 위 JSON 신호 계약입니다.
- Telegram 공개 미리보기는 요청 환경에 따라 게시글 목록을 보여 주지 않을 수 있습니다.
- Telegram에서 채널이 정상적으로 보여도 웹 미리보기는 채널 소개 페이지로 이동하거나 “Please open Telegram to view this post”를 표시할 수 있습니다. 이때는 아래 계정 인증 방식을 설정하세요. 인증 설정이 없으면 `TelegramFetchError`가 발생하고 WebUI에 **Unavailable**이 표시됩니다.
- WebUI에서 채널을 따로 입력하지 않으면 `TELEGRAM_SIGNAL_CHANNEL_URL`을 사용하며, 설정이 없거나 공백이면 기본 채널을 사용합니다.
- 게시글 안의 `Source:` 값은 보조 정보로 보관하고, 실제 출처는 Telegram 게시글 URL을 우선합니다.

### 웹 미리보기가 안 되는 채널의 게시글 가져오기

공개 웹 페이지에서 게시글을 읽지 못하면 같은 채널에 접근할 수 있는 Telegram 사용자 계정으로 API에서 최근 메시지와 원래 게시 시각을 가져올 수 있습니다. 검색 결과나 게시글 소개 문구를 거래 신호로 대체하지 않습니다.

1. <https://my.telegram.org/apps>에서 본인의 API ID와 API Hash를 발급받습니다.
2. 로컬 `.env`에 `TELEGRAM_API_ID`, `TELEGRAM_API_HASH`, `TELEGRAM_SESSION_PATH`를 설정합니다. 세션 경로는 저장소 밖의 `/절대/비공개/경로/telegram-history.session`처럼 `.session`으로 끝나는 파일이어야 합니다.
3. 의존성을 설치하고 본인 터미널에서 `python -m trading.telegram_login`을 실행합니다. 전화번호, 로그인 코드, 2단계 인증은 해당 터미널에서 입력합니다. 이 명령은 로그인만 수행하며 subscriber나 거래 실행을 시작하지 않습니다.
4. 실행 서버에도 같은 환경 변수와 세션 파일을 안전하게 설정하고 WebUI/subscriber를 재시작합니다. Docker에서는 세션 파일을 읽기 전용 비밀 파일로 마운트하고 이미지에 넣지 마세요.
5. WebUI의 읽기 전용 Telegram 미리보기에서 확인합니다. 채널을 별도로 지정하지 않으면 기본 채널 `https://t.me/stock_ai_agent`을 그대로 사용합니다.

세션 파일은 Telegram 계정 접근 권한을 담고 있습니다. 저장소 밖에 보관하고 파일 접근 권한을 제한하세요. 로그인 코드, API 자격 증명, 세션 내용을 채팅에 붙여 넣지 마세요. 노출되면 Telegram의 기기 설정에서 해당 세션을 해제하세요. 실행 중에는 로그인을 요청하거나 채널 가입, 메시지 전송, 읽음 처리를 하지 않습니다. 세션은 메모리로 읽기만 하므로 WebUI와 poller가 읽기 전용 파일을 공유할 수 있습니다. 인증, 접근, 네트워크 오류가 있으면 처리를 중단하며, subscriber의 기존 신호 검증과 거래 제어는 그대로 적용됩니다.

`t.me` HTTPS뿐 아니라 Telegram MTProto 서버로의 네트워크 연결도 필요합니다. 실제 계정 로그인은 운영자가 완료해야 하며 자동화 테스트에서는 가짜 클라이언트를 사용합니다.

## Docker로 실행하기

### Linux 원클릭 설치

Linux 호스트에서는 아래 명령으로 설치 스크립트를 내려받아 확인한 뒤 실행할 수 있습니다.

```bash
curl -fsSLO https://raw.githubusercontent.com/tkgo11/prism-insight-light/main/install_prism_docker.sh
less install_prism_docker.sh
bash install_prism_docker.sh
```

설치 스크립트는 기본적으로 현재 `main` 브랜치 기준 아카이브를 내려받습니다.

진행 흐름은 다음과 같습니다.

```mermaid
flowchart TD
    A[install_prism_docker.sh 실행] --> B[Linux 호스트와 필수 도구 확인]
    B --> C[PRISM-INSIGHT Light 소스 다운로드 또는 기존 소스 재사용]
    C --> D[.env 생성 또는 기존 파일 유지]
    D --> E[kis_devlp.yaml 생성 또는 기존 파일 유지]
    E --> F{KIS 설정 방식}
    F -->|guided| G[기본 계좌와 App Key/Secret 입력]
    F -->|manual| H[YAML 직접 편집]
    G --> I[Docker 이미지, 컨테이너, 로그, 런타임 옵션 설정]
    H --> I
    I --> J[Docker 런타임 준비]
    J --> K{cron 자동화 설치?}
    K -->|yes| L[시장 시간 스케줄 설치]
    K -->|no| M[수동 docker start/stop 안내 출력]
    L --> N[완료]
    M --> N[완료]
```

설치 스크립트가 자동으로 처리하는 항목:

- 프로젝트 다운로드
- `.env.example` 기반 `.env` 생성
- `trading/config/kis_devlp.yaml.example` 기반 KIS 설정 준비
- Docker 이미지와 컨테이너 정의 생성
- 선택 시 crontab 자동화 설치

사용자가 직접 확인해야 하는 항목:

- 실제 GCP 서비스 계정 JSON 경로
- 실제 KIS 계좌, App Key, App Secret
- 시스템 타임존을 `Asia/Seoul`로 변경할지 여부
- cron 자동 설치 여부

지원 범위:

- Linux 호스트 전용
- `bash`, `tar`, `curl` 또는 `wget`, `docker` 필요
- cron 자동화 사용 시 `crontab`, `timedatectl`, `sudo`가 필요할 수 있음

### KIS 설정 방식

설치 스크립트는 두 가지 KIS 설정 방식을 지원합니다.

1. `guided`: 단일 기본 계좌와 공통 App Key/Secret 중심의 빠른 설정
2. `manual`: `kis_devlp.yaml`을 직접 수정하는 고급 설정. 다중 계좌는 이 방식을 권장합니다.

이미 설치한 디렉토리에서 `.env` 또는 `kis_devlp.yaml`을 수정했다면 설치 스크립트를 다시 실행해 컨테이너 정의를 갱신할 수 있습니다.

### 전체 Docker 런타임 제거

cron, 컨테이너, 이미지, 기본 런타임/로그 디렉토리, 설치 디렉토리까지 제거합니다.

```bash
bash install_prism_docker.sh --install-dir /path/to/prism-insight-light --uninstall --non-interactive
```

### cron 스케줄만 제거

설치 디렉토리와 Docker 런타임은 유지하고 cron 스케줄만 제거합니다.

```bash
bash install_prism_docker.sh --install-dir /path/to/prism-insight-light --uninstall-cron --non-interactive
```

### 수동 Docker 실행

```bash
docker build -t pubsub-trader .
docker run --rm --env-file .env \
  -e GCP_CREDENTIALS_PATH=/app/runtime/gcp-credentials.json \
  -e PRISM_KIS_CONFIG_PATH=/app/trading/config/kis_devlp.yaml \
  -v /absolute/path/to/service-account.json:/app/runtime/gcp-credentials.json:ro \
  -v /absolute/path/to/kis_devlp.yaml:/app/trading/config/kis_devlp.yaml:ro \
  pubsub-trader
```

시장 시간에만 컨테이너를 자동으로 시작/중지하려면 다음 스크립트를 사용할 수 있습니다.

```bash
bash setup_subscriber_docker_crontab.sh
```

`setup_subscriber_docker_crontab.sh`는 설치 시 컨테이너를 현재 설정으로 한 번 생성하고, 이후에는 시장 시간에 맞춰 `docker start` / `docker stop --time -1`을 수행해 진행 중 주문을 강제 종료하지 않습니다. `.env`를 바꿨다면 스크립트를 다시 실행해 컨테이너 정의를 재생성하세요.


## 로컬 WebUI

WebUI는 Pub/Sub subscriber와 함께 실행할 수 있는 로컬 운영 콘솔이며 준비 상태, 신호 검증, 드라이런 시뮬레이션, Telegram 미리보기, 마스킹된 제한 로그, 오프아워 큐 읽기 전용 확인, 보호된 수동 BUY/SELL, 일부 운영 설정 편집을 제공합니다. 큐 변경, 브로커 로그인, 토큰 갱신, subscriber 제어 기능은 제공하지 않습니다.

수동 브로커 주문은 기본적으로 잠겨 있습니다. 안전한 배포는 기본 루프백 전용 바인딩을 사용하며, 각 실주문에는 `WEBUI_ENABLE_LIVE_TRADING=true`, 화면에 표시된 확인 문구, 유효한 CSRF 토큰, 일회용 주문 티켓이 필요합니다. 이미 제출한 티켓의 재사용은 브라우저 새로고침이나 재시도로 주문이 중복되지 않도록 거부됩니다.

명시적으로 허용한 비루프백 바인딩은 진단용 읽기 전용입니다. 호스트 허용 목록은 인증이 아니므로 브로커 주문과 설정 변경이 거부됩니다. 변경 가능한 매매 제어는 신뢰할 수 있는 로컬 장비에 두세요.

외부 바인딩에는 `WEBUI_AUTH_USERNAME`과 16자 이상의 임의 비밀번호인
`WEBUI_AUTH_PASSWORD`가 필수입니다. 없으면 WebUI 시작을 거부합니다.
HTTP Basic 인증은 모든 화면·API·정적 파일에 적용되며, 루프백에서도 선택적으로
설정할 수 있습니다. HTTPS 프록시 또는 SSH 터널 안에서 사용하세요. 인증을
설정해도 외부 접속의 주문·설정 변경은 계속 차단됩니다. 실제 비밀번호는 `.env`에만
보관하고 Git에 올리지 마세요.


### 운영 콘솔 기능

- **화면:** 반응형 탐색 메뉴, 다크/라이트/시스템 테마, 화면 밀도 조절, `Ctrl+K` 또는 `Cmd+K` 페이지 검색, 서울·뉴욕 시계.
- **대기열:** 종목·회사·날짜 검색, 시장/상태/동작 필터, 시간대 기준 날짜 정렬, 페이지 크기 선택, 실행 예정 시각 안내, 실패 사유와 필터 결과 CSV 저장.
- **실행 기록:** `/activity`에서 자동 실행 중복 방지 원장의 상태별 집계와 최근 최대 500건을 읽기 전용으로 확인합니다. 체결 내역이나 전체 주문 이력이 아니며, 계좌·종목 메타데이터를 추정하지 않습니다.
- **로그:** 소스 선택, 등급 및 문자열 검색, 최대 500줄/64 KB 제한, 마스킹된 결과 다운로드·복사, 줄바꿈 전환.
- **시그널:** KR/US 예제, JSON 정리·복사·초기화, 검증된 시그널을 그대로 안전한 시뮬레이터로 전달. 예제 가격은 설명용입니다.
- **조회 편의:** 계좌 목록 검색, 조회 화면의 수동 새로고침과 선택적 30/60초 자동 갱신. 숨겨진 탭과 입력/필터 편집 중에는 자동 갱신을 중단합니다.

테마와 화면 밀도만 로컬 저장소에 남습니다. 자동 갱신용 세션 저장소에는 경로/주기만 저장하며 시그널 본문·계좌·로그는 브라우저 저장소에 저장하지 않습니다. JavaScript를 끄면 기존 서버 렌더링과 폼 제출을 사용할 수 있습니다. 필터·CSV는 화면에 로드된 제한 범위에만 적용됩니다. 설정 준비 상태는 subscriber 생존 확인이나 브로커 연결 확인을 의미하지 않습니다.


```bash
pip install -r requirements.txt
python subscriber.py --web-ui
```

호스팅 패널에서 실행 인수를 바꿀 수 없다면 `.env`에 `WEBUI_ENABLED=true`를
설정하고 구독자를 재시작하세요. 기본값은 비활성화입니다.
`WEBUI_ALLOWED_HOSTS`에는 URL 스킴이나 포트 없이 `node.example.com` 같은
호스트 이름을 입력합니다. 외부 바인딩에서는 읽기 전용으로 동작합니다.

고급 사용자는 `python -m webui` 직접 실행도 사용할 수 있습니다.

기본값은 로컬 전용입니다. 원격 노출은 별도 보안 검토 전까지 사용하지 마세요.

```env
WEBUI_HOST=127.0.0.1
WEBUI_PORT=8765
WEBUI_ALLOW_NON_LOOPBACK=false
WEBUI_ALLOWED_HOSTS=
WEBUI_AUTH_USERNAME=
WEBUI_AUTH_PASSWORD=
WEBUI_ENABLE_LIVE_TRADING=false
# 내장 WebUI는 subscriber의 --dry-run 및 --queue-path 설정을 이어받습니다.
WEBUI_FORCE_DRY_RUN=false
WEBUI_QUEUE_PATH=runtime/off_hours_queue.json
# 비워 두면 프로세스 시작 때 새 토큰을 생성합니다.
WEBUI_CSRF_TOKEN=
```

브라우저에서 <http://127.0.0.1:8765> 를 여세요. Docker에서 실행할 경우 별도 승인 전에는 `127.0.0.1:8765:8765` 형태로 바인딩하세요.

## 검증

전체 테스트:

```bash
python -m pip install -r requirements-dev.txt
pytest
```

핵심 런타임 테스트만 실행하려면:

```bash
pytest tests/test_signal_schema.py tests/test_dispatch.py tests/test_market_hours.py tests/test_off_hours_policy.py tests/test_subscriber_smoke.py tests/test_multi_account_domestic.py tests/test_multi_account_kis_auth.py tests/test_multi_account_us.py tests/test_telegram_fetch.py
```

Docker 설치 스크립트 변경을 확인하려면:

```bash
pytest tests/test_docker_installer_smoke.py
```

## 운영 전 체크리스트

- [ ] `.env`에 Pub/Sub 값과 Telegram 설정을 입력했다.
- [ ] `trading/config/kis_devlp.yaml`에 KIS 계좌와 API 키를 입력했다.
- [ ] 먼저 `default_mode: demo` 또는 `--dry-run`으로 확인했다.
- [ ] Pub/Sub readiness check를 통과했다.
- [ ] 장외 정책과 모의/실전 계좌 구분을 이해했다.
- [ ] Docker/cron을 사용한다면 `.env` 변경 후 컨테이너 정의를 재생성했다.

## 더 읽기

- English guide: [README.en.md](README.en.md)
- 원본 프로젝트: <https://github.com/dragon1086/prism-insight>
- 원 제작자 스폰서: <https://github.com/sponsors/dragon1086>


## 원본 발행 신호의 비중 호환성

- `BUY.position_fraction`: 생략하면 1.0, 유효 범위는 (0, 1]. 0.3이면 해당 계정·전략이 계산한 1회 매수 예산의 30%만 주문합니다. 예산을 확인할 수 없는 경우 전액 매수로 대체하지 않습니다.
- `SELL.sell_denominator`: 생략하면 1. 양의 정수 2라면 보유 수량의 절반(주식 수량 소수점 버림)을 매도합니다. 원본이 `SELL.sell_fraction`(소수 4자리 이내의 정확한 비중, (0, 1])을 보내면 분모 대신 해당 비중을 우선 적용합니다. 잘못된 명시 비중은 전량 매도로 대체하지 않고 거부하며, 분모가 2 이상이면 비중 1은 허용하지 않습니다. 자체 매도 전략 비중은 발행 비중과 한 번만 곱하고, 최종 수량은 정수 주식 단위로 내림합니다.

**ADD(기존 포지션 증액) 신호는 아직 미지원**입니다. 기존 보유 확인·슬롯 상한·영속적인 중복 방지 기능 없이 신규 매수로 처리하면 위험하기 때문에 주문 없이 ACK합니다. 원본의 BTC 거래·AI 분석·발행 기능은 경량 포크 범위에서 제외합니다.

모의계좌와 `--dry-run`에서 충분히 검증한 다음 실제 거래에 사용하세요.
