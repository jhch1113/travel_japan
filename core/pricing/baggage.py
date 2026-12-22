"""Zero-API-call checked baggage normalization for Korea <-> Japan flights.

Lowest-price LCC fares often exclude checked baggage (0 kg), whereas FSC and Jin Air
include 15–23 kg. Comparing base fares directly creates a ₩70,000–90,000 illusion.
"""

from __future__ import annotations

import re
from pydantic import BaseModel

_EXPLICIT_EXCLUDED_RE = re.compile(r"(미포함|없음|0\s*kg|기내\s*수하물만)", re.IGNORECASE)
_EXPLICIT_INCLUDED_RE = re.compile(r"(\d{1,2})\s*kg", re.IGNORECASE)


class BaggageEstimate(BaseModel):
    """Estimated checked-baggage allowance and round-trip add-on cost (KRW)."""

    included_checked_kg: int
    addon_roundtrip_krw: int
    source: str  # "explicit_note" | "carrier_default"
    note: str


# Keyword (lowercase) -> (included_kg, roundtrip_addon_krw_if_missing)
_CARRIER_POLICIES: tuple[tuple[tuple[str, ...], int, int], ...] = (
    # Full-service & Jin Air (checked baggage included by default)
    (("대한항공", "korean air"), 23, 0),
    (("아시아나", "asiana"), 23, 0),
    (("ana", "전일본공수", "all nippon"), 23, 0),
    (("jal", "일본항공", "japan airlines"), 23, 0),
    (("에어프레미아", "air premia"), 23, 0),
    (("진에어", "jin air"), 15, 0),
    # LCCs (lowest advertised fare typically excludes checked baggage)
    (("제주항공", "jeju air"), 0, 70_000),
    (("티웨이", "t'way", "tway"), 0, 70_000),
    (("이스타", "eastar"), 0, 70_000),
    (("에어서울", "air seoul"), 0, 70_000),
    (("에어부산", "air busan"), 0, 70_000),
    (("에어로케이", "aero k", "aerok"), 0, 70_000),
    (("피치", "peach"), 0, 80_000),
    (("집에어", "zipair"), 0, 90_000),
)

_DEFAULT_LCC_RT_ADDON_KRW = 70_000


def _lookup_carrier_policy(airline: str) -> tuple[int, int]:
    low = (airline or "").strip().lower()
    if not low:
        return 0, _DEFAULT_LCC_RT_ADDON_KRW
    for tokens, inc_kg, rt_addon in _CARRIER_POLICIES:
        if any(tok in low for tok in tokens):
            return inc_kg, rt_addon
    return 0, 0  # Unknown carrier: avoid penalizing without evidence


def estimate_baggage_addon(
    airlines: list[str] | None,
    *,
    baggage_note: str | None = None,
    require_checked_baggage: bool = False,
) -> BaggageEstimate:
    """Estimate checked-baggage allowance and add-on cost (KRW).

    - Explicit `baggage_note` (e.g., `"위탁수하물 15kg"` or `"위탁수하물 미포함"`) overrides defaults.
    - For cross-airline tickets (2 distinct airlines), sums half of each carrier's RT add-on.
    """
    al_list = [a.strip() for a in (airlines or []) if a and a.strip()]

    if baggage_note and baggage_note.strip():
        note_text = baggage_note.strip()
        if _EXPLICIT_EXCLUDED_RE.search(note_text):
            rt_est = _lookup_carrier_policy(al_list[0])[1] if al_list else _DEFAULT_LCC_RT_ADDON_KRW
            if rt_est <= 0:
                rt_est = _DEFAULT_LCC_RT_ADDON_KRW
            return BaggageEstimate(
                included_checked_kg=0,
                addon_roundtrip_krw=rt_est if require_checked_baggage else 0,
                source="explicit_note",
                note=note_text,
            )
        m = _EXPLICIT_INCLUDED_RE.search(note_text)
        if m:
            kg = int(m.group(1))
            return BaggageEstimate(
                included_checked_kg=kg,
                addon_roundtrip_krw=0,
                source="explicit_note",
                note=note_text,
            )

    if not al_list:
        return BaggageEstimate(
            included_checked_kg=0,
            addon_roundtrip_krw=0,
            source="carrier_default",
            note="항공사 정보 없음",
        )

    if len(al_list) == 1:
        inc_kg, rt_addon = _lookup_carrier_policy(al_list[0])
        return BaggageEstimate(
            included_checked_kg=inc_kg,
            addon_roundtrip_krw=rt_addon if require_checked_baggage else 0,
            source="carrier_default",
            note=f"{al_list[0]} {inc_kg}kg 포함" if inc_kg > 0 else f"{al_list[0]} 위탁 미포함(추정)",
        )

    # Cross-airline: half of each carrier's round-trip add-on
    out_kg, out_rt = _lookup_carrier_policy(al_list[0])
    ret_kg, ret_rt = _lookup_carrier_policy(al_list[-1])
    combined_addon = (out_rt // 2) + (ret_rt // 2)
    min_kg = min(out_kg, ret_kg)
    note_str = (
        f"교차({al_list[0]} {out_kg}kg / {al_list[-1]} {ret_kg}kg)"
    )
    return BaggageEstimate(
        included_checked_kg=min_kg,
        addon_roundtrip_krw=combined_addon if require_checked_baggage else 0,
        source="carrier_default",
        note=note_str,
    )
