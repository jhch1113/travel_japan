"""Multilingual (KO/EN/JA) private room & en-suite bathroom classifier.

Key design guarantees:
1. Never rejects legitimate business hotels solely because the property brand name contains
   words like 'CABIN' (e.g., 'Premier Hotel -CABIN- Shinjuku' / 'プレミアホテル-CABIN-新宿')
   when the room/plan is a private room with en-suite bath.
2. Correctly distinguishes Japanese business hotels that feature a public onsen/large bath
   ('大浴場あり') *in addition* to an in-room private unit bath ('ユニットバス', 'シャワーブース・トイレ付')
   from properties that *only* have shared baths ('客室風呂なし', 'バス・トイレ共用', 'Shared bathroom').
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from core.models.offer import BathroomStatus


@dataclass(frozen=True)
class RoomBathClassification:
    is_private_room: bool
    bathroom_status: BathroomStatus
    evidence: list[str]


# 1. Explicit shared room / dormitory / capsule patterns (inspected on room_type + plan + amenities)
SHARED_ROOM_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    ("ja:ドミトリー", re.compile(r"ドミトリ", re.IGNORECASE)),
    ("ja:カプセル", re.compile(r"カプセル", re.IGNORECASE)),
    ("ja:相部屋", re.compile(r"相部屋")),
    ("ja:キャビンルーム(簡易宿所)", re.compile(r"(男性専用|女性専用|男女共用).*(キャビン|カプセル|ドミトリ)")),
    ("ja:2段ベッド相部屋", re.compile(r"(二段|2段)ベッド.*(共用|相部屋|ドミトリ)")),
    ("en:dormitory", re.compile(r"\bdorm(?:s|itor(?:y|ies))?\b", re.IGNORECASE)),
    ("en:capsule", re.compile(r"(?:\b|\d)capsule(?:s|-style|\s+bed|\s+room|\s+pod)?\b", re.IGNORECASE)),
    ("en:shared_room", re.compile(r"\b(shared\s+room|bed\s+in\s+(a\s+)?(mixed|male|female|\d+-bed))\b", re.IGNORECASE)),
    ("en:bunk_in_dorm", re.compile(r"\bbunk\s+bed\s+in\b", re.IGNORECASE)),
    ("ko:도미토리", re.compile(r"도미토리")),
    ("ko:캡슐", re.compile(r"캡슐(\s*룸|\s*베드|\s*호텔|\s*객실)?")),
    ("ko:다인실/공용객실", re.compile(r"(다인실|공용\s*객실|혼성\s*도미토리)")),
]

# Property-name-only capsule brands (used ONLY if room text does NOT explicitly declare a private single/double room + bath)
PURE_CAPSULE_PROPERTY_NAME_RE = re.compile(
    r"(ナインアワーズ|nine\s*hours|9h\s|安心お宿|ファーストキャビン|first\s+cabin|カプセル|capsule|男性専用|女性専用|male\s+only|female\s+only)",
    re.IGNORECASE,
)

# Guesthouse / hostel property types (excluded by default while allowing hotels, business hotels, mansions, apartments, etc.)
GUESTHOUSE_HOSTEL_RE = re.compile(
    r"(guest\s*house|guesthouse|ゲストハウス|게스트\s*하우스|\bhostel(?:s)?\b|ホステル|호스텔|bnb\+|bnbplus)",
    re.IGNORECASE,
)

# 2. Explicit shared bathroom / no in-room bath patterns
SHARED_BATH_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    ("ja:共用バス/シャワー/トイレ", re.compile(r"(バス|風呂|シャワー|トイレ|洗面).{0,6}(共用|共同)")),
    ("ja:共用バス/シャワー(前置)", re.compile(r"(共用|共同).{0,4}(バス|シャワー|トイレ|洗面|浴室)")),
    ("ja:客室風呂/トイレなし", re.compile(r"(風呂なし|バスなし|トイレなし|シャワーなし|アウトバス|バス・トイレ無)")),
    ("ja:大浴場のみ", re.compile(r"大浴場のみ")),
    ("en:shared_bathroom", re.compile(r"\bshared\s+(bath(room)?|shower|toilet|restroom|washroom)\b", re.IGNORECASE)),
    ("en:bathroom_shared", re.compile(r"\bbathroom\s*:\s*shared\b", re.IGNORECASE)),
    ("en:no_private_bath", re.compile(r"\bno\s+private\s+(bath|shower|toilet)\b", re.IGNORECASE)),
    ("ko:공용욕실/샤워/화장실", re.compile(r"공용\s*(욕실|샤워|화장실|배스룸|바스룸)")),
    ("ko:욕실공용(후치)", re.compile(r"(욕실|샤워실|화장실)\s*공용")),
]

# 3. Confirmed private room patterns
PRIVATE_ROOM_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    ("ja:シングル/ダブル/ツイン", re.compile(r"(シングル|セミダブル|ダブル|ツイン|トリプル|スイート|スタジオ|まるまる貸切|一棟貸|個室)")),
    ("en:single/double/twin", re.compile(r"\b(single|semi-double|double|twin|queen|king|studio|suite|private\s+room)\b", re.IGNORECASE)),
    ("en:entire_home", re.compile(r"\b(entire\s+(home|apt|apartment|rental\s+unit|condo|place|loft|studio))\b", re.IGNORECASE)),
    ("ko:독실/싱글/더블/집전체", re.compile(r"(싱글룸|세미더블|더블룸|트윈룸|스튜디오|집\s*전체|독채|개인실|독실)")),
]

# 4. Confirmed private en-suite bathroom patterns
PRIVATE_BATH_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    ("ja:ユニットバス", re.compile(r"ユニットバス")),
    ("ja:バス・トイレ付/別", re.compile(r"(バス・トイレ(付|別|完備)|バストイレ(付|別)|専用(バス|シャワー|浴室)|客室(バス|シャワー)|内風呂|シャワーブース.{0,6}トイレ)")),
    ("en:private_bathroom", re.compile(r"\b(private\s+(bath(room)?|shower)|en-?suite(\s+bath(room)?)?|dedicated\s+bath(room)?|attached\s+bath(room)?|unit\s+bath)\b", re.IGNORECASE)),
    ("ko:전용욕실", re.compile(r"(전용\s*(욕실|샤워|화장실)|개별\s*욕실|객실\s*내\s*(전용\s*)?욕실|유닛\s*바스)")),
]


def classify_room_and_bathroom(
    *,
    hotel_name: str,
    room_type: str = "",
    plan_description: str = "",
    amenities: list[str] | None = None,
    is_entire_home_filtered: bool = False,
    exclude_guesthouses: bool = True,
    is_property_level_fallback: bool = False,
) -> RoomBathClassification:
    """Classify private room and en-suite private bathroom status from structured text signals.

    When `is_property_level_fallback=True` (e.g., list-level aggregator offers without room plans),
    property-wide descriptions/amenities cannot reliably confirm an individual room has a private
    bath (hybrid/shared-bath hotels often mention both), so only explicit room-level signals confirm.
    """
    amenity_text = " / ".join(amenities or [])
    room_only_corpus = room_type or ""
    room_plan_corpus = " | ".join(
        part for part in (room_type, plan_description, amenity_text) if part
    )

    evidence: list[str] = []

    # Step 0: Exclude guesthouses & hostels by default (while keeping hotels, business hotels, mansions, apartments, Airbnbs)
    if exclude_guesthouses and (
        GUESTHOUSE_HOSTEL_RE.search(hotel_name)
        or GUESTHOUSE_HOSTEL_RE.search(room_type)
        or GUESTHOUSE_HOSTEL_RE.search(plan_description)
    ):
        evidence.append("property_type:guesthouse_or_hostel_excluded")
        return RoomBathClassification(
            is_private_room=False,
            bathroom_status=BathroomStatus.SHARED_EXCLUDED,
            evidence=evidence,
        )

    # Step 1: Check explicit shared bathroom signals in room/plan/amenities
    shared_bath_hits: list[str] = []
    for label, pattern in SHARED_BATH_PATTERNS:
        if pattern.search(room_plan_corpus):
            shared_bath_hits.append(label)

    # Step 2: Check explicit shared room / capsule / dormitory signals in room/plan/amenities
    shared_room_hits: list[str] = []
    for label, pattern in SHARED_ROOM_PATTERNS:
        if pattern.search(room_plan_corpus):
            shared_room_hits.append(label)

    # Step 3: Check confirmed private room and private bath signals
    private_room_hits: list[str] = []
    for label, pattern in PRIVATE_ROOM_PATTERNS:
        if pattern.search(room_plan_corpus):
            private_room_hits.append(label)

    private_bath_hits: list[str] = []
    bath_search_corpus = room_only_corpus if is_property_level_fallback else room_plan_corpus
    for label, pattern in PRIVATE_BATH_PATTERNS:
        if pattern.search(bath_search_corpus):
            private_bath_hits.append(label)

    if is_entire_home_filtered:
        private_room_hits.append("filter:entire_home")

    # Resolve shared room first
    if shared_room_hits:
        evidence.extend(shared_room_hits)
        evidence.extend(shared_bath_hits)
        return RoomBathClassification(
            is_private_room=False,
            bathroom_status=BathroomStatus.SHARED_EXCLUDED,
            evidence=evidence,
        )

    # Pure capsule hotel brand check ONLY when room text does not explicitly indicate a private room + private bath
    if PURE_CAPSULE_PROPERTY_NAME_RE.search(hotel_name) and not (
        private_room_hits and private_bath_hits
    ):
        evidence.append("brand:capsule_property_without_private_bath")
        return RoomBathClassification(
            is_private_room=False,
            bathroom_status=BathroomStatus.SHARED_EXCLUDED,
            evidence=evidence,
        )

    # Resolve explicit shared bathroom
    if shared_bath_hits:
        evidence.extend(shared_bath_hits)
        return RoomBathClassification(
            is_private_room=bool(private_room_hits),
            bathroom_status=BathroomStatus.SHARED_EXCLUDED,
            evidence=evidence,
        )

    # Confirmed private room + private bathroom
    if private_bath_hits:
        evidence.extend(private_room_hits or ["assumed_private_room_from_private_bath"])
        evidence.extend(private_bath_hits)
        return RoomBathClassification(
            is_private_room=True,
            bathroom_status=BathroomStatus.CONFIRMED_PRIVATE,
            evidence=evidence,
        )

    # Entire home/apt on Airbnb with min 1 private bathroom filter
    if is_entire_home_filtered:
        return RoomBathClassification(
            is_private_room=True,
            bathroom_status=BathroomStatus.CONFIRMED_PRIVATE,
            evidence=["filter:entire_home_with_bath"],
        )

    # Ambiguous: no shared signal found, but private en-suite bath not explicitly confirmed
    evidence.extend(private_room_hits or ["room_type_unconfirmed"])
    evidence.append("bath:unconfirmed")
    return RoomBathClassification(
        is_private_room=True,
        bathroom_status=BathroomStatus.UNKNOWN,
        evidence=evidence,
    )
