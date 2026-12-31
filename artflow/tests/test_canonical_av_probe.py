"""Synthetic local media only, no music and no external network."""

import io
import os
import subprocess
import wave

import pytest

from core.canonical_av_probe import BoundedAVProbe
from core.canonical_media_storage import MediaError


def silent_wav():
    out = io.BytesIO()
    with wave.open(out, "wb") as stream:
        stream.setnchannels(1)
        stream.setsampwidth(2)
        stream.setframerate(8000)
        stream.writeframes(b"\x00\x00" * 8000)
    return out.getvalue()


def synthetic_mp4(tmp_path):
    result = tmp_path / "clip.mp4"
    subprocess.run(
        [
            "/usr/bin/ffmpeg",
            "-hide_banner",
            "-loglevel",
            "error",
            "-f",
            "lavfi",
            "-i",
            "color=c=red:s=64x48:r=10:d=1",
            "-an",
            "-c:v",
            "mpeg4",
            "-threads",
            "1",
            str(result),
        ],
        check=True,
        timeout=10,
    )
    return result.read_bytes()


def test_fd_only_probe_preserves_original_and_metadata(tmp_path):
    probe = BoundedAVProbe(max_duration_ms=10000, max_pixels=1000000, timeout_seconds=5)
    for data, kind, mime, width, height in (
        (synthetic_mp4(tmp_path), "video", "video/mp4", 64, 48),
        (silent_wav(), "audio", "audio/wav", None, None),
    ):
        path = tmp_path / "input"
        path.write_bytes(data)
        with path.open("rb") as f:
            info = probe.inspect(f, kind=kind, declared_mime=mime)
            assert (info.mime, info.width, info.height, info.duration_ms) == (
                mime,
                width,
                height,
                1000,
            )
        assert path.read_bytes() == data
    for data, kind, mime in (
        (b"#EXTM3U\nhttps://fixture.invalid/network.m3u8\n", "video", "video/mp4"),
        (b"ffconcat version 1.0\nfile /etc/passwd\n", "video", "video/mp4"),
        (silent_wav(), "video", "video/mp4"),
        (b"not media", "audio", "audio/wav"),
    ):
        path.write_bytes(data)
        with path.open("rb") as f, pytest.raises(MediaError):
            probe.inspect(f, kind=kind, declared_mime=mime)


@pytest.mark.parametrize(
    "suffix,codec,mime",
    [
        ("mp3", "libmp3lame", "audio/mpeg"),
        ("flac", "flac", "audio/flac"),
        ("m4a", "aac", "audio/mp4"),
    ],
)
def test_verified_other_audio_containers(tmp_path, suffix, codec, mime):
    src = tmp_path / "input.wav"
    src.write_bytes(silent_wav())
    output = tmp_path / f"output.{suffix}"
    subprocess.run(
        [
            "/usr/bin/ffmpeg",
            "-hide_banner",
            "-loglevel",
            "error",
            "-i",
            str(src),
            "-c:a",
            codec,
            "-threads",
            "1",
            str(output),
        ],
        check=True,
        timeout=10,
    )
    before = output.read_bytes()
    probe = BoundedAVProbe(max_duration_ms=10000, max_pixels=1000000, timeout_seconds=5)
    with output.open("rb") as f:
        info = probe.inspect(f, kind="audio", declared_mime="application/octet-stream")
        assert (
            info.mime == mime
            and info.duration_ms > 0
            and info.width is None
            and info.height is None
        )
        assert f.tell() == 0
    assert output.read_bytes() == before


def test_quicktime_video_container(tmp_path):
    output = tmp_path / "clip.mov"
    subprocess.run(
        [
            "/usr/bin/ffmpeg",
            "-hide_banner",
            "-loglevel",
            "error",
            "-f",
            "lavfi",
            "-i",
            "color=c=red:s=64x48:r=10:d=1",
            "-an",
            "-c:v",
            "mpeg4",
            "-threads",
            "1",
            str(output),
        ],
        check=True,
        timeout=10,
    )
    before = output.read_bytes()
    probe = BoundedAVProbe(max_duration_ms=10000, max_pixels=1000000, timeout_seconds=5)
    with output.open("rb") as f:
        info = probe.inspect(f, kind="video", declared_mime="video/quicktime")
        assert info.mime == "video/quicktime" and info.duration_ms == 1000
    assert output.read_bytes() == before


def test_probe_rejects_nonregular_fd_and_resets_read_ahead(tmp_path):
    probe = BoundedAVProbe(max_duration_ms=10000, max_pixels=1000000, timeout_seconds=5)
    path = tmp_path / "input.wav"
    data = silent_wav()
    path.write_bytes(data)
    with path.open("rb") as f:
        assert f.read(9) == data[:9]
        assert probe.inspect(f, kind="audio", declared_mime="audio/wav").duration_ms == 1000
        assert f.tell() == 0 and f.read() == data
    read, write = os.pipe()
    try:
        with os.fdopen(read, "rb") as f, pytest.raises(MediaError):
            probe.inspect(f, kind="audio", declared_mime="audio/wav")
    finally:
        os.close(write)


def test_ogg_opus_and_webm_without_accepting_matroska(tmp_path):
    src = tmp_path / "input.wav"
    src.write_bytes(silent_wav())
    probe = BoundedAVProbe(max_duration_ms=10000, max_pixels=1000000, timeout_seconds=5)
    ogg = tmp_path / "voice.ogg"
    subprocess.run(
        [
            "/usr/bin/ffmpeg",
            "-hide_banner",
            "-loglevel",
            "error",
            "-i",
            str(src),
            "-c:a",
            "libopus",
            "-threads",
            "1",
            str(ogg),
        ],
        check=True,
        timeout=10,
    )
    before = ogg.read_bytes()
    with ogg.open("rb") as f:
        info = probe.inspect(f, kind="audio", declared_mime="audio/ogg")
        assert info.mime == "audio/ogg" and 1000 <= info.duration_ms <= 1100
    assert ogg.read_bytes() == before
    web_audio = tmp_path / "audio.webm"
    subprocess.run(
        [
            "/usr/bin/ffmpeg",
            "-hide_banner",
            "-loglevel",
            "error",
            "-i",
            str(src),
            "-c:a",
            "libopus",
            "-threads",
            "1",
            str(web_audio),
        ],
        check=True,
        timeout=10,
    )
    before = web_audio.read_bytes()
    with web_audio.open("rb") as f:
        info = probe.inspect(f, kind="audio", declared_mime="audio/webm")
        assert info.mime == "audio/webm" and info.width is None and info.height is None
    assert web_audio.read_bytes() == before
    for suffix in ("webm", "mkv"):
        out = tmp_path / f"synthetic.{suffix}"
        subprocess.run(
            [
                "/usr/bin/ffmpeg",
                "-hide_banner",
                "-loglevel",
                "error",
                "-f",
                "lavfi",
                "-i",
                "color=c=red:s=64x48:r=10:d=1",
                "-an",
                "-c:v",
                "libvpx-vp9",
                "-threads",
                "1",
                str(out),
            ],
            check=True,
            timeout=10,
        )
        before = out.read_bytes()
        with out.open("rb") as f:
            if suffix == "webm":
                info = probe.inspect(f, kind="video", declared_mime="video/webm")
                assert (info.mime, info.width, info.height, info.duration_ms) == (
                    "video/webm",
                    64,
                    48,
                    1000,
                )
            else:
                with pytest.raises(MediaError):
                    probe.inspect(f, kind="video", declared_mime="video/webm")
        assert out.read_bytes() == before


def test_av_runtime_limits_are_explicit_and_fail_closed(tmp_path):
    src = tmp_path / "audio.wav"
    src.write_bytes(silent_wav())
    with src.open("rb") as f, pytest.raises(MediaError):
        BoundedAVProbe(max_duration_ms=500, max_pixels=1000000, timeout_seconds=5).inspect(
            f, kind="audio", declared_mime="audio/wav"
        )
    src.write_bytes(synthetic_mp4(tmp_path))
    with src.open("rb") as f, pytest.raises(MediaError):
        BoundedAVProbe(max_duration_ms=10000, max_pixels=100, timeout_seconds=5).inspect(
            f, kind="video", declared_mime="video/mp4"
        )
