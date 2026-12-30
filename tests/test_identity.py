from __future__ import annotations

from steakscout.identity import make_fingerprint


def test_fingerprint_uses_name_suburb_and_postcode() -> None:
    assert (
        make_fingerprint("Taylors Lakes Hotel", "Taylors Lakes", "3038")
        == "taylors-lakes-hotel|taylors-lakes|3038"
    )
    assert make_fingerprint("Taylors Lakes Hotel", None, "3038") == (
        "taylors-lakes-hotel|3038"
    )
    assert make_fingerprint("Taylors Lakes Hotel", "Taylors Lakes", None) == (
        "taylors-lakes-hotel|taylors-lakes"
    )
