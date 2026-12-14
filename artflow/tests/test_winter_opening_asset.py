"""Release gate: exact owner-approved runtime artwork and derived CFR30 playback copies.

Original 24 FPS clips are preserved in the source asset archive. Runtime MP4s
are motion-compensated conversions, not native 30 FPS or native 4K.
"""
from hashlib import sha256
from pathlib import Path


def test_winter_runtime_assets_match_approved_pack():
    directory = Path(__file__).resolve().parents[1] / "webapp/public/winter"
    expected = {
        "opening.mp4": (4654693, "64ec50d7ab4156c9f935a9ee01687fc002fbf3dc18f4e06d1f225af1bddb0d63"),
        "hero.mp4": (5305987, "46e05af2dd24de6ea18bcdd1578214e21acce292499a3905684b98035c237b0b"),
        "hero.webp": (105914, "49ed3ef23b86236245814190b5c93ce8075ea60f19151f28ee6a7530f02b8e21"),
        "art/branch-left.webp": (299206, "0045f754d1319163eff705db7db9025a2868d5edf889d24ec4c4d259c2275144"),
        "art/branch-right.webp": (262686, "aa5fdeadc2af0df4b81ffdb75f9e67989cafb1a720a22b7aae301d9ef22703bb"),
        "art/butterfly.webp": (109670, "d13a16620b0b7d39d774bfe1d2a75f2596a70d2033cdad296538eaad14529ffe"),
        "art/crystal-snow.webp": (259642, "7ebc8440e93d585f629706e20fcb4f8aeb39408a1fb7bfd99b8d7f02f9c51203"),
        "art/scene-desktop.webp": (381954, "44fa2154c417b897862989ff346138c92026d1409de760a12b8a56c0631efeee"),
        "art/scene-mobile.webp": (342078, "00facb0b6c4c61c0a00f828643e1527f4d4348ac0c1503dc933570adff43745a"),
    }
    for name, (size, digest) in expected.items():
        asset = directory / name
        assert asset.is_file(), f"Missing owner-approved winter asset: {name}"
        assert asset.stat().st_size == size, name
        assert sha256(asset.read_bytes()).hexdigest() == digest, name
