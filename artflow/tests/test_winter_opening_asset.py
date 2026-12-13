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


def test_winter_menu_uses_approved_scene_assets():
    directory = Path(__file__).resolve().parents[1] / "webapp/public/winter"
    expected = {
        "hero.mp4": (4456419, "37e5fb024f960bd532757c96217dce6fe3fa764667b9b371b5397569c822b845"),
        "hero.webp": (95068, "a0871a97ec981dd419284db25598522bcea3f64f1f19689cdc9a5cab9876b4f8"),
    }
    for name, (size, digest) in expected.items():
        asset = directory / name
        assert asset.is_file(), f"Missing owner-approved winter asset: {name}"
        assert asset.stat().st_size == size
        assert sha256(asset.read_bytes()).hexdigest() == digest
