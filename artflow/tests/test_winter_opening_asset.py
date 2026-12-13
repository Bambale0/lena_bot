"""Release gate: APIX opening must be the exact owner-approved original."""
from hashlib import sha256
from pathlib import Path


def test_winter_opening_is_original_owner_asset():
    asset = Path(__file__).resolve().parents[1] / "webapp/public/winter/opening.mp4"
    assert asset.is_file(), "Add the exact owner-approved video_92330.mp4; no substitute"
    assert asset.stat().st_size == 14_447_601
    assert sha256(asset.read_bytes()).hexdigest() == (
        "1ca886463523b19e8095ed749be258c234fe8cd6429bd43f43635778f336f511"
    )
