"""Currency conversion and transparent PriceBreakdown builder."""

from __future__ import annotations

import math

from core.models.offer import PriceBreakdown
from core.pricing.tax_estimator import estimate_onsite_accommodation_tax_jpy


def jpy_to_krw(amount_jpy: int, rate: float) -> int:
    """Convert JPY integer amount to rounded KRW integer."""
    return int(round(amount_jpy * rate))


def normalize_to_total_jpy(
    raw_amount: float,
    *,
    currency: str = "JPY",
    jpy_to_krw_rate: float = 9.35,
    usd_to_jpy_rate: float = 152.0,
    is_per_night: bool = False,
    is_per_person: bool = False,
    nights: int = 1,
    adults: int = 1,
) -> int:
    """Normalize provider raw rate into full-stay room total in JPY."""
    curr = currency.strip().upper()
    if curr == "JPY":
        amount_jpy = float(raw_amount)
    elif curr == "KRW":
        amount_jpy = float(raw_amount) / jpy_to_krw_rate
    elif curr == "USD":
        amount_jpy = float(raw_amount) * usd_to_jpy_rate
    else:
        raise ValueError(f"지원하지 않는 통화 코드입니다: {currency}")

    if is_per_night:
        amount_jpy *= max(1, nights)
    if is_per_person:
        amount_jpy *= max(1, adults)

    return int(math.ceil(amount_jpy))


def build_price_breakdown(
    *,
    total_price_jpy: int,
    nights: int,
    adults: int = 1,
    city: str = "tokyo",
    jpy_to_krw_rate: float = 9.35,
    taxes_and_fees_included: bool = True,
    cleaning_fee_jpy: int | None = None,
    original_public_total_jpy: int | None = None,
) -> PriceBreakdown:
    """Construct a complete PriceBreakdown with KRW conversion and accommodation tax guidance."""
    safe_nights = max(1, nights)
    per_night_jpy = int(round(total_price_jpy / safe_nights))
    total_krw = jpy_to_krw(total_price_jpy, jpy_to_krw_rate)
    per_night_krw = jpy_to_krw(per_night_jpy, jpy_to_krw_rate)

    per_person_per_night = int(round(per_night_jpy / max(1, adults)))
    onsite_tax_jpy = estimate_onsite_accommodation_tax_jpy(
        city=city,
        per_person_per_night_jpy=per_person_per_night,
        nights=safe_nights,
        adults=adults,
    )

    parts: list[str] = []
    if taxes_and_fees_included:
        if cleaning_fee_jpy is not None:
            parts.append(f"세금·수수료·청소비(¥{cleaning_fee_jpy:,}) 포함 총액")
        else:
            parts.append("세금·봉사료 포함 총액")
    else:
        parts.append("세전 요금 (결제 시 세금·수수료 추가 가능)")

    if onsite_tax_jpy > 0:
        parts.append(f"현장 숙박세 약 ¥{onsite_tax_jpy:,} 별도 가능")

    discount_jpy = 0
    if original_public_total_jpy is not None and original_public_total_jpy > total_price_jpy:
        discount_jpy = original_public_total_jpy - total_price_jpy
        parts.append(f"로그인 회원할인 -¥{discount_jpy:,} 적용")

    return PriceBreakdown(
        currency="JPY",
        total_price_jpy=total_price_jpy,
        per_night_jpy=per_night_jpy,
        total_price_krw=total_krw,
        per_night_krw=per_night_krw,
        exchange_rate_jpy_to_krw=jpy_to_krw_rate,
        taxes_and_fees_included=taxes_and_fees_included,
        cleaning_fee_jpy=cleaning_fee_jpy,
        onsite_accommodation_tax_est_jpy=onsite_tax_jpy,
        price_basis_label=" / ".join(parts),
        original_public_total_jpy=original_public_total_jpy,
        member_discount_jpy=discount_jpy,
    )
