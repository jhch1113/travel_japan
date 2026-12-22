"""Zero-API-call Airport <-> Urban Hub transit cost & time estimator for Japan.

Uses static JPY fare tables (express vs budget) and Haversine coordinate matching
so flight comparisons reflect true door-to-door out-of-pocket costs without extra API calls.
Supports open-jaw mixed-airport itineraries (e.g., arrive NRT, depart HND).
"""

from __future__ import annotations

import math
import re
from pydantic import BaseModel

_AIRPORT_CODE_RE = re.compile(r"\b(NRT|HND|KIX|ITM|FUK|CTS|OKA|NGO)\b")


class AirportTransitEstimate(BaseModel):
    """Estimated round-trip airport <-> urban hub transit cost and one-way duration."""

    arrival_airport: str
    departure_airport: str
    hub: str
    hub_label_ko: str
    mode: str  # "express" | "budget"
    route_label: str
    roundtrip_jpy: int
    roundtrip_krw: int
    oneway_minutes: int


# Hub metadata: city -> hub_id -> (label_ko, lat, lng, keyword_aliases)
HUB_REGISTRY: dict[str, dict[str, tuple[str, float, float, tuple[str, ...]]]] = {
    "tokyo": {
        "shinjuku": ("신주쿠", 35.6896, 139.7006, ("shinjuku", "신주쿠", "니시신주쿠", "가부키초", "오쿠보", "신오쿠보", "요요기")),
        "shibuya": ("시부야", 35.6580, 139.7016, ("shibuya", "시부야", "에비스", "하라주쿠", "오모테산도")),
        "ueno": ("우에노", 35.7141, 139.7774, ("ueno", "우에노", "닛포리", "nippori", "야나카", "오카치마치")),
        "tokyo_station": ("도쿄역", 35.6812, 139.7671, ("tokyo station", "도쿄역", "마루노우치", "긴자", "ginza", "니혼바시", "칸다", "kanda")),
        "asakusa": ("아사쿠사", 35.7119, 139.7983, ("asakusa", "아사쿠사", "구라마에", "kuramae", "오시아게", "스카이트리", "료고쿠")),
        "ikebukuro": ("이케부쿠로", 35.7295, 139.7109, ("ikebukuro", "이케부쿠로", "스가모", "sugamo", "오쓰카", "타바타", "tabata")),
        "shinagawa": ("시나가와", 35.6285, 139.7388, ("shinagawa", "시나가와", "고탄다", "오사키", "하마마쓰초", "다마치", "시바")),
    },
    "osaka": {
        "namba": ("난바", 34.6669, 135.5005, ("namba", "난바", "도톤보리", "신사이바시", "닛폰바시", "텐노지")),
        "umeda": ("우메다", 34.7025, 135.4959, ("umeda", "우메다", "오사카역", "osaka station", "신오사카", "나카노시마")),
    },
    "kyoto": {
        "kyoto_station": ("교토역", 34.9858, 135.7588, ("kyoto", "교토", "가와라마치", "기온", "시조")),
    },
    "fukuoka": {
        "hakata": ("하카타", 33.5897, 130.4207, ("hakata", "하카타", "기온", "나카스")),
        "tenjin": ("텐진", 33.5914, 130.3990, ("tenjin", "텐진", "다이묘", "야쿠인")),
    },
    "sapporo": {
        "sapporo_station": ("삿포로역", 43.0686, 141.3508, ("sapporo", "삿포로", "오도리")),
        "susukino": ("스스키노", 43.0554, 141.3533, ("susukino", "스스키노", "나카지마")),
    },
    "okinawa": {
        "naha": ("나하", 26.2124, 127.6809, ("naha", "나하", "국제거리", "고쿠사이")),
    },
    "nagoya": {
        "nagoya_station": ("나고야역", 35.1709, 136.8815, ("nagoya", "나고야", "사카에", "sakae")),
    },
}

DEFAULT_HUB_BY_CITY: dict[str, str] = {
    "tokyo": "shinjuku",
    "osaka": "namba",
    "kyoto": "kyoto_station",
    "fukuoka": "hakata",
    "sapporo": "sapporo_station",
    "okinawa": "naha",
    "nagoya": "nagoya_station",
}

# One-way fare (JPY), one-way minutes, route label
# Format: (airport, hub) -> {"express": (jpy, min, label), "budget": (jpy, min, label)}
TRANSIT_TABLE: dict[tuple[str, str], dict[str, tuple[int, int, str]]] = {
    # Tokyo - Narita (NRT)
    ("NRT", "shinjuku"): {
        "express": (2500, 85, "N'EX 왕복특가"),
        "budget": (1710, 95, "셔틀버스+JR"),
    },
    ("NRT", "shibuya"): {
        "express": (2500, 80, "N'EX 왕복특가"),
        "budget": (1710, 90, "셔틀버스+JR"),
    },
    ("NRT", "ueno"): {
        "express": (2580, 41, "스카이라이너"),
        "budget": (1270, 55, "스카이액세스"),
    },
    ("NRT", "tokyo_station"): {
        "express": (2500, 58, "N'EX 왕복특가"),
        "budget": (1500, 65, "TYO-NRT 버스"),
    },
    ("NRT", "asakusa"): {
        "express": (2750, 50, "스카이라이너+긴자선"),
        "budget": (1310, 58, "스카이액세스 직통"),
    },
    ("NRT", "ikebukuro"): {
        "express": (2500, 85, "N'EX 왕복특가"),
        "budget": (1470, 75, "스카이액세스+JR"),
    },
    ("NRT", "shinagawa"): {
        "express": (2500, 68, "N'EX 왕복특가"),
        "budget": (1520, 78, "스카이액세스 직통"),
    },
    # Tokyo - Haneda (HND)
    ("HND", "shinjuku"): {
        "express": (680, 38, "게이큐+JR"),
        "budget": (680, 38, "게이큐+JR"),
    },
    ("HND", "shibuya"): {
        "express": (640, 35, "게이큐+JR"),
        "budget": (640, 35, "게이큐+JR"),
    },
    ("HND", "ueno"): {
        "express": (680, 35, "게이큐+JR"),
        "budget": (680, 35, "게이큐+JR"),
    },
    ("HND", "tokyo_station"): {
        "express": (680, 30, "모노레일+JR"),
        "budget": (680, 30, "모노레일+JR"),
    },
    ("HND", "asakusa"): {
        "express": (590, 38, "게이큐/아사쿠사선"),
        "budget": (590, 38, "게이큐/아사쿠사선"),
    },
    ("HND", "ikebukuro"): {
        "express": (760, 48, "게이큐+JR"),
        "budget": (760, 48, "게이큐+JR"),
    },
    ("HND", "shinagawa"): {
        "express": (330, 18, "게이큐선 직통"),
        "budget": (330, 18, "게이큐선 직통"),
    },
    # Osaka / Kyoto - Kansai (KIX)
    ("KIX", "namba"): {
        "express": (1490, 38, "난카이 라피트"),
        "budget": (970, 45, "난카이 급행"),
    },
    ("KIX", "umeda"): {
        "express": (2410, 50, "JR 하루카"),
        "budget": (1210, 65, "JR 간쿠쾌속"),
    },
    ("KIX", "kyoto_station"): {
        "express": (2200, 75, "JR 하루카(ICOCA특가)"),
        "budget": (1910, 95, "JR 쾌속+신쾌속"),
    },
    # Fukuoka (FUK)
    ("FUK", "hakata"): {
        "express": (260, 5, "지하철 공항선"),
        "budget": (260, 5, "지하철 공항선"),
    },
    ("FUK", "tenjin"): {
        "express": (260, 11, "지하철 공항선"),
        "budget": (260, 11, "지하철 공항선"),
    },
    # Sapporo - New Chitose (CTS)
    ("CTS", "sapporo_station"): {
        "express": (1990, 37, "JR 쾌속에어포트(지정)"),
        "budget": (1150, 39, "JR 쾌속에어포트(자유)"),
    },
    ("CTS", "susukino"): {
        "express": (1300, 55, "공항버스"),
        "budget": (1300, 55, "공항버스"),
    },
    # Okinawa - Naha (OKA)
    ("OKA", "naha"): {
        "express": (300, 15, "유이레일"),
        "budget": (300, 15, "유이레일"),
    },
    # Nagoya - Chubu (NGO)
    ("NGO", "nagoya_station"): {
        "express": (1430, 28, "메이테츠 뮤스카이"),
        "budget": (980, 37, "메이테츠 급행"),
    },
}


def _haversine_km(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    r = 6371.0
    dlat = math.radians(lat2 - lat1)
    dlon = math.radians(lon2 - lon1)
    a = (
        math.sin(dlat / 2) ** 2
        + math.cos(math.radians(lat1))
        * math.cos(math.radians(lat2))
        * math.sin(dlon / 2) ** 2
    )
    return 2 * r * math.asin(math.sqrt(a))


def resolve_city_hub(
    city: str,
    *,
    hub: str | None = None,
    area_name: str | None = None,
    lat: float | None = None,
    lng: float | None = None,
) -> str | None:
    """Resolve the best matching urban hub ID for a city."""
    city_key = (city or "").strip().lower()
    hubs = HUB_REGISTRY.get(city_key)
    if not hubs:
        return None

    # 1. Explicit hub ID or alias
    if hub and hub.strip():
        h_low = hub.strip().lower()
        if h_low in hubs:
            return h_low
        for hid, (_label, _la, _ln, aliases) in hubs.items():
            if any(al in h_low for al in aliases):
                return hid

    # 2. Keyword match on area_name
    if area_name and area_name.strip():
        a_low = area_name.strip().lower()
        for hid, (_label, _la, _ln, aliases) in hubs.items():
            if any(al in a_low for al in aliases):
                return hid

    # 3. Nearest hub by coordinates (Haversine)
    if lat is not None and lng is not None:
        best_hid = min(
            hubs.keys(),
            key=lambda hid: _haversine_km(lat, lng, hubs[hid][1], hubs[hid][2]),
        )
        return best_hid

    return DEFAULT_HUB_BY_CITY.get(city_key)


def extract_airports_from_summary(
    outbound_summary: str | None,
    return_summary: str | None = None,
) -> tuple[str | None, str | None]:
    """Extract `(arrival_airport, return_departure_airport)` from compact leg strings.

    Example:
        `"ICN 08:00->NRT 10:30"` -> arrival `"NRT"`
        `"HND 15:00->GMP 17:30"` -> return departure `"HND"`
    """
    arr_ap: str | None = None
    ret_ap: str | None = None
    if outbound_summary:
        # Take airport right after `->` if present, else last matched Japan airport
        if "->" in outbound_summary:
            rhs = outbound_summary.split("->", 1)[1]
            m = _AIRPORT_CODE_RE.search(rhs)
            if m:
                arr_ap = m.group(1)
        if not arr_ap:
            matches = _AIRPORT_CODE_RE.findall(outbound_summary)
            if matches:
                arr_ap = matches[-1]
    if return_summary:
        lhs = return_summary.split("->", 1)[0] if "->" in return_summary else return_summary
        m = _AIRPORT_CODE_RE.search(lhs)
        if m:
            ret_ap = m.group(1)
    return arr_ap, ret_ap


def estimate_airport_transit(
    arrival_airport: str | None,
    city: str,
    *,
    departure_airport: str | None = None,
    hub: str | None = None,
    area_name: str | None = None,
    lat: float | None = None,
    lng: float | None = None,
    mode: str = "express",
    jpy_to_krw_rate: float = 8.31,
) -> AirportTransitEstimate | None:
    """Estimate round-trip airport <-> hub transit cost (KRW/JPY) and one-way minutes."""
    if not arrival_airport or mode == "none":
        return None
    city_key = (city or "").strip().lower()
    arr_code = arrival_airport.strip().upper().split(",")[0]
    dep_code = (
        departure_airport.strip().upper().split(",")[0]
        if departure_airport
        else arr_code
    )
    eff_hub = resolve_city_hub(city_key, hub=hub, area_name=area_name, lat=lat, lng=lng)
    if not eff_hub:
        return None

    arr_entry = TRANSIT_TABLE.get((arr_code, eff_hub))
    dep_entry = TRANSIT_TABLE.get((dep_code, eff_hub)) or arr_entry
    if not arr_entry or not dep_entry:
        return None

    eff_mode = "budget" if mode == "budget" else "express"
    arr_jpy, arr_min, arr_label = arr_entry[eff_mode]
    dep_jpy, dep_min, dep_label = dep_entry[eff_mode]

    rt_jpy = arr_jpy + dep_jpy
    rt_krw = int(round(rt_jpy * max(jpy_to_krw_rate, 0.1)))
    avg_min = int(round((arr_min + dep_min) / 2.0))
    hub_label = HUB_REGISTRY[city_key][eff_hub][0]
    route_label = arr_label if arr_code == dep_code else f"{arr_label} / {dep_label}"

    return AirportTransitEstimate(
        arrival_airport=arr_code,
        departure_airport=dep_code,
        hub=eff_hub,
        hub_label_ko=hub_label,
        mode=eff_mode,
        route_label=route_label,
        roundtrip_jpy=rt_jpy,
        roundtrip_krw=rt_krw,
        oneway_minutes=avg_min,
    )


def format_stay_airport_access(
    city: str | None,
    *,
    area_name: str | None = None,
    lat: float | None = None,
    lng: float | None = None,
    jpy_to_krw_rate: float = 8.31,
) -> str | None:
    """Return a compact 1-line airport access summary for a stay (0 API calls)."""
    if not city:
        return None
    city_key = city.strip().lower()
    airports: tuple[str, ...]
    if city_key == "tokyo":
        airports = ("NRT", "HND")
    elif city_key in {"osaka", "kyoto"}:
        airports = ("KIX",)
    elif city_key == "fukuoka":
        airports = ("FUK",)
    elif city_key == "sapporo":
        airports = ("CTS",)
    elif city_key == "okinawa":
        airports = ("OKA",)
    elif city_key == "nagoya":
        airports = ("NGO",)
    else:
        return None

    parts: list[str] = []
    for ap in airports:
        est = estimate_airport_transit(
            ap,
            city_key,
            area_name=area_name,
            lat=lat,
            lng=lng,
            mode="express",
            jpy_to_krw_rate=jpy_to_krw_rate,
        )
        if est is None:
            continue
        k_krw = int(round(est.roundtrip_krw / 1000.0))
        parts.append(f"{ap} {est.oneway_minutes}분(왕복₩{k_krw}k)")
    return " / ".join(parts) if parts else None
