---
name: japan-stay-planner
description: >-
  Use this skill when the user asks to find, compare, evaluate, or track Japan
  accommodations (hotels, business hotels, mansions, apart-hotels, Airbnbs) and
  round-trip flights (Google Flights + multi-platform flight deeplinks) for Tokyo,
  Osaka, Kyoto, Fukuoka, Sapporo, etc., compare combined Flight+Stay totals across
  date windows, inspect Airbnb detail pages, filter by rating/budget/area/private
  bathroom/station/convenience store, or cross-check reviews and OTA prices.
  Combines `japan-stayfinder` MCP/CLI tools with web search (`search_web` / `WebSearch`) and LLM synthesis.
---

# Japan Stay Planner (Hybrid StayFinder + Web Search + LLM Workflow)

Combine deterministic structured search from `japan-stayfinder` (SerpApi Google Hotels & Google Flights, Rakuten API, `property_token` OTA breakdown, OSM Overpass 400m/800m metrics, live FX rate, SQLite cache & price history, local Chrome Airbnb detail inspection & member-price verification) with web search (`search_web` in Antigravity / `WebSearch` in Claude Code) and LLM synthesis.

## Default Policy & Safety Rules

1. **Accommodation types (Default)**: Exclude **dormitories, capsules, hostels, and guesthouses** (`exclude_guesthouses=True`, `private_room_only=True`, `private_bathroom_only=True`), and **allow all other residential accommodation types** (hotels, business hotels, mansions, apartment hotels, residences, studios, Airbnb entire homes). Only change this if the user explicitly asks to include guesthouses or restrict to a single type.
2. **Dry-run before paid API calls**: Always run `search_stays(..., dry_run=True)`, `search_flights(..., dry_run=True)`, `build_flight_matrix(..., dry_run=True)`, `compare_trip_windows(..., dry_run=True)`, or CLI `--dry-run` before invoking live SerpApi calls. If planned SerpApi calls > 0, show expected calls & cache hits and confirm with the user first.
3. **Never expose secrets**: Never print `.env` contents, API keys, cookies, or session tokens.
4. **Never bypass anti-bot/CAPTCHA gates**: If `paused_challenge` occurs in `local_personal` mode, pause immediately and let the user handle it in Chrome or skip that platform.
5. **Freshness Override Policy (Never serve stale flight caches silently)**:
   - Flight caches expire in **1 hour** (`flight_cache_ttl_seconds=3600`). Whenever `query_flight_matrix` reports `freshness.is_stale=True`, DO NOT present it as a current live price.
   - When the user says **"다시 검색", "최신 기준", "지금 기준", "다 종합해서 새로 찾아줘"**, do NOT silently rely on old caches:
     - Pass `force_refresh=True` directly on 0-SerpApi tools (`search_naver_flights`, `search_rakuten_global`, `inspect_airbnb_listings`).
     - Run `dry_run=True, force_refresh=True` on SerpApi tools (`build_flight_matrix` with `deep_search=True, verify_roundtrip_top_k=3, include_naver=True` and/or `search_stays`), show the exact fresh call count, and execute live on user approval.
     - Always state data freshness (`조회 시각 / 경과 분 / 캐시 여부`) in the final answer.

## Workflow Steps

### Step 1: Parse Natural-Language Prompt into Structured Filters
Translate the user's natural-language preferences directly into `search_stays` / `stayfinder search` parameters:
- **City & Preset**: Match `presets/tokyo_2027_jan.yaml`, `osaka_standard.yaml`, `kyoto_standard.yaml`, `fukuoka_standard.yaml`, or `sapporo_standard.yaml` (or pass `preset_path=None` with explicit `city`, `range_start`, `range_end`, `nights`).
- **Areas / Hubs**: Extract target neighborhoods into `priority_hubs` (e.g., `"신주쿠, 시부야 근처"` → `priority_hubs=["shinjuku", "shibuya"]`; `"난바/우메다"` → `["namba", "umeda"]`) AND pass the primary hub to flight ranking (`target_area="신주쿠"`, `transit_mode="express"` or `"budget"`).
- **Checked Baggage**: If the user specifies checked baggage (e.g., `"위탁수하물 포함"` / `"캐리어 15kg"`), pass `require_checked_baggage=True`. If unmentioned, note the 0kg vs 15kg add-on difference (₩70,000~90,000 RT) in 1 line.
- **Guest Rating**: Normalize onto 10-point scale into `min_rating` (e.g., `"이용객 평점 8점 이상"` or `"4.0 이상"` → `min_rating=8.0`).
- **Budget**: Convert to `max_per_night_krw` / `max_per_night_jpy` / `max_total_krw`. When the user says `"6만원 내외"` (around 60,000 KRW), apply a ~10% buffer (e.g. `max_per_night_krw=66000`) and explicitly state the applied buffer so good candidates at ₩62,000 aren't clipped.
- **Accommodation types**: Keep `exclude_guesthouses=True` by default so hotels, business hotels, mansions, apart-hotels, and entire-home Airbnbs all pass while dormitories and guesthouses are excluded.
- **FX rate**: Set `use_live_fx=True` on live runs (24h SQLite cached).

### Step 2: Screen Cheapest Date Windows & Dry-Run Quota Check
- Call `recommend_cheapest_dates` to identify Japanese holidays / peak weekends and the cheapest sliding date windows.
- Call `search_stays(..., dry_run=True)` (optionally proposing `detail_top_n=3` when Booking/Agoda/Hotels price breakdown is desired) and confirm API quota with the user before live calls.

### Step 3: Execute Search, OTA Breakdown & Member-Price Verification
- Run `search_stays` (with `detail_top_n=3` if approved, so top candidates are decomposed into Booking.com / Agoda / Hotels.com / Rakuten offers via `property_token`).
- Always call `get_filtered_deeplinks` for the top date window(s) to provide 6-platform pre-filtered search URLs (including Sumyca Stay).
- In `local_personal` mode, Airbnb entire-home/mansion listings, Airbnb detail inspection (`inspect_airbnb_listings` for top 2–5 room IDs to verify private/shared bathroom, station walk text, host/superhost, and review highlights), and Top-N logged-in member verification (`verify_top_candidates_logged_in`, supporting JPY & KRW pages) run using the user's saved Chrome profiles (check readiness via `.venv/bin/stayfinder auth status`).
- For flight prices or combined **Flight + Stay** date-window optimization, use `search_flights` (supports `deep_search`, `outbound_times`, `return_times`) and `compare_trip_windows` (always `dry_run=True` first; ranks by `true_total_krw` = Flight + Stay + Airport Transit). When exploring multiple nights within a date range (e.g., `01-03~01-11`, `min_nights=5`), prefer **`build_flight_matrix`** (one-way `type=2` split cache in `O(M+N)` calls + `deep_search=True`, `verify_roundtrip_top_k` duration-stratified Google RT checks, `verify_all_roundtrip=True` exact check, `include_naver=True`, and `target_area`/`transit_mode`/`require_checked_baggage`), followed by zero-call **`query_flight_matrix`** (supports `include_card_discounts`, `ticketing_types`, `target_area`, `transit_mode`, `require_checked_baggage`, `include_fx_fee`; check `freshness.is_stale`!).
- **Naver Flights local lookup (0 SerpApi calls)**: Use `search_naver_flights` (supports `windows=["YYYY-MM-DD~YYYY-MM-DD", ...]` to reuse 1 Chrome session for multiple windows) in `local_personal` mode to capture domestic Korean agency/card-discount round-trip fares from `flight.naver.com` (1h SQLite cache; post-cache `nonstop_only`, time & card-discount filtering). Never conflate card-discount prices with unconditional fares.
- **Airbnb cache-first**: Before opening Chrome, call `query_cached_airbnb` (0 Chrome / 0 API) to reuse verified rooms (bathroom/station/coords/reviews cached 14 days, prices 6h). `inspect_airbnb_listings` automatically skips Chrome for fresh cache hits and reports `price_changes`; pass `force_refresh=True` only when the user wants re-verification.
- **Rakuten Travel fallback (no JP API key / geo-blocked)**: Use `search_rakuten_global` (or `stayfinder rakuten-global`) in `local_personal` mode to collect KRW totals, private-bath labels, station walk, ratings, and coupons from `travel.rakuten.com/kor/ko-kr/` (0 SerpApi calls, 6h SQLite cache; pass `exclude_suburbs=True` and/or `area_include=[...]` on Tokyo searches to drop outer suburbs like Hachioji/Saitama before ranking).
- Check `get_price_history` (or `.venv/bin/stayfinder history`) to highlight any price drops compared to prior runs.

### Step 4: Web Search Cross-Verification (`search_web` / `WebSearch`)
For the top 3–5 finalists (especially `bathroom_status=unknown` candidates from Google Hotels list search), run web search in parallel to confirm:
1. **In-room private bathroom**: Unit bath / shower booth + toilet inside the room vs `大浴場のみ` or shared bath.
2. **Real guest reviews (KO/JA/EN)**: Cleanliness, soundproofing, room/luggage space, odors, elevator waits, and neighborhood atmosphere.
3. **Hidden fees & discounts**: Local municipal accommodation tax, luggage storage, and OTA promo tips.

For Japan hotel bathroom traps and tax brackets, read [verification_checklist.md](./references/verification_checklist.md).

### Step 5: Present Decision Table & Next Actions
Output a concise Korean summary with:
1. **적용된 검색 조건 요약** (자연어 프롬프트에서 추출한 평점·예산·권역·숙소유형·실시간 환율 명시)
2. **추천 날짜 구간** (공휴일·주말 회피 근거)
3. **최종 Top 3~5 비교표**:
   - **숙소 단독 요청 시**: 숙소명(영/일) · 평점 · 일정 · 실질 총액/1박(JPY·KRW, 직전 조회 대비 변동 `▼/▲`) · 플랫폼별 가격 비교 · 역 도보/400m 편의점·마트(Overpass) · 공항 접근성(`airport_access`) · 전용 욕실 확정 근거 & 후기 장단점 · 딥링크
   - **항공 + 숙소 통합 요청 시 (표준 컬럼)**:
     `일정(박수)` · `발권유형/결제조건(일반 vs 카드할인)` · `공항(NRT/HND)` · `항공가` · `공항 왕복교통·소요` · `수하물 기준` · `숙소 총액(1박)` · `실결제 총액(true_total_krw)` · `전용욕실 근거` · `링크`
4. **필수 하단 요약 3줄**:
   - **미검증 구간 커버리지**: `verified_roundtrip_windows / total_possible_windows` (+ `min_unverified_ow_krw`)
   - **데이터 신선도**: 조회 시각 / 경과 분 / 캐시 여부 (`is_stale=True` 시 재조회 안내)
   - **SerpApi 호출 수**: 이번 턴 실제 실행 횟수 + `force_refresh` 여부
5. **후속 옵션**: `outputs/` 리포트 저장, 특정 숙소 로그인 회원가 재확인, 또는 `/schedule` 기반 일일 가격 하락 알림 설정.
