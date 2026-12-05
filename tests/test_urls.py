"""URL の key 操作（保存時に落とし、取得時に付ける）。"""
from __future__ import annotations

from streetview_route.domain.urls import add_key, is_google_streetview_url, strip_key

SV = "https://maps.googleapis.com/maps/api/streetview?pano=p&size=640x640&key=SECRET&heading=10"


def test_strip_key_keeps_other_params() -> None:
    stripped = strip_key(SV) or ""
    assert "SECRET" not in stripped
    assert "key=" not in stripped
    assert "pano=p" in stripped and "heading=10" in stripped


def test_add_key_only_for_google_streetview() -> None:
    stripped = strip_key(SV) or ""
    signed = add_key(stripped, "NEW") or ""
    assert "key=NEW" in signed
    assert "SECRET" not in signed
    assert add_key("https://images.example/1.jpg", "NEW") == "https://images.example/1.jpg"
    assert add_key(stripped, None) == stripped


def test_is_google_streetview_url() -> None:
    assert is_google_streetview_url(SV)
    assert not is_google_streetview_url("https://maps.googleapis.com/maps/api/geocode")
