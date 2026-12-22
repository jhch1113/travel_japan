"""Stage 4 tests for Chrome profile security, CAPTCHA immediate pause guard, Airbnb parser, and OTA verifier."""

import json
import stat
from datetime import date
from pathlib import Path

import pytest
from typer.testing import CliRunner

from core.browser.challenge_guard import (
    ChallengeDetectedError,
    guard_page_against_challenge,
    inspect_snapshot_for_challenge,
)
from core.browser.profile_manager import (
    BrowserProfileManager,
    assert_personal_mode_allowed,
)
from core.config import AppSettings
from core.models.offer import BathroomStatus, LocationPrecision, LoginContext
from core.models.query import (
    DateStay,
    DateWindowSpec,
    ExecutionMode,
    SearchQuery,
)
from core.providers.airbnb_browser import (
    AirbnbBrowserProvider,
    extract_airbnb_listings_from_html,
)
from core.providers.ota_verifier import extract_ota_logged_in_total_jpy
from interfaces.cli import app


class _DummyChallengedPage:
    """Fake Playwright page proving challenge guard NEVER calls click/fill/evaluate to bypass."""

    def __init__(self, url: str, title: str, html: str) -> None:
        self.url = url
        self._title = title
        self._html = html
        self.interacted = False

    async def title(self) -> str:
        return self._title

    async def content(self) -> str:
        return self._html

    async def click(self, *args: object, **kwargs: object) -> None:
        self.interacted = True
        raise AssertionError("Challenge guard must NEVER attempt to click!")


def test_profile_manager_permissions_and_mode_gate(tmp_path: Path) -> None:
    with pytest.raises(PermissionError):
        assert_personal_mode_allowed(ExecutionMode.PUBLIC_API)

    assert_personal_mode_allowed(ExecutionMode.LOCAL_PERSONAL)

    mgr = BrowserProfileManager(tmp_path / ".browser_profile")
    p_dir = mgr.ensure_secure_profile_dir("airbnb")
    mode_bits = stat.S_IMODE(p_dir.stat().st_mode)
    assert mode_bits == 0o700

    assert mgr.is_profile_initialized("airbnb") is False
    (p_dir / ".stayfinder_meta.json").write_text(
        json.dumps({"provider": "airbnb", "last_login_at": "2026-12-19T10:00:00Z"}),
        encoding="utf-8",
    )
    assert mgr.is_profile_initialized("airbnb") is True

    statuses = mgr.list_profile_statuses()
    airbnb_st = next(s for s in statuses if s["provider"] == "airbnb")
    assert airbnb_st["initialized"] is True
    assert mgr.clear_profile("airbnb") is True
    assert mgr.is_profile_initialized("airbnb") is False


async def test_challenge_guard_detects_and_halts_without_interaction() -> None:
    # 1. Cloudflare Turnstile
    cf = inspect_snapshot_for_challenge(
        url="https://www.agoda.com/hotel",
        title="Just a moment...",
        html='<div id="cf-turnstile"></div>',
    )
    assert cf.challenged is True

    # 2. PerimeterX / Press & Hold
    px = inspect_snapshot_for_challenge(
        url="https://www.airbnb.com/s/Tokyo/homes",
        title="Pardon Our Interruption",
        html='<div id="px-captcha">Press &amp; Hold to confirm you are human</div>',
    )
    assert px.challenged is True

    # 3. Korean human verification prompt on live fake Page
    fake_page = _DummyChallengedPage(
        url="https://www.booking.com/hotel/jp/sample.html",
        title="보안 확인",
        html="<html><body><h1>사람인지 확인해 주세요</h1></body></html>",
    )
    with pytest.raises(ChallengeDetectedError) as exc_info:
        await guard_page_against_challenge(
            fake_page,
            provider="booking",
            allow_interactive_cli_prompt=False,
        )
    assert "booking" in str(exc_info.value)
    assert fake_page.interacted is False

    # 4. Normal hotel page passes cleanly
    clean = inspect_snapshot_for_challenge(
        url="https://www.booking.com/hotel/jp/premier-cabin-shinjuku.html",
        title="Premier Hotel -CABIN- Shinjuku, Tokyo",
        html="<html><body><span data-testid='price-and-discounted-price'>¥36,400</span></body></html>",
    )
    assert clean.challenged is False


async def test_airbnb_deferred_state_parser_and_approximate_precision(tmp_path: Path) -> None:
    deferred_json = {
        "niobeMinimalClientData": [
            [
                "SearchQuery",
                {
                    "presentation": {
                        "staysSearch": {
                            "results": {
                                "searchResults": [
                                    {
                                        "listing": {
                                            "id": "99887766",
                                            "name": "Shinjuku Sunny Entire Studio",
                                            "neighborhood": "Shinjuku",
                                            "avgRatingLocalized": "4.92 (118)",
                                            "bathroomLabel": "1 private bath",
                                            "coordinate": {
                                                "latitude": 35.6912,
                                                "longitude": 139.7045,
                                            },
                                        },
                                        "pricingQuote": {
                                            "structuredStayDisplayPrice": {
                                                "primaryLine": {"price": "¥8,200"},
                                                "secondaryLine": {"price": "¥37,300 total"},
                                            }
                                        },
                                    },
                                    {
                                        "listing": {
                                            "id": "11223344",
                                            "name": "Budget Room with Shared Bath",
                                            "bathroomLabel": "Shared bathroom",
                                            "coordinate": {
                                                "latitude": 35.6900,
                                                "longitude": 139.7000,
                                            },
                                        },
                                        "pricingQuote": {
                                            "structuredStayDisplayPrice": {
                                                "secondaryLine": {"price": "¥21,000 total"}
                                            }
                                        },
                                    },
                                ]
                            }
                        }
                    }
                },
            ]
        ]
    }
    html = f'<html><body><script id="data-deferred-state-0" type="application/json">{json.dumps(deferred_json)}</script></body></html>'

    extracted = extract_airbnb_listings_from_html(html, nights=4)
    assert len(extracted) == 2
    assert extracted[0]["total_price_jpy"] == 37300

    settings = AppSettings(
        browser_profile_dir=tmp_path / ".profiles",
        STAYFINDER_CACHE_DB_PATH=tmp_path / "cache.sqlite",
    )
    provider = AirbnbBrowserProvider(settings)
    stay = DateStay(checkin=date(2027, 1, 4), checkout=date(2027, 1, 8), nights=4)

    # Public API mode MUST return empty without launching Chrome
    q_pub = SearchQuery(
        date_window=DateWindowSpec(
            range_start=date(2027, 1, 4), range_end=date(2027, 1, 8), nights=4
        ),
        mode=ExecutionMode.PUBLIC_API,
    )
    assert await provider.search(q_pub, stay) == []

    # Normalize extracted records
    offers_valid = provider.normalize(extracted[0], q_pub, stay)
    assert len(offers_valid) == 1
    assert offers_valid[0].location_precision == LocationPrecision.APPROXIMATE
    assert offers_valid[0].login_context == LoginContext.PERSONAL_BROWSER_SEARCH
    assert offers_valid[0].bathroom_status == BathroomStatus.CONFIRMED_PRIVATE

    # Listing with "Shared bathroom" in bathroomLabel MUST still be classified SHARED_EXCLUDED!
    offers_shared = provider.normalize(extracted[1], q_pub, stay)
    assert offers_shared[0].bathroom_status == BathroomStatus.SHARED_EXCLUDED


def test_ota_logged_in_price_extractor() -> None:
    booking_html = '<span data-testid="price-and-discounted-price">¥35,800</span>'
    assert (
        extract_ota_logged_in_total_jpy(
            "booking", booking_html, nights=4, reference_public_total_jpy=39800
        )
        == 35800
    )

    # Agoda often displays nightly member rate on navbar (e.g. ¥8,500/night for 4 nights = ¥34,000 vs ¥38,800 public total)
    agoda_html = '<span data-selenium="HotelNavBar-price">¥8,500</span>'
    assert (
        extract_ota_logged_in_total_jpy(
            "agoda", agoda_html, nights=4, reference_public_total_jpy=38800
        )
        == 34000
    )

    hotels_html = '<div data-stid="price-summary-total">Total ¥36,200</div>'
    assert (
        extract_ota_logged_in_total_jpy(
            "hotels", hotels_html, nights=4, reference_public_total_jpy=40000
        )
        == 36200
    )


def test_cli_auth_status_command() -> None:
    runner = CliRunner()
    res = runner.invoke(app, ["auth", "status"])
    assert res.exit_code == 0
    assert "airbnb" in res.stdout
    assert "booking" in res.stdout
