"""Stage 3 tests for CLI commands, JSON/CSV/Markdown exporter, FastMCP tools, and Web API stub."""

import json
from pathlib import Path
from typer.testing import CliRunner

from interfaces.cli import app
from interfaces.mcp_server import (
    get_filtered_deeplinks,
    mcp,
    recommend_cheapest_dates,
    search_stays,
    verify_top_candidates_logged_in,
)
from interfaces.web_api_stub import WebStayServiceAdapter


runner = CliRunner()


def test_cli_search_mock_and_exports(tmp_path: Path) -> None:
    preset_path = Path(__file__).resolve().parents[1] / "presets" / "tokyo_2027_jan.yaml"
    md_out = tmp_path / "report.md"
    csv_out = tmp_path / "report.csv"
    json_out = tmp_path / "report.json"

    res_md = runner.invoke(
        app,
        [
            "search",
            "--preset",
            str(preset_path),
            "--mock",
            "--export",
            str(md_out),
        ],
        env={"COLUMNS": "160"},
    )
    assert res_md.exit_code == 0, res_md.stdout
    assert "Premier Hotel -CABIN-" in res_md.stdout
    assert md_out.exists()
    md_text = md_out.read_text(encoding="utf-8")
    assert "## 1. 날짜 구간별 최저가 비교" in md_text
    assert "Premier Hotel -CABIN- Shinjuku" in md_text

    res_csv = runner.invoke(
        app,
        ["search", "--preset", str(preset_path), "--mock", "--export", str(csv_out)],
    )
    assert res_csv.exit_code == 0
    assert csv_out.exists()
    assert "confirmed_private" in csv_out.read_text(encoding="utf-8")

    res_json = runner.invoke(
        app,
        ["search", "--preset", str(preset_path), "--mock", "--export", str(json_out)],
    )
    assert res_json.exit_code == 0
    parsed = json.loads(json_out.read_text(encoding="utf-8"))
    assert len(parsed["recommended_stays"]) > 0


def test_cli_dry_run_and_deeplinks() -> None:
    preset_path = Path(__file__).resolve().parents[1] / "presets" / "tokyo_2027_jan.yaml"
    res_dry = runner.invoke(
        app,
        ["search", "--preset", str(preset_path), "--dry-run"],
    )
    assert res_dry.exit_code == 0
    assert "예상 API 쿼터 소모량" in res_dry.stdout

    res_links = runner.invoke(
        app,
        ["deeplinks", "--city", "tokyo", "--checkin", "2027-01-04", "--nights", "4"],
    )
    assert res_links.exit_code == 0
    assert "airbnb" in res_links.stdout
    assert "Entire" in res_links.stdout or "집 전체" in res_links.stdout


async def test_mcp_server_four_tools_and_registration() -> None:
    tools = await mcp.list_tools()
    tool_names = {t.name for t in tools}
    assert {
        "search_stays",
        "recommend_cheapest_dates",
        "get_filtered_deeplinks",
        "verify_top_candidates_logged_in",
    }.issubset(tool_names)

    res_dates = await recommend_cheapest_dates(mock=True)
    assert len(res_dates["windows"]) == 6
    assert len(res_dates["recommended_windows"]) == 3

    res_links = await get_filtered_deeplinks(city="tokyo", checkin="2027-01-04", nights=4)
    assert len(res_links["deeplinks"]) == 6
    sumyca_links = [d for d in res_links["deeplinks"] if d["provider"] == "sumyca"]
    assert len(sumyca_links) == 1
    assert sumyca_links[0]["url"] == "https://stay.sumyca.com/"

    res_search = await search_stays(mock=True, max_results=5)
    assert res_search["recommended_count"] > 0
    assert len(res_search["top_stays"]) <= 5

    res_verify = await verify_top_candidates_logged_in(top_n=3, mock=True)
    assert res_verify["verified_count"] == 3


async def test_web_api_stub_enforces_public_api_mode() -> None:
    adapter = WebStayServiceAdapter()
    report = await adapter.search(
        {
            "date_window": {
                "range_start": "2027-01-04",
                "range_end": "2027-01-08",
                "nights": 4,
            },
            "mode": "local_personal",  # Must be downgraded to public_api by Web adapter!
            "mock": True,
        }
    )
    assert report.query.mode.value == "public_api"
    assert len(report.recommended_stays) > 0
