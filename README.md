# Japan StayFinder (`stayfinder`)

일본 여행 **숙소(호텔·비즈니스호텔·맨션·에어비앤비) + 왕복 항공권(Google Flights)** 통합 최저가 검색·비교 로컬 MCP 서버 및 CLI 도구입니다.  
**Claude Code**와 **Antigravity (AGY)**를 모두 공식 지원하며(표준 `stdio` MCP + 스킬 내장), 도쿄·오사카·교토·후쿠오카·삿포로 프리셋과 향후 FastAPI 웹 전환을 위해 **코어 도메인(`core/`)과 인터페이스(`interfaces/`)를 완전히 분리**해 설계했습니다.

---

## 핵심 특징

1. **숙소 + 항공권 통합 파이프라인**
   - **1차 광역 숙소 탐색 (`public_api` & `local_personal` 공통)**:
     - **부킹닷컴 · 아고다 · 호텔스닷컴** (`SerpApi Google Hotels`): 요청 파라미터 SHA-256 해시 기반 SQLite 캐시(기본 TTL 6시간, `--force-refresh`)와 `--dry-run` 예상 쿼터 계산기로 무료 쿼터 보호, `detail_top_n`으로 `property_token` 기반 OTA별 가격 분해.
     - **라쿠텐 트래블 공식 API** (선택): `RAKUTEN_APP_ID` 설정 시 일본 현지 비즈니스호텔 시세와 객실/욕실 정보를 함께 수집(미설정 시 자동 스킵).
     - **스마트 날짜 구간 선별 & 가격 히스토리**: 일본 공휴일 달력(연말연시, 성인의 날 등) 기반 성수기 점수 산출 + SQLite 누적 가격 하락 추적(`history`) + 무료 실시간 환율(24시간 캐시).
   - **항공권 + 숙소 날짜 조합 최적화 (`search_flights`, `compare_trip_windows`)**:
     - 기존 `SERPAPI_API_KEY`로 `Google Flights` 왕복 최저가·항공사·직항/경유·시세 수준(`low/typical/high`)을 날짜 구간별로 조회.
     - 날짜 범위 내 모든 N박 슬라이딩 구간의 **[왕복 항공권 + N박 숙소 = 총 여행경비]**를 한 표에 비교·정렬.
     - API 호출 0회로 **Google Flights · 네이버 항공권 · 스카이스캐너 · 트립닷컴** 4대 항공권 딥링크 및 **5대 숙소 플랫폼 딥링크** 즉시 생성.
   - **2차 내 계정 기준 조회·검증 (`local_personal` 모드 전용)**:
     - **에어비앤비 목록 파서 & 상세 검증(`inspect_airbnb_listings`)**: 내 Chrome 로그인 프로필로 집 전체 + 욕실 포함 목록을 수집하고, 상위 후보 상세 페이지를 열어 **전용/공용 욕실 근거, 역 도보 설명, 호스트/슈퍼호스트, 평점·후기 요약, 총액**을 추출.
     - **상위 N개 OTA 회원가 재확인**: 1차 상위 후보 링크만 내 로그인 세션으로 열어 Genius / VIP 회원 할인가를 갱신.

2. **일본 숙소 특화 정밀 판별 및 공간 보강**
   - **독실·전용 욕실 3단계 분류 (`confirmed_private` | `unknown` | `shared_excluded`)**:
     - 도미토리·캡슐·게스트하우스·공용욕실을 기본 제외하되, `CABIN`이 호텔명에 들어간 일반 비즈니스호텔이나 `大浴場(대욕장)` + `ユニットバス(객실 욕실)` 병기 호텔은 오제거하지 않도록 정밀 판별.
   - **역세권 & 편의점·마트 400m 검증**: 플랫폼 도보 텍스트 파싱 + 무료 **OpenStreetMap Overpass API**(약 11m 격자 양자화 + 30일 SQLite 캐시).

---

## 디렉터리 구조

```text
.
├── pyproject.toml                  # 패키지·의존성·스크립트(`stayfinder`, `stayfinder-mcp`)
├── .mcp.json                       # Claude Code / 표준 MCP 클라이언트용 공용 설정 (절대경로 없음)
├── CLAUDE.md                       # Claude Code용 프로젝트 규칙 및 워크플로우 가이드
├── .agents/skills/japan-stay-planner/  # Antigravity (AGY) 스킬
├── .claude/skills/japan-stay-planner/  # Claude Code 스킬
├── .env.example                    # 환경변수 템플릿 (실제 키 미포함)
├── .gitignore                      # .env, .browser_profile/, .cache/, outputs/ 등 개인 데이터 제외
├── presets/                        # tokyo, osaka, kyoto, fukuoka, sapporo 프리셋 YAML
├── core/                           # 인터페이스 의존성 0% 순수 도메인/어댑터 계층
│   ├── models/                     # query, offer, result, airbnb_detail, flight (Pydantic v2)
│   ├── providers/                  # serpapi_hotels, serpapi_flights, rakuten, airbnb_browser, ota_verifier, deeplinks
│   ├── services/                   # search_service.py, trip_service.py
│   └── ...                         # cache, calendar, classifiers, enrichers, pricing, browser, pipeline
├── interfaces/
│   ├── cli.py                      # Typer + Rich CLI
│   ├── mcp_server.py               # 공식 mcp SDK 기반 stdio MCP 서버 (8종 도구)
│   └── web_api_stub.py             # 향후 웹 연동용 비동기 어댑터 & FastAPI 팩토리
└── tests/                          # 단위·통합·아키텍처 경계·보안 가드 pytest 스위트
```

---

## 설치 및 빠른 시작 (macOS / Linux / Windows)

[uv](https://docs.astral.sh/uv/) 설치 후 3줄이면 준비됩니다.

```bash
# 1. 저장소 클론 및 의존성 설치
git clone https://github.com/jhch1113/travel_japan.git
cd travel_japan
uv sync --extra dev

# 2. 환경변수 파일 복사 후 SERPAPI_API_KEY 입력 (선택: RAKUTEN_APP_ID)
cp .env.example .env

# 3. API 키 없이 전체 파이프라인 즉시 검증 (--mock 모드)
uv run stayfinder search --preset presets/tokyo_2027_jan.yaml --mock
uv run stayfinder trip --city tokyo --origin ICN --start-date 2027-01-04 --end-date 2027-01-12 -n 6 --mock

# 4. 테스트 실행
uv run pytest -q
```

---

## Claude Code & Antigravity (AGY) 연동 방법

### A. Claude Code에서 쓰기 (자동 인식)
레포 루트에 `.mcp.json`, `CLAUDE.md`, `.claude/skills/japan-stay-planner/SKILL.md`가 이미 포함되어 있습니다.

1. 위 설치 단계(`uv sync`, `.env` 설정)를 완료합니다.
2. 프로젝트 디렉터리에서 `claude`를 실행하고 `.mcp.json`의 `japan-stayfinder` 서버 사용을 승인하면 8개 MCP 툴과 스킬이 즉시 활성화됩니다.
3. 전역으로 등록하고 싶다면:
   ```bash
   claude mcp add --transport stdio japan-stayfinder -- uv run --directory /path/to/repo stayfinder-mcp
   ```

### B. Antigravity (AGY)에서 쓰기
`.agents/skills/japan-stay-planner/SKILL.md`는 자동 인식됩니다. Antigravity MCP 설정(`.agents/mcp_config.json` 또는 전역 MCP 설정)에 아래 항목을 추가하세요:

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
*(가상환경 파이썬을 직접 지정하려면 `"command": "/path/to/repo/.venv/bin/python"`, `"args": ["-m", "interfaces.mcp_server"]`, `"cwd": "/path/to/repo"`를 사용하세요.)*

---

## 제공 MCP 도구 (12종)

| 도구명 | 설명 |
|---|---|
| `search_stays` | 프리셋 또는 자연어 필터(평점·예산·권역·도미토리 제외)로 최저가 숙소 검색 (`dry_run`, `detail_top_n` 지원) |
| `recommend_cheapest_dates` | 일본 공휴일 달력 + (설정 시) 라쿠텐 시세 기반 슬라이딩 윈도우 최저가 날짜 추천 |
| `get_filtered_deeplinks` | 5개 숙소 플랫폼 조건 필터 반영 검색 딥링크 무료 생성 |
| `get_price_history` | SQLite 누적 가격 히스토리 및 직전 조회 대비 가격 하락 내역 조회 |
| `search_flights` | `Google Flights`(SerpApi) 날짜 구간별 왕복 최저가 + 4대 항공권 플랫폼 딥링크 (`outbound_times`/`return_times`, `dry_run=True` 기본) |
| `build_flight_matrix` | 출발·귀국 편도(`type=2`)를 분리 조회해 지정 시간대만 경량 JSON으로 저장하고 모든 N박 조합과 가격 변동(diff)을 계산 (`O(M+N)` 호출, `dry_run=True` 기본) |
| `query_flight_matrix` | **[API 0회 · 초저토큰]** 저장된 편도 매트릭스 JSON에서 박수·예산·항공사·제외날짜로 왕복 조합 즉시 조회 |
| `compare_trip_windows` | 날짜 범위 내 모든 N박 구간의 **[왕복 항공권 + N박 숙소 = 합산 총 여행경비]** 비교·정렬 (`dry_run=True` 기본) |
| `inspect_airbnb_listings` | (`local_personal`) 에어비앤비 상위 후보 상세 페이지를 Chrome으로 열어 전용욕실·역 도보·호스트·후기·총액 추출. 정적 정보(14일)·가격(6시간) 분리 JSON 캐시 히트 시 Chrome 생략 + 가격 변동 보고 |
| `query_cached_airbnb` | **[Chrome·API 0회]** 로컬에 축적된 에어비앤비 메타데이터+가격 스냅샷을 일정·예산·평점·지역·가격하락 조건으로 즉시 조회 |
| `search_rakuten_global` | (`local_personal` · **SerpApi 0회**) 일본 API 지역락 없이 글로벌 라쿠텐 트래블(`travel.rakuten.com/kor/ko-kr/`)에서 KRW 총액·전용욕실·역 도보·평점·쿠폰 수집 (6시간 SQLite 캐시) |
| `verify_top_candidates_logged_in` | (`local_personal`) 상위 N개 OTA 후보를 내 로그인 Chrome 세션으로 열어 회원 할인가 재확인 |

---

## 주요 CLI 사용법

```bash
# 1. 숙소 검색 전 예상 쿼터 및 캐시 히트 확인 (--dry-run)
uv run stayfinder search --preset presets/tokyo_2027_jan.yaml --dry-run

# 2. 날짜 구간별 [항공권 + 숙소] 합산 총액 비교 (먼저 --dry-run 확인)
uv run stayfinder trip --city tokyo --origin ICN --start-date 2027-01-04 --end-date 2027-01-12 -n 6 --max-per-night-krw 60000 --dry-run

# 3. 날짜 구간별 왕복 항공권 최저가 + 4대 항공권 딥링크 (시간대 필터 지원)
uv run stayfinder flights --city tokyo --origin ICN,GMP --start-date 2027-01-03 --end-date 2027-01-11 -n 5 --outbound-times 5,11 --return-times 12,23 --dry-run

# 3-1. [최적화] 편도 분리 항공권 매트릭스 JSON 저장(O(M+N)) & API 0회 로컬 조합 조회
uv run stayfinder flight-matrix --city tokyo --origin ICN,GMP --start-date 2027-01-03 --end-date 2027-01-11 --min-nights 5 --outbound-times 5,11 --return-times 12,23 --dry-run
uv run stayfinder flight-query --min-nights 6 --max-total-krw 450000

# 4. 유료 API 호출 없이 5대 숙소 플랫폼 딥링크만 생성
uv run stayfinder deeplinks --city tokyo --checkin 2027-01-04 --nights 6 --adults 1

# 5. [local_personal 전용] 본인 Chrome 프로필 로그인 세션 준비 & 에어비앤비 상세 검증
uv run stayfinder auth login --provider airbnb
uv run stayfinder auth status
uv run stayfinder inspect-airbnb 974945404048276691 --checkin 2027-01-04 --checkout 2027-01-10

# 6. [Chrome·API 0회] 로컬 에어비앤비 캐시 조회 (전용욕실 확정 + 1박 6만원 이하)
uv run stayfinder airbnb-cache --nights 5 --max-per-night-krw 60000 --confirmed-private

# 7. [local_personal · SerpApi 0회] 글로벌 라쿠텐 트래블 검색 (선택: `auth login --provider rakuten`으로 쿠폰/회원가 연동)
uv run stayfinder rakuten-global --city tokyo --checkin 2027-01-03 --checkout 2027-01-08 --adults 1 --min-rating 7.0 --max-per-night-krw 60000 --max-pages 5 --confirmed-only
```

---

## 보안 및 준법 원칙

- **비밀정보 비저장**: `.env`, API 키, 쿠키, `.browser_profile/`, `.cache/`는 `.gitignore`로 Git 추적에서 원천 제외되며 로그·캐시 키에도 기록되지 않습니다.
- **전용 브라우저 프로필 격리**: `./.browser_profile/<provider>`는 각 사용자의 로컬 PC에서 소유자 전용 권한(`0700`)으로 생성되며 저장소에 포함되지 않습니다.
- **CAPTCHA / 본인인증 준법 가드**: 실행 중 CAPTCHA, Turnstile, 본인 인증 화면이 감지되면 **절대 우회하지 않고 즉시 일시 정지**합니다.
- **모드 분리**: `public_api` 모드(기본값)에서는 로컬 브라우저 프로필에 접근하지 않으며, 다중 사용자 웹 어댑터([interfaces/web_api_stub.py](interfaces/web_api_stub.py))에서도 `public_api`가 강제됩니다.
