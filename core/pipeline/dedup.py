"""Cross-platform stay deduplication and offer aggregation."""

from __future__ import annotations

import hashlib
import re
import unicodedata
from difflib import SequenceMatcher

from core.enrichers.transit import haversine_distance_m
from core.models.offer import BathroomStatus, LocationPrecision, PlatformOffer
from core.models.query import LocationFilter, SearchQuery, SortBy
from core.models.result import MergedStay, NearbySummary


# Bilingual chain & area token canonicalizer so Japanese Rakuten names match English SerpApi OTA names
_BILINGUAL_REPLACEMENTS: list[tuple[str, str]] = [
    ("プレミアホテル-cabin-", "premier hotel cabin "),
    ("プレミアホテルcabin", "premier hotel cabin "),
    ("アパホテル", "apa hotel "),
    ("東急ステイ", "tokyu stay "),
    ("相鉄フレッサイン", "sotetsu fresa inn "),
    ("ドーミーイン", "dormy inn "),
    ("スーパーホテル", "super hotel "),
    ("東横inn", "toyoko inn "),
    ("東横イン", "toyoko inn "),
    ("ルートイン", "route inn "),
    ("リッチモンドホテル", "richmond hotel "),
    ("ダイワロイネットホテル", "daiwa roynet hotel "),
    ("ホテルマイステイズ", "hotel mystays "),
    ("ヴィアイン", "via inn "),
    ("コンフォートホテル", "comfort hotel "),
    ("変なホテル", "henn na hotel "),
    ("ホテルグレイスリー", "hotel gracery "),
    ("プリンスホテル", "prince hotel "),
    ("ワシントンホテル", "washington hotel "),
    ("京王プレッソイン", "keio presso inn "),
    ("西鉄イン", "nishitetsu inn "),
    ("ベッセルイン", "vessel inn "),
    ("東新宿", "higashi shinjuku "),
    ("西新宿", "nishi shinjuku "),
    ("新宿", "shinjuku "),
    ("歌舞伎町", "kabukicho "),
    ("渋谷", "shibuya "),
    ("新南口", "shin minamiguchi "),
    ("駅前", "ekimae "),
    ("タワー", "tower "),
    ("アネックス", "annex "),
    ("神田", "kanda "),
    ("浅草", "asakusa "),
    ("上野", "ueno "),
    ("池袋", "ikebukuro "),
    ("品川", "shinagawa "),
    ("東京", "tokyo "),
]

_STOP_TOKENS = frozenset({"hotel", "the", "tokyo", "japan", "ホテル", "by"})
_NON_WORD_RE = re.compile(r"[^\w\u3040-\u30ff\u4e00-\u9fff\uac00-\ud7a3]+")


def normalize_stay_name(raw_name: str, name_ja: str | None = None) -> str:
    """Produce a normalized comparison key unifying English and Japanese hotel naming."""
    combined = raw_name
    # Prefer English raw_name when ASCII letters exist, otherwise map common Japanese tokens
    text = unicodedata.normalize("NFKC", combined).lower()
    for ja_tok, en_tok in _BILINGUAL_REPLACEMENTS:
        text = text.replace(ja_tok, f" {en_tok} ")
    if name_ja:
        ja_norm = unicodedata.normalize("NFKC", name_ja).lower()
        for ja_tok, en_tok in _BILINGUAL_REPLACEMENTS:
            ja_norm = ja_norm.replace(ja_tok, f" {en_tok} ")
        # If raw_name had almost no ASCII tokens, blend mapped Japanese tokens
        if not re.search(r"[a-z]{3,}", text):
            text = f"{text} {ja_norm}"

    cleaned = _NON_WORD_RE.sub(" ", text).strip()
    tokens = [t for t in cleaned.split() if t and t not in _STOP_TOKENS]
    return " ".join(tokens) if tokens else cleaned


def _names_match(a_key: str, b_key: str, *, close_coords: bool) -> bool:
    if not a_key or not b_key:
        return False
    if a_key == b_key:
        return True

    a_tokens = set(a_key.split())
    b_tokens = set(b_key.split())
    if a_tokens and b_tokens:
        overlap = len(a_tokens & b_tokens) / min(len(a_tokens), len(b_tokens))
        jaccard = len(a_tokens & b_tokens) / len(a_tokens | b_tokens)
    else:
        overlap = 0.0
        jaccard = 0.0

    seq_ratio = SequenceMatcher(None, a_key, b_key).ratio()

    if close_coords:
        # Within 120m: moderate name similarity is sufficient (e.g., "APA Hotel Higashi Shinjuku" vs "APA Hotel Higashi-Shinjuku Kabukicho Tower")
        return overlap >= 0.65 or jaccard >= 0.5 or seq_ratio >= 0.72

    # Without coordinates: require high lexical match
    return jaccard >= 0.78 or seq_ratio >= 0.88


def offers_represent_same_stay(a: PlatformOffer, b: PlatformOffer) -> bool:
    """Determine if two offers on the same dates refer to the exact same physical property."""
    if a.checkin != b.checkin or a.checkout != b.checkout:
        return False

    # Never merge approximate (pre-booking masked) listings with other properties
    if (
        a.location_precision == LocationPrecision.APPROXIMATE
        or b.location_precision == LocationPrecision.APPROXIMATE
    ):
        return (
            a.provider == b.provider
            and a.external_id == b.external_id
        )

    close_coords = False
    if (
        a.lat is not None
        and a.lon is not None
        and b.lat is not None
        and b.lon is not None
    ):
        dist_m = haversine_distance_m(a.lat, a.lon, b.lat, b.lon)
        if dist_m > 350.0:
            # Physically >350m apart with exact coordinates -> distinct branches!
            return False
        close_coords = dist_m <= 120.0

    return _names_match(
        a.normalized_name_key, b.normalized_name_key, close_coords=close_coords
    )


def merge_offers_into_stays(
    offers: list[PlatformOffer],
    nearby_by_offer_key: dict[str, NearbySummary],
    query: SearchQuery,
) -> list[MergedStay]:
    """Cluster offers referring to the same property & dates, keeping the best offer per platform."""
    clusters: list[list[PlatformOffer]] = []

    for offer in offers:
        placed = False
        for cluster in clusters:
            if offers_represent_same_stay(offer, cluster[0]):
                cluster.append(offer)
                placed = True
                break
        if not placed:
            clusters.append([offer])

    merged_list: list[MergedStay] = []
    for cluster in clusters:
        # Keep lowest-price offer per platform inside the same property+date cluster
        best_per_platform: dict[str, PlatformOffer] = {}
        for off in cluster:
            p_key = off.provider.value
            existing = best_per_platform.get(p_key)
            if existing is None or off.price.total_price_jpy < existing.price.total_price_jpy:
                best_per_platform[p_key] = off

        deduped_offers = sorted(
            best_per_platform.values(), key=lambda o: o.price.total_price_jpy
        )
        best = deduped_offers[0]
        worst = deduped_offers[-1]

        # Pick cleanest canonical English/primary name and Japanese name if available
        ascii_names = [
            o.raw_name for o in deduped_offers if re.search(r"[A-Za-z]{3,}", o.raw_name)
        ]
        canonical_name = ascii_names[0] if ascii_names else best.raw_name
        ja_names = [o.name_ja for o in deduped_offers if o.name_ja]
        if not ja_names:
            ja_names = [
                o.raw_name
                for o in deduped_offers
                if re.search(r"[\u3040-\u30ff\u4e00-\u9fff]", o.raw_name)
            ]
        canonical_name_ja = ja_names[0] if ja_names else None

        # Merge bathroom status conservatively: if any matched offer confirmed private bath on a private room, use best offer's status
        bath_status = best.bathroom_status
        if bath_status == BathroomStatus.UNKNOWN and any(
            o.bathroom_status == BathroomStatus.CONFIRMED_PRIVATE for o in deduped_offers
        ):
            bath_status = BathroomStatus.CONFIRMED_PRIVATE

        # Pick richest NearbySummary (prefer overpass_enriched=True)
        nearby_candidates = [
            nearby_by_offer_key[f"{o.provider.value}:{o.external_id}:{o.checkin.isoformat()}"]
            for o in deduped_offers
            if f"{o.provider.value}:{o.external_id}:{o.checkin.isoformat()}" in nearby_by_offer_key
        ]
        enriched = [n for n in nearby_candidates if n.overpass_enriched]
        nearby = (
            enriched[0]
            if enriched
            else (nearby_candidates[0] if nearby_candidates else NearbySummary())
        )

        # Coordinates & rating
        coord_offer = next(
            (o for o in deduped_offers if o.lat is not None and o.lon is not None),
            best,
        )
        ratings = [o.rating for o in deduped_offers if o.rating is not None]
        avg_rating = round(sum(ratings) / len(ratings), 2) if ratings else None

        cluster_hash = hashlib.sha1(
            f"{best.normalized_name_key}:{best.checkin.isoformat()}:{best.checkout.isoformat()}".encode(
                "utf-8"
            )
        ).hexdigest()[:10]

        merged_list.append(
            MergedStay(
                cluster_id=cluster_hash,
                canonical_name=canonical_name,
                canonical_name_ja=canonical_name_ja,
                checkin=best.checkin,
                checkout=best.checkout,
                nights=best.nights,
                area_name=best.area_name or coord_offer.area_name,
                lat=coord_offer.lat,
                lon=coord_offer.lon,
                location_precision=coord_offer.location_precision,
                bathroom_status=bath_status,
                nearby=nearby,
                best_provider=best.provider,
                best_total_jpy=best.price.total_price_jpy,
                best_total_krw=best.price.total_price_krw,
                best_per_night_jpy=best.price.per_night_jpy,
                best_per_night_krw=best.price.per_night_krw,
                best_deeplink_url=best.deeplink_url,
                max_platform_spread_jpy=max(
                    0, worst.price.total_price_jpy - best.price.total_price_jpy
                ),
                rating=avg_rating,
                offers=deduped_offers,
            )
        )

    return sort_merged_stays(merged_list, query.sort_by, query.location)


def sort_merged_stays(
    stays: list[MergedStay],
    sort_by: SortBy,
    location_filter: LocationFilter,
) -> list[MergedStay]:
    """Sort merged stays according to user criteria (default: lowest total price, priority hub tie-breaker)."""
    if sort_by == SortBy.PER_NIGHT_ASC:
        return sorted(
            stays,
            key=lambda s: (
                s.best_per_night_jpy,
                0 if s.nearby.priority_hub_matched else 1,
                s.nearby.estimated_station_walk_minutes or 99,
            ),
        )
    if sort_by == SortBy.STATION_DISTANCE_ASC:
        return sorted(
            stays,
            key=lambda s: (
                s.nearby.nearest_station_distance_m or 99999,
                s.best_total_jpy,
            ),
        )

    # Default: TOTAL_PRICE_ASC
    return sorted(
        stays,
        key=lambda s: (
            s.best_total_jpy,
            0 if s.nearby.priority_hub_matched else 1,
            s.nearby.estimated_station_walk_minutes or 99,
        ),
    )
