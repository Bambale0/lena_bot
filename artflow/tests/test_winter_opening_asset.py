"""Release gate: exact V4 winter artwork and CFR30 runtime clips.

Original 24 FPS clips are retained in the source archive. Runtime MP4s are
motion-compensated conversions, not native 30 FPS or native 4K.
"""
from hashlib import sha256
from pathlib import Path


def test_winter_runtime_assets_match_approved_pack():
    directory = Path(__file__).resolve().parents[1] / "webapp/public/winter"
    expected = {
        "art/branch-left.webp": (549048, "f760c182bc46497f9aa3156dfd947affad3e85b117887af2c400e499a78c38ab"),
        "art/branch-right.webp": (339476, "6d95d424ad21562289a24772a63bb8a33bdf5db655967b782ab32ac1d4bb8c68"),
        "art/butterfly.webp": (309380, "043fea76a9a6a4300187e00e32b5276f94bc55d2010bec884c93ec323f7a5961"),
        "art/crystal-snow.webp": (395576, "e425f068a22b1e5d2694476ae76721abe8859f4e11024d7a799b748e442899fe"),
        "art/landscape-left.webp": (131032, "356a7bedec9e6632984df7668b818ea42d54d0163a6470010e8d51a1877c89ed"),
        "art/landscape-right.webp": (104980, "93201ad25f7c22148d1273ae73390f0e1e371da4a06b130b8cafc92bfed07eae"),
        "art/nav-frost.webp": (265484, "628a18ed5b1672cf2e02b5dea3a88d7acd8a1984dacb3e9ad7bed216144656f0"),
        "art/scene-desktop.webp": (359372, "58060a179243f59853c240a9e0a4bb5855018132bee266b3a23f82225d072807"),
        "art/scene-mobile.webp": (342078, "00facb0b6c4c61c0a00f828643e1527f4d4348ac0c1503dc933570adff43745a"),
        "art/snow-field.webp": (407120, "3b632028a08f6b9409da327b7d937a80fe760e32f9ef374f168181942173d6a3"),
        "hero.mp4": (5305987, "46e05af2dd24de6ea18bcdd1578214e21acce292499a3905684b98035c237b0b"),
        "hero.webp": (105914, "49ed3ef23b86236245814190b5c93ce8075ea60f19151f28ee6a7530f02b8e21"),
        "opening.mp4": (4654693, "64ec50d7ab4156c9f935a9ee01687fc002fbf3dc18f4e06d1f225af1bddb0d63"),
    }
    for name, (size, digest) in expected.items():
        asset = directory / name
        assert asset.is_file(), f"Missing owner-approved winter asset: {name}"
        assert asset.stat().st_size == size, name
        assert sha256(asset.read_bytes()).hexdigest() == digest, name
