**한국어** | [English](README.en.md)

# Japan StayFinder (`stayfinder`)

[![Python 3.11+](https://img.shields.io/badge/python-3.11%2B-blue.svg)](https://www.python.org/)
[![License: PolyForm Noncommercial 1.0.0](https://img.shields.io/badge/license-PolyForm%20Noncommercial%201.0.0-orange.svg)](LICENSE)
[![MCP: 13 Tools](https://img.shields.io/badge/MCP-13%20tools%20(stdio)-purple.svg)](interfaces/mcp_server.py)
[![uv](https://img.shields.io/badge/package%20manager-uv-DE5FE9.svg)](https://docs.astral.sh/uv/)

일본 여행 **숙소(호텔·비즈니스호텔·맨션·에어비앤비) + 왕복 항공권(Google Flights)** 통합 최저가 검색·비교 로컬 MCP 서버 및 CLI 도구입니다.  
**Claude Code**와 **Antigravity (AGY)**를 모두 공식 지원하며(표준 `stdio` MCP + 스킬 내장), 도쿄·오사카·교토·후쿠오카·삿포로 프리셋과 향후 FastAPI 웹 전환을 위해 코어 도메인(`core/`)과 인터페이스(`interfaces/`)를 완전히 분리했습니다.

## 목차

- [핵심 특징](#핵심-특징)
- [실행 모드 비교](#실행-모드-비교)
- [빠른 시작](#빠른-시작)
- [환경 변수 설정](#환경-변수-설정)
- [AI 에이전트 연동 (Claude Code & Antigravity)](#ai-에이전트-연동-claude-code--antigravity)
- [제공 MCP 도구 (13종)](#제공-mcp-도구-13종)
- [주요 CLI 사용법](#주요-cli-사용법)
- [프로젝트 구조](#프로젝트-구조)
- [보안 및 준법 원칙](#보안-및-준법-원칙)
- [라이선스](#라이선스)

---

## 핵심 특징

### 1. 숙소 + 항공권 통합 탐색 & 날짜 조합 최적화
- **광역 숙소 탐색**: `SerpApi Google Hotels`(부킹닷컴·아고다·호텔스닷컴) + 선택적 `라쿠텐 트래블 공식 API`(`RAKUTEN_APP_ID` 설정 시)를 병행해 실질 최저가를 수집합니다. `detail_top_n`으로 `property_token` 기반 OTA별 가격을 분해합니다.
- **항공권 + 숙소 합산 비교 (`compare_trip_windows`)**: 날짜 범위 내 모든 N박 슬라이딩 구간의 **[왕복 항공권 + N박 숙소 + 공항 왕복 교통비 = 실결제 총액(`true_total_krw`)]**을 한 표에 비교·정렬합니다.
- **하이브리드 발권유형 비교 (`O(M+N)`)**: 출발편·귀국편 편도 분리(`type=2`) 매트릭스를 기준으로, 선택적 `Google Flights` 왕복(`deep_search`, `verify_roundtrip_top_k`, `verify_all_roundtrip`) 및 `네이버 항공권`(`include_naver`, 일반 vs 카드할인 분리) 결과를 통합 정렬합니다.
- **공항↔숙소 교통비·위탁수하물 정규화 (`API 0회`)**: `NRT`/`HND` 등 일본 7개 주요 공항 × 도심 권역별 왕복 교통비(`express`/`budget`, 오픈조 지원, 좌표 기반 허브 자동 매칭)와 위탁수하물 0kg/15kg 추가 비용을 반영해 `effective_total_krw`로 역전 여부를 판별합니다.
- **무료 딥링크 생성**: API 호출 0회로 항공권 플랫폼(Google Flights·네이버 항공권·스카이스캐너·트립닷컴 + 도쿄 `NRT` 검색 시 ZIPAIR 공홈)과 6대 숙소 플랫폼(부킹닷컴·아고다·호텔스닷컴·에어비앤비·라쿠텐·Sumyca Stay) 필터 딥링크를 즉시 생성합니다.

### 2. 토큰·쿼터 절감 캐시 계층
- **SQLite 응답 캐시 (숙소 6시간 · 항공권 1시간 TTL 분리)**: 요청 파라미터 SHA-256 해시 기반으로 중복 API 호출을 차단하고, `--dry-run` 예상 쿼터 계산기로 무료 쿼터를 보호합니다. (유료 조회 MCP 도구는 `dry_run=True` 기본값)
- **항공 신선도 감지 & 매트릭스 자동 재사용**: `query_flight_matrix`는 `freshness.is_stale`(1시간 초과 여부)을 반환하며, `compare_trip_windows`는 유효 기간 내 저장된 매트릭스(편도·왕복·네이버 통합)만 자동 재사용합니다.
- **에어비앤비 정적·가격 분리 캐시**: 방 메타데이터(전용욕실·역 도보·호스트·후기)는 **14일**, 가격 스냅샷은 **6시간** TTL로 분리 저장해 재조회 시 Chrome 실행과 토큰을 절감합니다.
- **가격 히스토리 & 환율 캐시**: SQLite 누적 가격 하락 추적(`history`), 일본 공휴일 기반 성수기 점수 산출, 무료 실시간 환율(24시간 캐시)을 내장했습니다.

### 3. 일본 숙소 특화 정밀 판별
- **전용 욕실 3단계 분류 (`confirmed_private` | `unknown` | `shared_excluded`)**: 도미토리·캡슐·게스트하우스·공용욕실을 기본 제외하되, `CABIN`이 호텔명에 들어간 일반 호텔이나 `大浴場(대욕장)` + `ユニットバス(객실 욕실)` 병기 호텔은 오제거하지 않습니다.
- **글로벌 라쿠텐 트래블 어댑터 (`SerpApi 0회`)**: 일본 공식 API 지역락 환경에서도 `travel.rakuten.com/kor/ko-kr/`를 통해 KRW 총액·전용욕실·역 도보·평점·쿠폰을 수집합니다(6시간 SQLite 캐시).
- **역세권 & 편의점·마트 400m 검증**: 플랫폼 도보 텍스트 파싱과 무료 **OpenStreetMap Overpass API**(약 11m 격자 양자화 + 30일 SQLite 캐시)를 결합했습니다.

---

## 실행 모드 비교

| 구분 | `public_api` (기본값) | `local_personal` (개인 로컬) |
|---|---|---|
| **1차 숙소/항공 API** | SerpApi (Google Hotels/Flights), 라쿠텐 공식 API(선택) | 동일 |
| **로컬 Chrome 프로필** | 접근 안 함 | `./.browser_profile/<provider>` 사용 (`0700`) |
| **추가 기능** | 필터 딥링크 생성, 캐시·히스토리 조회 | 에어비앤비 목록·상세 검증, 글로벌 라쿠텐 트래블 검색, 상위 N개 OTA 회원가 재확인 |
| **권장 환경** | 데모·공유·멀티유저 웹 어댑터([web_api_stub.py](interfaces/web_api_stub.py)) | 본인 PC 전용 최저가 검증 |

---

## 빠른 시작

[uv](https://docs.astral.sh/uv/) 설치 후 아래 순서로 준비합니다 (macOS / Linux / Windows).

```bash
# 1. 저장소 클론 및 의존성 설치
git clone https://github.com/jhch1113/travel_japan.git
cd travel_japan
uv sync --extra dev

# 2. (선택) local_personal 브라우저 도구 사용 시 Chromium 설치
uv run playwright install chromium

# 3. 환경 변수 템플릿 복사 후 SERPAPI_API_KEY 입력
cp .env.example .env

# 4. API 키 없이 전체 파이프라인 즉시 검증 (--mock 모드)
uv run stayfinder search --preset presets/tokyo_2027_jan.yaml --mock
uv run stayfinder trip --city tokyo --origin ICN --start-date 2027-01-04 --end-date 2027-01-12 -n 6 --mock

# 5. 테스트 실행
uv run pytest -q
```

---

## 환경 변수 설정

[`.env.example`](.env.example)을 `.env`로 복사해 필요한 값만 입력합니다.

| 변수명 | 필수 여부 | 기본값 | 설명 |
|---|---|---|---|
| `STAYFINDER_MODE` | 선택 | `public_api` | `public_api` 또는 `local_personal` |
| `SERPAPI_API_KEY` | 실조회 시 필수 | *(비어 있음)* | Google Hotels · Google Flights 조회용 키 |
| `RAKUTEN_APP_ID` | 선택 | *(비어 있음)* | 라쿠텐 트래블 공식 API 앱 ID (미설정 시 자동 스킵) |
| `RAKUTEN_ACCESS_KEY` | 선택 | *(비어 있음)* | 라쿠텐 신규 오픈API 액세스 키 |
| `RAKUTEN_AFFILIATE_ID` | 선택 | *(비어 있음)* | 라쿠텐 제휴 ID |
| `STAYFINDER_JPY_TO_KRW_RATE` | 선택 | `8.31` | 오프라인/`--mock` 폴백 환율 (1 JPY → KRW; 실조회는 실시간 환율 자동 사용) |
| `STAYFINDER_CACHE_DB_PATH` | 선택 | `.cache/stayfinder_cache.sqlite` | SQLite 캐시 DB 경로 |
| `STAYFINDER_CACHE_TTL_SECONDS` | 선택 | `21600` | 숙소/검색 캐시 TTL (초, 기본 6시간) |
| `STAYFINDER_FLIGHT_CACHE_TTL_SECONDS` | 선택 | `3600` | 항공권 캐시 TTL (초, 기본 1시간) |
| `STAYFINDER_OVERPASS_TTL_SECONDS` | 선택 | `2592000` | Overpass 공간 캐시 TTL (초, 기본 30일) |
| `STAYFINDER_BROWSER_PROFILE_DIR` | 선택 | `.browser_profile` | `local_personal` 전용 Chrome 프로필 디렉터리 |

---

## AI 에이전트 연동 (Claude Code & Antigravity)

### A. Claude Code (자동 인식)
저장소 루트에 [`.mcp.json`](.mcp.json), [`CLAUDE.md`](CLAUDE.md), [`.claude/skills/japan-stay-planner/SKILL.md`](.claude/skills/japan-stay-planner/SKILL.md)가 포함되어 있습니다.

1. 위 빠른 시작(`uv sync --extra dev`, `.env` 설정)을 완료합니다.
2. 프로젝트 루트에서 `claude`를 실행하고 `.mcp.json`의 `japan-stayfinder` 서버 사용을 승인하면 **13개 MCP 도구**와 스킬이 즉시 활성화됩니다.
3. 전역으로 등록하려면 아래 명령을 실행하세요:
   ```bash
   claude mcp add --transport stdio japan-stayfinder -- uv run --directory /path/to/repo stayfinder-mcp
   ```

### B. Antigravity (AGY)
[`.agents/skills/japan-stay-planner/SKILL.md`](.agents/skills/japan-stay-planner/SKILL.md)는 자동 인식됩니다.  
전역 MCP 설정 파일(`~/.gemini/config/mcp_config.json`)에 아래 항목을 추가한 뒤 AGY를 재시작하세요:

```json
{
  "mcpServers": {
    "japan-stayfinder": {
      "command": "uv",
      "args": ["run", "--directory", "/path/to/repo", "stayfinder-mcp"],
      "env": {
        "PYTHONUNBUFFERED": "1"
      }
    }
  }
}
```
> **팁:** 가상환경 Python을 직접 지정하려면 `"command": "/path/to/repo/.venv/bin/python"`, `"args": ["-m", "interfaces.mcp_server"]`, `"cwd": "/path/to/repo"`로 설정하면 됩니다.

---

## 제공 MCP 도구 (13종)

| 도구명 | 비용 / 모드 | 설명 |
|---|---|---|
| `search_stays` | SerpApi (캐시·`dry_run`) | 프리셋 또는 필터(평점·예산·권역·도미토리 제외)로 최저가 숙소 검색 (`detail_top_n` 지원) |
| `recommend_cheapest_dates` | 0회 (라쿠텐 선택) | 일본 공휴일 달력 + 라쿠텐 시세(설정 시) 기반 슬라이딩 윈도우 최저가 날짜 추천 |
| `get_filtered_deeplinks` | 0회 | 6대 숙소 플랫폼(부킹·아고다·호텔스·에어비앤비·라쿠텐·Sumyca Stay) 조건 필터 검색 딥링크 생성 |
| `get_price_history` | 0회 (로컬) | SQLite 누적 가격 히스토리 및 직전 조회 대비 가격 하락 내역 조회 |
| `search_flights` | SerpApi (`dry_run=True` 기본) | `Google Flights` 날짜 구간별 왕복 최저가 + 4대 항공권 딥링크 (`outbound_times`/`return_times` 지원) |
| `build_flight_matrix` | SerpApi (`dry_run=True` 기본) | 출발·귀국 편도(`type=2`) + 선택적 왕복(`deep_search`, `verify_roundtrip_top_k`, `verify_all_roundtrip`)·네이버(`include_naver`) 하이브리드 매트릭스 저장 및 가격 변동(diff) 계산 |
| `query_flight_matrix` | 0회 (로컬) | 저장된 매트릭스 JSON에서 발권유형(`oneway_split_*` / `google_roundtrip` / `naver_roundtrip`)·결제조건(일반/카드할인 분리)·공항교통비·수하물·신선도(`freshness`) 기준으로 통합 최저가 즉시 조회 |
| `search_naver_flights` | SerpApi 0회 / `local_personal` | 네이버 항공권(`flight.naver.com`) 왕복 최저가(일반 vs 카드할인 분리, 1시간 SQLite 캐시, `windows` 다중 구간 배치 지원) 로컬 조회 |
| `compare_trip_windows` | SerpApi (`dry_run=True` 기본) | 모든 N박 구간의 **[왕복 항공권 + N박 숙소 + 공항 교통비 = `true_total_krw`]** 비교·정렬 (유효 기간 내 매트릭스 자동 재사용) |
| `inspect_airbnb_listings` | Chrome / `local_personal` | 에어비앤비 상세 페이지에서 전용욕실·역 도보·호스트·후기·총액 추출 (정적 14일·가격 6시간 캐시) |
| `query_cached_airbnb` | 0회 (로컬) | 로컬 에어비앤비 캐시에서 일정·예산·평점·지역·가격하락 조건으로 즉시 조회 |
| `search_rakuten_global` | SerpApi 0회 / `local_personal` | 글로벌 라쿠텐 트래블(`travel.rakuten.com/kor/ko-kr/`) KRW 총액·전용욕실·역 도보·평점 수집 (MCP 옵션: `exclude_suburbs`, `area_include`, `verbose`) |
| `verify_top_candidates_logged_in` | Chrome / `local_personal` | 상위 N개 OTA 후보를 내 로그인 세션으로 열어 회원 할인가 재확인 |

---

## 주요 CLI 사용법

```bash
# 1. 숙소 검색 전 예상 쿼터 및 캐시 히트 확인 (--dry-run)
uv run stayfinder search --preset presets/tokyo_2027_jan.yaml --dry-run

# 2. 날짜 구간별 [항공권 + 숙소] 합산 총액 비교 (먼저 --dry-run 확인)
uv run stayfinder trip --city tokyo --origin ICN --start-date 2027-01-04 --end-date 2027-01-12 -n 6 --max-per-night-krw 60000 --dry-run

# 3. 날짜 구간별 왕복 항공권 최저가 + 4대 항공권 딥링크 (시간대 필터 지원)
uv run stayfinder flights --city tokyo --origin ICN,GMP --start-date 2027-01-03 --end-date 2027-01-11 -n 5 --outbound-times 5,11 --return-times 12,23 --dry-run

# 4. 하이브리드 항공권 매트릭스 저장(O(M+N)) & 교통비·수하물 반영 조회
uv run stayfinder flight-matrix --city tokyo --origin ICN,GMP --start-date 2027-01-03 --end-date 2027-01-11 --min-nights 5 --outbound-times 5,11 --return-times 12,23 --verify-roundtrip-top-k 3 --include-naver --target-area shinjuku --checked-baggage --dry-run
uv run stayfinder flight-query --min-nights 6 --max-total-krw 450000

# 4-1. [local_personal · SerpApi 0회] 네이버 항공권 왕복 최저가 단독 조회
uv run stayfinder naver-flights --city tokyo --origin ICN,GMP --outbound-date 2027-01-03 --return-date 2027-01-09 --outbound-times 5,11 --return-times 12,23

# 5. 유료 API 호출 없이 5대 숙소 플랫폼 딥링크 생성
uv run stayfinder deeplinks --city tokyo --checkin 2027-01-04 --nights 6 --adults 1

# 6. [local_personal] 로그인 세션 준비 & 에어비앤비 상세 검증
uv run stayfinder auth login --provider airbnb
uv run stayfinder auth status
uv run stayfinder inspect-airbnb 974945404048276691 --checkin 2027-01-04 --checkout 2027-01-10

# 7. [Chrome·API 0회] 로컬 에어비앤비 캐시 조회
uv run stayfinder airbnb-cache --nights 5 --max-per-night-krw 60000 --confirmed-private

# 8. [local_personal · SerpApi 0회] 글로벌 라쿠텐 트래블 검색
uv run stayfinder rakuten-global --city tokyo --checkin 2027-01-03 --checkout 2027-01-08 --adults 1 --min-rating 7.0 --max-per-night-krw 60000 --max-pages 5 --confirmed-only
```

---

## 프로젝트 구조

```text
.
├── pyproject.toml                       # 패키지·의존성·스크립트 (stayfinder, stayfinder-mcp)
├── .mcp.json                            # Claude Code용 공용 MCP 설정 (절대경로 없음)
├── CLAUDE.md                            # Claude Code 프로젝트 규칙 및 워크플로우
├── .agents/skills/japan-stay-planner/   # Antigravity (AGY) 스킬
├── .claude/skills/japan-stay-planner/   # Claude Code 스킬
├── .env.example                         # 환경 변수 템플릿 (실제 키 미포함)
├── presets/                             # tokyo, osaka, kyoto, fukuoka, sapporo 프리셋 YAML
├── core/                                # 인터페이스 의존성 0% 도메인/어댑터 계층
│   ├── cache/                           # sqlite_cache.py, airbnb_cache.py (정적 14일·가격 6시간)
│   ├── models/                          # query, offer, result, airbnb_detail, flight (Pydantic v2)
│   ├── pricing/                         # currency.py, fx_rate.py, tax_estimator.py, airport_transit.py, baggage.py
│   ├── providers/                       # serpapi_hotels, serpapi_flights, rakuten, rakuten_global_browser,
│   │                                    # naver_flights_browser, airbnb_browser, ota_verifier, deeplinks
│   ├── services/                        # search_service.py, trip_service.py, flight_matrix_service.py
│   └── ...                              # calendar, classifiers, enrichers, pricing, browser, pipeline
├── interfaces/
│   ├── cli.py                           # Typer + Rich CLI
│   ├── mcp_server.py                    # stdio MCP 서버 (13종 도구)
│   └── web_api_stub.py                  # 향후 웹 연동용 비동기 어댑터 & FastAPI 팩토리
└── tests/                               # 단위·통합·아키텍처 경계·보안 가드 pytest 스위트
```

---

## 보안 및 준법 원칙

- **비밀정보 비저장**: `.env`, API 키, 쿠키, `.browser_profile/`, `.cache/`, `outputs/`는 [`.gitignore`](.gitignore)로 추적에서 원천 제외되며 로그·캐시 키에도 기록되지 않습니다.
- **전용 브라우저 프로필 격리**: `./.browser_profile/<provider>`는 로컬 PC에서 소유자 전용 권한(`0700`)으로 생성되며 저장소에 포함되지 않습니다.
- **CAPTCHA / 본인인증 준법 가드**: 실행 중 CAPTCHA, Turnstile, 본인 인증 화면이 감지되면 절대 우회하지 않고 즉시 일시 정지합니다.
- **모드 분리**: `public_api` 모드(기본값)에서는 로컬 브라우저 프로필에 접근하지 않으며, 다중 사용자 웹 어댑터([interfaces/web_api_stub.py](interfaces/web_api_stub.py))에서도 `public_api`가 강제됩니다.
- **비제휴·면책 고지**: 본 프로젝트는 Google, Naver, Airbnb, Rakuten, Booking.com, Agoda, Hotels.com, Skyscanner, Trip.com, ZIPAIR와 제휴·승인 관계가 없는 비공식 개인용 도구입니다. `local_personal` 브라우저 모드 사용 시 각 플랫폼 이용약관(ToS) 준수 책임은 실행 사용자 본인에게 있으며, 대량 수집·데이터 재배포·상업적 이용을 금지합니다.

---

## 라이선스

이 프로젝트는 [PolyForm Noncommercial License 1.0.0](LICENSE)로 배포됩니다. (Copyright (c) 2026 jhch — 비상업적 목적에 한해 사용 가능하며, 상업적 이용은 금지됩니다.)
