[한국어](README.md) | **English**

# Japan StayFinder (`stayfinder`)

[![Python 3.11+](https://img.shields.io/badge/python-3.11%2B-blue.svg)](https://www.python.org/)
[![License: PolyForm Noncommercial 1.0.0](https://img.shields.io/badge/license-PolyForm%20Noncommercial%201.0.0-orange.svg)](LICENSE)
[![MCP: 13 Tools](https://img.shields.io/badge/MCP-13%20tools%20(stdio)-purple.svg)](interfaces/mcp_server.py)
[![uv](https://img.shields.io/badge/package%20manager-uv-DE5FE9.svg)](https://docs.astral.sh/uv/)

A local MCP server and CLI tool for searching and comparing **Japan accommodations (hotels, business hotels, apartments, Airbnb) and round-trip flights (Google Flights)** together.  
It officially supports both **Claude Code** and **Antigravity (AGY)** via standard `stdio` MCP and bundled skills, ships with presets for Tokyo, Osaka, Kyoto, Fukuoka, and Sapporo, and cleanly separates the domain core (`core/`) from interfaces (`interfaces/`) for future FastAPI web deployment.

## Table of Contents

- [Key Features](#key-features)
- [Execution Modes](#execution-modes)
- [Quick Start](#quick-start)
- [Environment Variables](#environment-variables)
- [AI Agent Integration (Claude Code & Antigravity)](#ai-agent-integration-claude-code--antigravity)
- [MCP Tools (13 Total)](#mcp-tools-13-total)
- [CLI Usage](#cli-usage)
- [Project Structure](#project-structure)
- [Security & Compliance](#security--compliance)
- [License](#license)

---

## Key Features

### 1. Combined Stay + Flight Search & Window Optimization
- **Broad stay discovery**: Combines `SerpApi Google Hotels` (Booking.com, Agoda, Hotels.com) with the optional official `Rakuten Travel API` (when `RAKUTEN_APP_ID` is set). Uses `detail_top_n` to break down per-OTA pricing via `property_token`.
- **Combined trip window comparison (`compare_trip_windows`)**: Ranks every N-night sliding window in a date range by **[round-trip flight + N-night stay + airport round-trip transit = `true_total_krw`]**.
- **Hybrid ticketing comparison (`O(M+N)`)**: Uses a split one-way matrix (`type=2`) as the base and optionally merges `Google Flights` round-trip (`deep_search`, `verify_roundtrip_top_k`, `verify_all_roundtrip`) and `Naver Flight` (`include_naver`, unconditional vs. card-discount split) fares into one unified ranking.
- **Zero-API airport transit & checked-baggage normalization**: Adds round-trip transit fares/times (`express`/`budget`, open-jaw support, coordinate-based hub matching) across 7 major Japan airports (`NRT`/`HND`/`KIX`/`FUK`/`CTS`/`OKA`/`NGO`) plus 0kg vs. 15kg checked-baggage add-on estimates to compute `effective_total_krw`.
- **Zero-API deeplinks**: Instantly builds filtered deeplinks for flight platforms (Google Flights, Naver Flight, Skyscanner, Trip.com, plus ZIPAIR direct for Tokyo `NRT`) and 6 stay platforms (Booking.com, Agoda, Hotels.com, Airbnb, Rakuten, Sumyca Stay).

### 2. Token & Quota Saving Cache Layers
- **SQLite response cache (6h stays / 1h flights TTL)**: Deduplicates requests by SHA-256 parameter hash and estimates quota usage via `--dry-run` (paid MCP tools default to `dry_run=True`).
- **Flight freshness detection & matrix reuse**: `query_flight_matrix` reports `freshness.is_stale` (older than 1h), and `compare_trip_windows` only auto-reuses fresh matrix snapshots (including round-trip/Naver fares).
- **Airbnb split static/price JSON cache**: Stores static listing metadata (bathroom status, station walk, host, review summary) for **14 days** and price snapshots for **6 hours**, avoiding repeated Chrome launches and token bloat.
- **Price history & FX cache**: Includes SQLite price-drop tracking (`history`), Japan holiday peak scoring, and cached live FX rates (24h TTL).

### 3. Japan-Specific Filtering & Verification
- **3-tier private bathroom classification (`confirmed_private` | `unknown` | `shared_excluded`)**: Excludes dormitories, capsules, guesthouses, and shared bathrooms by default while avoiding false positives on regular hotels with `CABIN` in their name or both `大浴場` (public bath) and `ユニットバス` (in-room bathroom).
- **Global Rakuten Travel adapter (0 SerpApi calls)**: Works around official JP API region locks by reading KRW totals, private-bath tags, station walk times, ratings, and coupons from `travel.rakuten.com/kor/ko-kr/` (6h SQLite cache).
- **Station & convenience store proximity (400m)**: Combines platform walk-time parsing with the free **OpenStreetMap Overpass API** (~11m grid quantization + 30-day SQLite cache).

---

## Execution Modes

| Aspect | `public_api` (default) | `local_personal` (personal local) |
|---|---|---|
| **Stage 1 APIs** | SerpApi (Google Hotels/Flights), optional Rakuten JP API | Same |
| **Local Chrome profile** | Never accessed | Uses `./.browser_profile/<provider>` (`0700`) |
| **Additional features** | Filtered deeplinks, cache & price history | Airbnb listing/detail inspection, global Rakuten Travel search, Top-N OTA member-price checks |
| **Recommended for** | Demos, shared environments, multi-user web adapter ([web_api_stub.py](interfaces/web_api_stub.py)) | Personal local price verification |

---

## Quick Start

Install [uv](https://docs.astral.sh/uv/), then run (macOS / Linux / Windows):

```bash
# 1. Clone and install dependencies
git clone https://github.com/jhch1113/travel_japan.git
cd travel_japan
uv sync --extra dev

# 2. (Optional) Install Chromium for local_personal browser tools
uv run playwright install chromium

# 3. Copy the env template and add your SERPAPI_API_KEY
cp .env.example .env

# 4. Verify the full pipeline without any API key (--mock mode)
uv run stayfinder search --preset presets/tokyo_2027_jan.yaml --mock
uv run stayfinder trip --city tokyo --origin ICN --start-date 2027-01-04 --end-date 2027-01-12 -n 6 --mock

# 5. Run the test suite
uv run pytest -q
```

---

## Environment Variables

Copy [`.env.example`](.env.example) to `.env` and fill in only what you need.

| Variable | Required | Default | Description |
|---|---|---|---|
| `STAYFINDER_MODE` | No | `public_api` | `public_api` or `local_personal` |
| `SERPAPI_API_KEY` | For live queries | *(empty)* | API key for Google Hotels & Google Flights |
| `RAKUTEN_APP_ID` | No | *(empty)* | Official Rakuten Travel API App ID (auto-skipped if unset) |
| `RAKUTEN_ACCESS_KEY` | No | *(empty)* | Newer Rakuten Developers OpenAPI access key |
| `RAKUTEN_AFFILIATE_ID` | No | *(empty)* | Rakuten affiliate ID |
| `STAYFINDER_JPY_TO_KRW_RATE` | No | `8.31` | Offline/`--mock` fallback FX rate (1 JPY → KRW; live queries auto-fetch real-time rate) |
| `STAYFINDER_CACHE_DB_PATH` | No | `.cache/stayfinder_cache.sqlite` | SQLite cache database path |
| `STAYFINDER_CACHE_TTL_SECONDS` | No | `21600` | Search/stay cache TTL in seconds (default 6h) |
| `STAYFINDER_FLIGHT_CACHE_TTL_SECONDS` | No | `3600` | Flight cache TTL in seconds (default 1h) |
| `STAYFINDER_OVERPASS_TTL_SECONDS` | No | `2592000` | Overpass spatial cache TTL in seconds (default 30d) |
| `STAYFINDER_BROWSER_PROFILE_DIR` | No | `.browser_profile` | Dedicated Chrome profile directory for `local_personal` |

---

## AI Agent Integration (Claude Code & Antigravity)

### A. Claude Code (Auto-discovered)
The repo root already includes [`.mcp.json`](.mcp.json), [`CLAUDE.md`](CLAUDE.md), and [`.claude/skills/japan-stay-planner/SKILL.md`](.claude/skills/japan-stay-planner/SKILL.md).

1. Complete the Quick Start steps (`uv sync --extra dev`, `.env`).
2. Run `claude` in the project directory and approve the `japan-stayfinder` server from `.mcp.json` to enable all **13 MCP tools** and the skill.
3. To register globally:
   ```bash
   claude mcp add --transport stdio japan-stayfinder -- uv run --directory /path/to/repo stayfinder-mcp
   ```

### B. Antigravity (AGY)
[`.agents/skills/japan-stay-planner/SKILL.md`](.agents/skills/japan-stay-planner/SKILL.md) is picked up automatically.  
Add the server to your global MCP config (`~/.gemini/config/mcp_config.json`) and restart AGY:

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
> **Tip:** To point directly at the virtualenv Python instead of `uv`, use `"command": "/path/to/repo/.venv/bin/python"`, `"args": ["-m", "interfaces.mcp_server"]`, and `"cwd": "/path/to/repo"`.

---

## MCP Tools (13 Total)

| Tool | Cost / Mode | Description |
|---|---|---|
| `search_stays` | SerpApi (cached, `dry_run`) | Search lowest-price stays by preset or filters (rating, budget, area, exclude dorms; supports `detail_top_n`) |
| `recommend_cheapest_dates` | 0 calls (Rakuten optional) | Score sliding date windows using Japan holidays and optional Rakuten pricing |
| `get_filtered_deeplinks` | 0 calls | Generate filtered search deeplinks across 6 stay platforms (Booking, Agoda, Hotels, Airbnb, Rakuten, Sumyca Stay) |
| `get_price_history` | 0 calls (local) | Query SQLite price history and price drops vs. previous snapshots |
| `search_flights` | SerpApi (`dry_run=True` default) | Round-trip `Google Flights` lowest prices + 4 flight deeplinks (supports `outbound_times`/`return_times`) |
| `build_flight_matrix` | SerpApi (`dry_run=True` default) | Hybrid matrix combining split one-way legs (`type=2`) with optional Google round-trip (`deep_search`, `verify_roundtrip_top_k`, `verify_all_roundtrip`) & Naver (`include_naver`) verification |
| `query_flight_matrix` | 0 calls (local) | Filter saved matrix JSON across ticketing types (`oneway_split_*`, `google_roundtrip`, `naver_roundtrip`), payment condition, airport transit, baggage, and `freshness` |
| `search_naver_flights` | 0 SerpApi / `local_personal` | Search `flight.naver.com` round-trip fares locally (unconditional vs. card-discount split, 1h SQLite cache, `windows` multi-window batch support) |
| `compare_trip_windows` | SerpApi (`dry_run=True` default) | Compare **[round-trip flight + N-night stay + airport transit = `true_total_krw`]** across windows (reuses fresh flight matrices) |
| `inspect_airbnb_listings` | Chrome / `local_personal` | Open Airbnb listing pages in Chrome for bath status, walk time, host, reviews, and totals (14d static / 6h price cache) |
| `query_cached_airbnb` | 0 calls (local) | Query locally cached Airbnb metadata + price snapshots by dates, budget, rating, area, or price drops |
| `search_rakuten_global` | 0 SerpApi / `local_personal` | Search `travel.rakuten.com/kor/ko-kr/` for KRW totals, private bath, station walk, and ratings (MCP args: `exclude_suburbs`, `area_include`, `verbose`) |
| `verify_top_candidates_logged_in` | Chrome / `local_personal` | Re-check top N OTA candidates in your logged-in Chrome session for member pricing |

---

## CLI Usage

```bash
# 1. Preview expected SerpApi quota and cache hits before searching stays
uv run stayfinder search --preset presets/tokyo_2027_jan.yaml --dry-run

# 2. Compare [flight + stay] total cost across sliding windows
uv run stayfinder trip --city tokyo --origin ICN --start-date 2027-01-04 --end-date 2027-01-12 -n 6 --max-per-night-krw 60000 --dry-run

# 3. Search round-trip flights + 4 platform deeplinks with time-window filters
uv run stayfinder flights --city tokyo --origin ICN,GMP --start-date 2027-01-03 --end-date 2027-01-11 -n 5 --outbound-times 5,11 --return-times 12,23 --dry-run

# 4. Build a hybrid flight matrix (O(M+N)) with transit & baggage normalization
uv run stayfinder flight-matrix --city tokyo --origin ICN,GMP --start-date 2027-01-03 --end-date 2027-01-11 --min-nights 5 --outbound-times 5,11 --return-times 12,23 --verify-roundtrip-top-k 3 --include-naver --target-area shinjuku --checked-baggage --dry-run
uv run stayfinder flight-query --min-nights 6 --max-total-krw 450000

# 4-1. [local_personal · 0 SerpApi] Search Naver Flight round-trip fares directly
uv run stayfinder naver-flights --city tokyo --origin ICN,GMP --outbound-date 2027-01-03 --return-date 2027-01-09 --outbound-times 5,11 --return-times 12,23

# 5. Generate filtered deeplinks for 5 stay platforms (zero API calls)
uv run stayfinder deeplinks --city tokyo --checkin 2027-01-04 --nights 6 --adults 1

# 6. [local_personal] Prepare Chrome login profile & inspect an Airbnb listing
uv run stayfinder auth login --provider airbnb
uv run stayfinder auth status
uv run stayfinder inspect-airbnb 974945404048276691 --checkin 2027-01-04 --checkout 2027-01-10

# 7. [0 Chrome / 0 API] Query the local Airbnb JSON cache
uv run stayfinder airbnb-cache --nights 5 --max-per-night-krw 60000 --confirmed-private

# 8. [local_personal · 0 SerpApi] Search global Rakuten Travel
uv run stayfinder rakuten-global --city tokyo --checkin 2027-01-03 --checkout 2027-01-08 --adults 1 --min-rating 7.0 --max-per-night-krw 60000 --max-pages 5 --confirmed-only
```

---

## Project Structure

```text
.
├── pyproject.toml                       # Package metadata, deps & entrypoints (stayfinder, stayfinder-mcp)
├── .mcp.json                            # Shared MCP config for Claude Code (no absolute paths)
├── CLAUDE.md                            # Project rules & workflow guide for Claude Code
├── .agents/skills/japan-stay-planner/   # Antigravity (AGY) skill
├── .claude/skills/japan-stay-planner/   # Claude Code skill
├── .env.example                         # Environment variable template (no real secrets)
├── presets/                             # tokyo, osaka, kyoto, fukuoka, sapporo YAML presets
├── core/                                # Interface-free domain & provider layer
│   ├── cache/                           # sqlite_cache.py, airbnb_cache.py (14d static / 6h price)
│   ├── models/                          # query, offer, result, airbnb_detail, flight (Pydantic v2)
│   ├── pricing/                         # currency.py, fx_rate.py, tax_estimator.py, airport_transit.py, baggage.py
│   ├── providers/                       # serpapi_hotels, serpapi_flights, rakuten, rakuten_global_browser,
│   │                                    # naver_flights_browser, airbnb_browser, ota_verifier, deeplinks
│   ├── services/                        # search_service.py, trip_service.py, flight_matrix_service.py
│   └── ...                              # calendar, classifiers, enrichers, pricing, browser, pipeline
├── interfaces/
│   ├── cli.py                           # Typer + Rich CLI
│   ├── mcp_server.py                    # stdio MCP server (13 tools)
│   └── web_api_stub.py                  # Async adapter & FastAPI factory stub for future web use
└── tests/                               # Unit, integration, boundary & security pytest suite
```

---

## Security & Compliance

- **No secrets in Git**: `.env`, API keys, cookies, `.browser_profile/`, `.cache/`, and `outputs/` are excluded via [`.gitignore`](.gitignore) and never logged or placed in cache keys.
- **Isolated browser profiles**: `./.browser_profile/<provider>` is created locally with owner-only permissions (`0700`) and is never committed.
- **No CAPTCHA / challenge bypass**: If a CAPTCHA, Turnstile, or identity check appears, execution pauses immediately instead of attempting to bypass it.
- **Mode isolation**: `public_api` mode (default) never touches local browser profiles, and the multi-user web adapter ([interfaces/web_api_stub.py](interfaces/web_api_stub.py)) enforces `public_api`.
- **Non-affiliation & disclaimer**: This is an unofficial personal tool and is not affiliated with or endorsed by Google, Naver, Airbnb, Rakuten, Booking.com, Agoda, Hotels.com, Skyscanner, Trip.com, or ZIPAIR. Users who enable `local_personal` browser mode are solely responsible for complying with each platform's Terms of Service; bulk scraping, data redistribution, and commercial use are prohibited.

---

## License

This project is licensed under the [PolyForm Noncommercial License 1.0.0](LICENSE). (Copyright (c) 2026 jhch — Noncommercial use only; commercial use is prohibited.)
