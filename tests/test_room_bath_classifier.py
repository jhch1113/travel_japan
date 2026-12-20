"""Unit tests for multilingual private room & en-suite bathroom classifier."""

from core.classifiers.room_bath import classify_room_and_bathroom
from core.models.offer import BathroomStatus


def test_premier_hotel_cabin_not_falsely_excluded() -> None:
    res = classify_room_and_bathroom(
        hotel_name="Premier Hotel -CABIN- Shinjuku (プレミアホテル-CABIN-新宿)",
        room_type="シングルルーム（禁煙）14平米",
        plan_description="【素泊まり】ユニットバス・シモンズベッド完備",
    )
    assert res.is_private_room is True
    assert res.bathroom_status == BathroomStatus.CONFIRMED_PRIVATE


def test_public_onsen_plus_inroom_unit_bath_passes() -> None:
    res = classify_room_and_bathroom(
        hotel_name="アパホテル〈東新宿 歌舞伎町タワー〉",
        room_type="スタンダードルーム（1名利用）",
        plan_description="大浴殿・露天風呂無料！全室ユニットバス・温水洗浄便座完備",
    )
    assert res.is_private_room is True
    assert res.bathroom_status == BathroomStatus.CONFIRMED_PRIVATE


def test_dormy_inn_shower_booth_and_toilet_passes() -> None:
    res = classify_room_and_bathroom(
        hotel_name="天然温泉 ドーミーインPREMIUM渋谷神宮前",
        room_type="ダブルルーム",
        plan_description="男女別天然温泉大浴場完備 / 客室シャワーブース・トイレ付",
    )
    assert res.is_private_room is True
    assert res.bathroom_status == BathroomStatus.CONFIRMED_PRIVATE


def test_private_room_with_shared_bathroom_excluded() -> None:
    for room, plan in [
        ("洋室シングル個室（3畳）", "※バス・トイレ共用（24時間シャワー）"),
        ("Budget Single Room", "Shared bathroom in hallway"),
        ("싱글 개인실", "공용 샤워실 및 공용 화장실 이용"),
        ("和室6畳個室", "大浴場のみ（客室風呂なし）"),
    ]:
        res = classify_room_and_bathroom(
            hotel_name="Budget Inn Tokyo",
            room_type=room,
            plan_description=plan,
        )
        assert res.bathroom_status == BathroomStatus.SHARED_EXCLUDED


def test_capsule_and_dormitory_excluded() -> None:
    for hotel, room, plan in [
        ("Nine Hours Shinjuku", "Male Capsule Pod", "Shared shower"),
        ("Tokyo Hostel", "Bunk bed in 6-bed mixed dormitory", "Free Wi-Fi"),
        ("カプセルイン新宿", "スタンダードカプセル", "サウナ・大浴場"),
        ("게스트하우스 도쿄", "남성 전용 도미토리 1베드", "무료 와이파이"),
    ]:
        res = classify_room_and_bathroom(
            hotel_name=hotel,
            room_type=room,
            plan_description=plan,
        )
        assert res.is_private_room is False
        assert res.bathroom_status == BathroomStatus.SHARED_EXCLUDED


def test_ambiguous_room_classified_as_unknown() -> None:
    res = classify_room_and_bathroom(
        hotel_name="Business Hotel Kanda Annex",
        room_type="Economy Single Room",
        plan_description="Room only, Non-smoking, Free Wi-Fi",
    )
    assert res.is_private_room is True
    assert res.bathroom_status == BathroomStatus.UNKNOWN
