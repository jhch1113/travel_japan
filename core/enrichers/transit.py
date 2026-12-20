"""Haversine distance, multilingual station walk text parser, and priority hub matcher."""

from __future__ import annotations

import math
import re

from core.models.offer import LocationPrecision, PlatformOffer
from core.models.query import LocationFilter
from core.models.result import NearbySummary


EARTH_RADIUS_M = 6_371_000.0


def haversine_distance_m(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """Compute great-circle distance in meters between two WGS84 coordinates."""
    phi1 = math.radians(lat1)
    phi2 = math.radians(lat2)
    d_phi = math.radians(lat2 - lat1)
    d_lam = math.radians(lon2 - lon1)

    a = (
        math.sin(d_phi / 2.0) ** 2
        + math.cos(phi1) * math.cos(phi2) * math.sin(d_lam / 2.0) ** 2
    )
    return 2.0 * EARTH_RADIUS_M * math.atan2(math.sqrt(a), math.sqrt(1.0 - a))


def straight_line_to_walk_minutes(distance_m: int | float, detour_factor: float = 1.25) -> int:
    """Estimate walking minutes from straight-line meters (80m/min standard JP real-estate rule)."""
    walk_meters = float(distance_m) * detour_factor
    return max(1, int(round(walk_meters / 80.0)))


# Priority hub anchor coordinates & multilingual keyword aliases
HUB_DEFINITIONS: dict[str, dict[str, object]] = {
    "shinjuku": {
        "lat": 35.6896,
        "lon": 139.7006,
        "direct_radius_m": 2600,
        "label_ko": "신주쿠 권역",
        "keywords": (
            "shinjuku",
            "higashi-shinjuku",
            "nishi-shinjuku",
            "kabukicho",
            "yoyogi",
            "okubo",
            "shin-okubo",
            "hatsudai",
            "yotsuya",
            "新宿",
            "東新宿",
            "西新宿",
            "歌舞伎町",
            "代々木",
            "大久保",
            "初台",
            "四谷",
            "신주쿠",
            "요요기",
        ),
    },
    "shibuya": {
        "lat": 35.6580,
        "lon": 139.7016,
        "direct_radius_m": 2600,
        "label_ko": "시부야 권역",
        "keywords": (
            "shibuya",
            "ebisu",
            "harajuku",
            "daikanyama",
            "shinsen",
            "omotesando",
            "meguro",
            "nakameguro",
            "渋谷",
            "恵比寿",
            "原宿",
            "代官山",
            "神泉",
            "表参道",
            "目黒",
            "시부야",
            "에비스",
            "하라주쿠",
        ),
    },
    "umeda": {
        "lat": 34.7025,
        "lon": 135.4959,
        "direct_radius_m": 2200,
        "label_ko": "우메다 권역",
        "keywords": ("umeda", "osaka station", "梅田", "大阪駅", "우메다"),
    },
    "namba": {
        "lat": 34.6659,
        "lon": 135.5013,
        "direct_radius_m": 2200,
        "label_ko": "난바·신사이바시 권역",
        "keywords": ("namba", "shinsaibashi", "难波", "難波", "なんば", "心斎橋", "난바"),
    },
    "hakata": {
        "lat": 33.5897,
        "lon": 130.4207,
        "direct_radius_m": 2200,
        "label_ko": "하카타·텐진 권역",
        "keywords": ("hakata", "tenjin", "博多", "天神", "하카타", "텐진"),
    },
    "tenjin": {
        "lat": 33.5914,
        "lon": 130.3989,
        "direct_radius_m": 2000,
        "label_ko": "텐진 권역",
        "keywords": ("tenjin", "nakasu", "天神", "中洲", "텐진", "나카스"),
    },
    "kyoto_station": {
        "lat": 34.9858,
        "lon": 135.7588,
        "direct_radius_m": 2200,
        "label_ko": "교토역 권역",
        "keywords": ("kyoto station", "hachijo", "京都駅", "八条", "교토역"),
    },
    "kawaramachi": {
        "lat": 35.0037,
        "lon": 135.7689,
        "direct_radius_m": 2200,
        "label_ko": "가와라마치·기온 권역",
        "keywords": ("kawaramachi", "shijo", "karasuma", "gion", "河原町", "四条", "烏丸", "祇園", "가와라마치", "기온"),
    },
    "sapporo_station": {
        "lat": 43.0687,
        "lon": 141.3508,
        "direct_radius_m": 2000,
        "label_ko": "삿포로역·오도리 권역",
        "keywords": ("sapporo station", "odori", "札幌駅", "大通", "삿포로역", "오도리"),
    },
    "susukino": {
        "lat": 43.0554,
        "lon": 141.3534,
        "direct_radius_m": 1800,
        "label_ko": "스스키노 권역",
        "keywords": ("susukino", "nakajima", "すすきの", "中島公園", "스스키노"),
    },
}

_JA_STATION_WALK_RE = re.compile(
    r"(?:「)?(?P<station>[^\s「」()（）・、,。/]{1,18}?駅)(?:」)?[^。、/\n]{0,18}?徒歩\s*(?:約\s*)?(?P<min>\d{1,2})\s*分"
)
_JA_WALK_ONLY_RE = re.compile(r"徒歩\s*(?P<min>\d{1,2})\s*分")
_EN_STATION_WALK_RE = re.compile(
    r"(?P<min>\d{1,2})\s*(?:-|\s)?min(?:ute)?s?\s+walk\s+(?:from|to)\s+(?P<station>[A-Za-z0-9\- ]+?\s+Station)",
    re.IGNORECASE,
)
_EN_WALK_ONLY_RE = re.compile(
    r"(?P<min>\d{1,2})\s*(?:-|\s)?min(?:ute)?s?\s+walk", re.IGNORECASE
)
_KO_STATION_WALK_RE = re.compile(
    r"(?P<station>[가-힣A-Za-z0-9\-]+역)\s*(?:에서\s*)?도보\s*(?:약\s*)?(?P<min>\d{1,2})\s*분"
)
_KO_WALK_ONLY_RE = re.compile(r"도보\s*(?:약\s*)?(?P<min>\d{1,2})\s*분")


def parse_station_walk_text(text: str | None) -> tuple[str | None, int | None]:
    """Extract (station_name, walk_minutes) from Japanese, English, or Korean access text."""
    if not text:
        return None, None

    for pattern in (_JA_STATION_WALK_RE, _EN_STATION_WALK_RE, _KO_STATION_WALK_RE):
        match = pattern.search(text)
        if match:
            station = match.group("station").strip()
            minutes = int(match.group("min"))
            return station, minutes

    for pattern in (_JA_WALK_ONLY_RE, _EN_WALK_ONLY_RE, _KO_WALK_ONLY_RE):
        match = pattern.search(text)
        if match:
            return None, int(match.group("min"))

    return None, None


def evaluate_priority_hub(
    *,
    priority_hubs: list[str],
    lat: float | None,
    lon: float | None,
    text_blob: str,
) -> tuple[bool, str | None]:
    """Determine if a stay belongs to or has direct proximity to requested priority hubs."""
    lowered = text_blob.lower()
    for hub_key in priority_hubs:
        hub = HUB_DEFINITIONS.get(hub_key.strip().lower())
        if not hub:
            if hub_key.lower() in lowered:
                return True, f"{hub_key} 인접"
            continue

        label_ko = str(hub["label_ko"])
        keywords = hub["keywords"]  # type: ignore[assignment]
        if any(str(kw).lower() in lowered for kw in keywords):  # type: ignore[union-attr]
            return True, f"{label_ko} (역세권·직통 우수)"

        if lat is not None and lon is not None:
            dist = haversine_distance_m(lat, lon, float(hub["lat"]), float(hub["lon"]))  # type: ignore[arg-type]
            if dist <= float(hub["direct_radius_m"]):  # type: ignore[arg-type]
                return True, f"{label_ko} (중심부 직선 {int(round(dist))}m)"

    return False, None


def build_baseline_nearby_summary(
    offer: PlatformOffer,
    location_filter: LocationFilter,
) -> NearbySummary:
    """Build initial transit/proximity summary from provider text before Overpass enrichment."""
    station_name = offer.parsed_station_name
    walk_min = offer.parsed_station_walk_minutes
    if station_name is None and walk_min is None and offer.station_walk_text:
        station_name, walk_min = parse_station_walk_text(offer.station_walk_text)

    est_dist_m = walk_min * 80 if walk_min is not None else None
    meets_station = True
    if walk_min is not None:
        meets_station = walk_min <= location_filter.max_station_walk_minutes

    text_blob = " ".join(
        filter(
            None,
            [
                offer.raw_name,
                offer.name_ja,
                offer.area_name,
                offer.station_walk_text,
                station_name,
            ],
        )
    )
    hub_matched, hub_note = evaluate_priority_hub(
        priority_hubs=location_filter.priority_hubs,
        lat=offer.lat,
        lon=offer.lon,
        text_blob=text_blob,
    )

    approx_note = None
    if offer.location_precision == LocationPrecision.APPROXIMATE:
        approx_note = "예약 전 마스킹 좌표(approximate, 약 ±150~200m 반경 오차 가능)"

    return NearbySummary(
        nearest_station_name=station_name,
        nearest_station_distance_m=est_dist_m,
        estimated_station_walk_minutes=walk_min,
        station_count_within_800m=1 if (walk_min is not None and walk_min <= 10) else 0,
        meets_station_criteria=meets_station,
        # Without Overpass data yet, default to True unless explicitly failed later
        meets_convenience_criteria=True,
        priority_hub_matched=hub_matched,
        priority_hub_access_note=hub_note,
        overpass_enriched=False,
        overpass_note=approx_note,
    )
