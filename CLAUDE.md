# CLAUDE.md — Japan StayFinder (`stayfinder`)

This repository provides a Japan hotel, apartment, Airbnb, and round-trip flight comparison CLI & MCP server (`japan-stayfinder`) compatible with both **Claude Code** and **Antigravity (AGY)**.

## Quick Commands

- Install dependencies: `uv sync --extra dev`
- Run test suite: `uv run pytest -q`
- Run MCP server (stdio): `uv run stayfinder-mcp`
- Run CLI help: `uv run stayfinder --help`
- Zero-quota mock verification:
  - `uv run stayfinder search --preset presets/tokyo_2027_jan.yaml --mock`
  - `uv run stayfinder trip --city tokyo --origin ICN --start-date 2027-01-04 --end-date 2027-01-12 -n 6 --mock`

## Architecture Rules

- `core/` MUST have **zero imports** from `interfaces/`, `typer`, `rich`, `mcp`, `fastapi`, or `uvicorn` (enforced by `tests/test_architecture_boundaries.py`).
- All external API calls (`SerpApi` Google Hotels / Google Flights, Rakuten Travel, Overpass OSM, FX rate) use deterministic SHA-256 SQLite caching with sensitive keys stripped (`core/cache/sqlite_cache.py`).

## Mandatory Safety & Usage Policies

1. **Dry-run before paid API calls**: Always run `dry_run=True` (or `--dry-run`) on `search_stays`, `search_flights`, `build_flight_matrix`, and `compare_trip_windows`, report the planned SerpApi call count & cache hits to the user, and wait for approval before making live paid calls. For repeated multi-night flight filtering, prefer `build_flight_matrix` (one-way JSON cache) + `query_flight_matrix` (0 API calls). For Airbnb, call `query_cached_airbnb` (0 Chrome launches) before `inspect_airbnb_listings`; the latter reuses `.cache/airbnb/room_metadata.json` (14-day static TTL) and `price_snapshots.json` (6h price TTL) automatically. When `RAKUTEN_APP_ID` is unset or geo-blocked, use `search_rakuten_global` / `stayfinder rakuten-global` (`local_personal`, 0 SerpApi calls, 6h SQLite cache; pass `exclude_suburbs=True` or `area_include` for central Tokyo filtering).
2. **Never expose secrets**: Never print `.env`, API keys, cookies, or browser session files.
3. **Never bypass anti-bot/CAPTCHA gates**: In `local_personal` mode, if `paused_challenge` occurs on Airbnb or any OTA, stop immediately and ask the user to handle it manually or skip that source.
4. **Default accommodation filter**: Exclude dormitories, capsules, hostels, and guesthouses (`exclude_guesthouses=True`, `private_room_only=True`, `private_bathroom_only=True`) while keeping hotels, business hotels, mansions, apart-hotels, and entire-home Airbnbs unless the user requests otherwise.
5. **Skill workflow**: Follow `.claude/skills/japan-stay-planner/SKILL.md` for end-to-end trip & stay planning.
