"""Japanese municipal accommodation tax (宿泊税) estimator."""

from __future__ import annotations


def estimate_onsite_accommodation_tax_jpy(
    *,
    city: str,
    per_person_per_night_jpy: int,
    nights: int,
    adults: int = 1,
) -> int:
    """Estimate municipal accommodation tax (JPY) often collected separately at check-in.

    Supports Tokyo, Osaka, Kyoto, and Fukuoka standard brackets for transparent price basis reporting.
    """
    if nights <= 0 or adults <= 0 or per_person_per_night_jpy <= 0:
        return 0

    key = city.strip().lower()
    nightly_tax = 0

    if key == "tokyo":
        # 東京都宿泊税: <10,000 -> 0, 10,000..14,999 -> 100, >=15,000 -> 200
        if per_person_per_night_jpy >= 15000:
            nightly_tax = 200
        elif per_person_per_night_jpy >= 10000:
            nightly_tax = 100
    elif key == "osaka":
        # 大阪府宿泊税: <5,000 -> 0, 5,000..14,999 -> 200, 15,000..19,999 -> 400, >=20,000 -> 500
        if per_person_per_night_jpy >= 20000:
            nightly_tax = 500
        elif per_person_per_night_jpy >= 15000:
            nightly_tax = 400
        elif per_person_per_night_jpy >= 5000:
            nightly_tax = 200
    elif key == "kyoto":
        # 京都市宿泊税 (standard conservative tier estimate)
        if per_person_per_night_jpy >= 50000:
            nightly_tax = 1000
        elif per_person_per_night_jpy >= 20000:
            nightly_tax = 500
        else:
            nightly_tax = 200
    elif key == "fukuoka":
        # 福岡市宿泊税: <20,000 -> 200, >=20,000 -> 500
        nightly_tax = 500 if per_person_per_night_jpy >= 20000 else 200

    return nightly_tax * nights * adults
