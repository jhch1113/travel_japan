"""Stage 2 Top-N OTA logged-in member price verifier (`local_personal` mode only).

Opens Top-N Stage 1 candidate links in the user's saved Chrome profile (`booking`, `agoda`, `hotels`)
to check Genius / VIP / Google-SSO / One Key member discounts, while strictly respecting
anti-bot / CAPTCHA pause guardrails.
"""

from __future__ import annotations

import re

from core.browser.challenge_guard import (
    ChallengeDetectedError,
    guard_page_against_challenge,
)
from core.browser.profile_manager import (
    BrowserProfileManager,
    assert_personal_mode_allowed,
)
from core.config import AppSettings
from core.models.offer import LoginContext, PlatformOffer
from core.models.query import ExecutionMode, PlatformId, SearchQuery
from core.models.result import MergedStay, ProviderExecutionStatus
from core.pricing.currency import build_price_breakdown


SUPPORTED_OTA_PROFILE_KEYS: dict[PlatformId, str] = {
    PlatformId.BOOKING: "booking",
    PlatformId.AGODA: "agoda",
    PlatformId.HOTELS: "hotels",
}

# Targeted DOM/JSON member price patterns per OTA: (currency_hint, regex)
_OTA_PRICE_PATTERNS: dict[str, list[tuple[str, re.Pattern[str]]]] = {
    "booking": [
        (
            "JPY",
            re.compile(
                r'data-testid=["\']price-and-discounted-price["\'][^>]*>[^<¥￥₩￦]*[¥￥]\s*([0-9][0-9,]*)',
                re.IGNORECASE,
            ),
        ),
        (
            "KRW",
            re.compile(
                r'data-testid=["\']price-and-discounted-price["\'][^>]*>[^<¥￥₩￦]*(?:[₩￦]|KRW)\s*([0-9][0-9,]*)',
                re.IGNORECASE,
            ),
        ),
        (
            "JPY",
            re.compile(
                r'bui-price-display__value[^>]*>[^<¥￥₩￦]*[¥￥]\s*([0-9][0-9,]*)',
                re.IGNORECASE,
            ),
        ),
        (
            "KRW",
            re.compile(
                r'bui-price-display__value[^>]*>[^<¥￥₩￦]*(?:[₩￦]|KRW)\s*([0-9][0-9,]*)',
                re.IGNORECASE,
            ),
        ),
    ],
    "agoda": [
        (
            "JPY",
            re.compile(
                r'data-selenium=["\']HotelNavBar-price["\'][^>]*>[^<¥￥₩￦]*[¥￥]\s*([0-9][0-9,]*)',
                re.IGNORECASE,
            ),
        ),
        (
            "KRW",
            re.compile(
                r'data-selenium=["\']HotelNavBar-price["\'][^>]*>[^<¥￥₩￦]*(?:[₩￦]|KRW)\s*([0-9][0-9,]*)',
                re.IGNORECASE,
            ),
        ),
        (
            "JPY",
            re.compile(
                r'"totalPriceInclusive"\s*:\s*([0-9]+(?:\.[0-9]+)?)',
                re.IGNORECASE,
            ),
        ),
        (
            "JPY",
            re.compile(
                r'PropertyCardPrice[^>]*>[^<¥￥₩￦]*[¥￥]\s*([0-9][0-9,]*)',
                re.IGNORECASE,
            ),
        ),
        (
            "KRW",
            re.compile(
                r'PropertyCardPrice[^>]*>[^<¥￥₩￦]*(?:[₩￦]|KRW)\s*([0-9][0-9,]*)',
                re.IGNORECASE,
            ),
        ),
    ],
    "hotels": [
        (
            "JPY",
            re.compile(
                r'data-stid=["\']price-summary-total["\'][^>]*>[^<¥￥₩￦]*[¥￥]\s*([0-9][0-9,]*)',
                re.IGNORECASE,
            ),
        ),
        (
            "KRW",
            re.compile(
                r'data-stid=["\']price-summary-total["\'][^>]*>[^<¥￥₩￦]*(?:[₩￦]|KRW)\s*([0-9][0-9,]*)',
                re.IGNORECASE,
            ),
        ),
        (
            "JPY",
            re.compile(
                r"(?:total|合計|총액)[^¥￥₩￦<]{0,24}[¥￥]\s*([0-9][0-9,]*)",
                re.IGNORECASE,
            ),
        ),
        (
            "KRW",
            re.compile(
                r"(?:total|총액|총\s*요금)[^¥￥₩￦<]{0,24}(?:[₩￦]|KRW)\s*([0-9][0-9,]*)",
                re.IGNORECASE,
            ),
        ),
    ],
}


def extract_ota_logged_in_total_jpy(
    provider_key: str,
    html: str,
    *,
    nights: int,
    reference_public_total_jpy: int,
    jpy_to_krw_rate: float = 8.31,
) -> int | None:
    """Extract logged-in total price (normalized to JPY) from OTA detail HTML with sanity bounds."""
    patterns = _OTA_PRICE_PATTERNS.get(provider_key, [])
    candidates: list[int] = []

    for currency_hint, pat in patterns:
        pat_is_total = (
            "total" in pat.pattern.lower()
            or "총액" in pat.pattern
            or "총\\s*요금" in pat.pattern
            or "合計" in pat.pattern
        )
        for raw_val in pat.findall(html):
            raw_num = float(str(raw_val).replace(",", ""))
            if raw_num <= 0:
                continue
            val = (
                int(round(raw_num / jpy_to_krw_rate))
                if currency_hint == "KRW"
                else int(round(raw_num))
            )
            if val <= 0:
                continue
            # Detect if OTA displayed per-night price instead of multi-night total.
            # Guard 2-night stays where a legitimate 50%-off total equals 1/2 of reference!
            if (
                reference_public_total_jpy > 0
                and not pat_is_total
                and (
                    (nights >= 3 and 0.60 <= (val * nights) / reference_public_total_jpy <= 1.15)
                    or (
                        nights == 2
                        and provider_key == "agoda"
                        and 0.80 <= (val * nights) / reference_public_total_jpy <= 1.15
                    )
                )
            ):
                val = val * nights

            # Sanity bound: member price should be within 35%..125% of Stage 1 public total
            if (
                reference_public_total_jpy <= 0
                or 0.35 * reference_public_total_jpy <= val <= 1.25 * reference_public_total_jpy
            ):
                candidates.append(val)

    return min(candidates) if candidates else None


class OtaLoginVerifier:
    """Verifies member prices on Top-N candidates reusing one Chrome session per OTA provider."""

    def __init__(
        self,
        settings: AppSettings,
        profile_manager: BrowserProfileManager | None = None,
        allow_interactive_cli_prompt: bool = True,
    ) -> None:
        self.settings = settings
        self.profile_manager = profile_manager or BrowserProfileManager(
            settings.browser_profile_dir
        )
        self.allow_interactive_cli_prompt = allow_interactive_cli_prompt

    async def verify_candidates(
        self,
        candidates: list[MergedStay],
        query: SearchQuery,
    ) -> tuple[list[MergedStay], list[ProviderExecutionStatus]]:
        if query.mode != ExecutionMode.LOCAL_PERSONAL or query.verify_top_n <= 0:
            return candidates, []

        assert_personal_mode_allowed(query.mode)

        target_slice = candidates[: query.verify_top_n]
        tail_slice = candidates[query.verify_top_n :]

        ready_profiles = {
            plat: p_key
            for plat, p_key in SUPPORTED_OTA_PROFILE_KEYS.items()
            if self.profile_manager.is_profile_initialized(p_key)
        }
        if not ready_profiles:
            return candidates, [
                ProviderExecutionStatus(
                    provider="ota_login_verifier",
                    status="skipped",
                    offers_count=0,
                    message="저장된 OTA 브라우저 프로필(booking/agoda/hotels)이 없습니다. `stayfinder auth login --provider <name>`으로 먼저 로그인해 주세요.",
                )
            ]

        # Group offer positions by provider so each OTA launches Chrome at most ONCE
        jobs_by_provider: dict[PlatformId, list[tuple[int, int, PlatformOffer]]] = {}
        for stay_idx, stay_item in enumerate(target_slice):
            for off_idx, off in enumerate(stay_item.offers):
                if off.provider in ready_profiles:
                    jobs_by_provider.setdefault(off.provider, []).append(
                        (stay_idx, off_idx, off)
                    )

        if not jobs_by_provider:
            return candidates, [
                ProviderExecutionStatus(
                    provider="ota_login_verifier",
                    status="skipped",
                    offers_count=0,
                    message="상위 후보에 로그인 검증 가능한 OTA(booking/agoda/hotels) 오퍼가 없습니다. `--detail-top N`으로 OTA별 가격을 분해한 뒤 재실행하세요.",
                )
            ]

        from playwright.async_api import async_playwright

        verified_count = 0
        statuses: list[ProviderExecutionStatus] = []
        updated_offers_map: dict[tuple[int, int], PlatformOffer] = {}

        async with async_playwright() as pw:
            for plat, jobs in jobs_by_provider.items():
                p_key = ready_profiles[plat]
                p_dir = self.profile_manager.ensure_secure_profile_dir(p_key)
                context = await pw.chromium.launch_persistent_context(
                    user_data_dir=str(p_dir),
                    channel="chrome",
                    headless=False,
                    viewport={"width": 1360, "height": 900},
                )
                try:
                    page = context.pages[0] if context.pages else await context.new_page()
                    for stay_idx, off_idx, off in jobs:
                        try:
                            await page.goto(
                                off.deeplink_url,
                                wait_until="domcontentloaded",
                                timeout=40000,
                            )
                            await page.wait_for_timeout(2000)
                            await guard_page_against_challenge(
                                page,
                                provider=p_key,
                                allow_interactive_cli_prompt=self.allow_interactive_cli_prompt,
                            )
                            html = await page.content()

                            logged_in_jpy = extract_ota_logged_in_total_jpy(
                                p_key,
                                html,
                                nights=off.nights,
                                reference_public_total_jpy=off.price.total_price_jpy,
                                jpy_to_krw_rate=query.jpy_to_krw_rate,
                            )
                            if logged_in_jpy is not None:
                                verified_count += 1
                                new_price = build_price_breakdown(
                                    total_price_jpy=logged_in_jpy,
                                    nights=off.nights,
                                    adults=query.room.adults,
                                    city=query.location.city,
                                    jpy_to_krw_rate=query.jpy_to_krw_rate,
                                    taxes_and_fees_included=off.price.taxes_and_fees_included,
                                    original_public_total_jpy=off.price.total_price_jpy,
                                )
                                updated_offers_map[(stay_idx, off_idx)] = off.model_copy(
                                    update={
                                        "price": new_price,
                                        "login_context": LoginContext.PERSONAL_BROWSER_VERIFIED,
                                    }
                                )
                        except ChallengeDetectedError as ch_err:
                            statuses.append(
                                ProviderExecutionStatus(
                                    provider=f"ota_verifier:{p_key}",
                                    status="paused_challenge",
                                    offers_count=0,
                                    message=str(ch_err),
                                )
                            )
                            # Immediately stop verifying this provider on challenge detection
                            break
                        except Exception as exc:  # noqa: BLE001
                            statuses.append(
                                ProviderExecutionStatus(
                                    provider=f"ota_verifier:{p_key}",
                                    status="error",
                                    offers_count=0,
                                    message=str(exc),
                                )
                            )
                finally:
                    await context.close()

        updated_top: list[MergedStay] = []
        for stay_idx, stay_item in enumerate(target_slice):
            new_offers = [
                updated_offers_map.get((stay_idx, off_idx), off)
                for off_idx, off in enumerate(stay_item.offers)
            ]
            sorted_offers = sorted(new_offers, key=lambda o: o.price.total_price_jpy)
            best = sorted_offers[0]
            worst = sorted_offers[-1]
            updated_top.append(
                stay_item.model_copy(
                    update={
                        "offers": sorted_offers,
                        "best_provider": best.provider,
                        "best_total_jpy": best.price.total_price_jpy,
                        "best_total_krw": best.price.total_price_krw,
                        "best_per_night_jpy": best.price.per_night_jpy,
                        "best_per_night_krw": best.price.per_night_krw,
                        "best_deeplink_url": best.deeplink_url,
                        "max_platform_spread_jpy": max(
                            0,
                            worst.price.total_price_jpy - best.price.total_price_jpy,
                        ),
                    }
                )
            )

        statuses.append(
            ProviderExecutionStatus(
                provider="ota_login_verifier",
                status="ok",
                offers_count=verified_count,
                message=f"상위 {len(target_slice)}개 후보 중 {verified_count}개 오퍼 로그인 회원가 확인 완료",
            )
        )
        return updated_top + tail_slice, statuses
