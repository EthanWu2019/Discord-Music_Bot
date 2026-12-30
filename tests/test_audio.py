import json
import os
import subprocess
import threading
import wave
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from musicbot import audio
from musicbot.audio import BufferedOpusSource, transcode


def noise(path: Path, samples: int = 48_000) -> Path:
    # Mono, non-musical noise. Content detection must work without a file extension.
    with wave.open(str(path), "wb") as out:
        out.setnchannels(1)
        out.setframerate(48_000)
        out.setsampwidth(2)
        out.writeframes(os.urandom(samples * 2))
    return path


def test_real_encode_and_packets(tmp_path):
    path = transcode(noise(tmp_path / "upload"), tmp_path, 42, max_seconds=1)
    assert path.parent == tmp_path / "audio" / "42"
    assert path.suffix == ".opus" and len(path.stem) == 64
    probe = subprocess.check_output(
        [
            "ffprobe",
            "-v",
            "error",
            "-select_streams",
            "a:0",
            "-of",
            "json",
            "-show_entries",
            "stream=codec_name,sample_rate,channels:packet=duration",
            str(path),
        ]
    )
    metadata = json.loads(probe)
    stream = metadata["streams"][0]
    assert (stream["codec_name"], stream["sample_rate"], stream["channels"]) == ("opus", "48000", 2)
    # Opus granule trimming can shorten the last packet's presentation time.
    packets = metadata["packets"]
    assert len(packets) == 51
    assert all(p["duration"] == 960 for p in packets[:-1])
    source = BufferedOpusSource(path, 8)
    try:
        assert source.is_opus()
        data = list(iter(source.read, b""))
        assert all(not p.startswith(b"Opus") for p in data)
        assert len(data) == len(packets)
        assert source.error is None
    finally:
        source.cleanup()


def test_max_duration_applies_to_new_and_existing_items(tmp_path):
    path = noise(tmp_path / "long.wav", 48_001)
    with pytest.raises(ValueError, match="时长"):
        transcode(path, tmp_path, 10, max_seconds=1)
    assert not list((tmp_path / "audio" / "10").iterdir())
    transcode(path, tmp_path, 10, max_seconds=2)
    with pytest.raises(ValueError, match="时长"):
        transcode(path, tmp_path, 10, max_seconds=1)


def test_quota_deduplication_and_guild_isolation(tmp_path):
    path = noise(tmp_path / "noise.wav")
    with ThreadPoolExecutor(max_workers=3) as pool:
        targets = list(pool.map(lambda _: transcode(path, tmp_path, 12), range(3)))
    assert len(set(targets)) == 1
    cached = targets[0]
    assert transcode(path, tmp_path, 13).parent != cached.parent
    with (cached.parent / "another.opus").open("wb") as f:
        f.truncate(1024**2)
    assert transcode(path, tmp_path, 12, max_storage_mb=1) == cached
    with pytest.raises(ValueError, match="空间不足"):
        transcode(noise(tmp_path / "new.wav"), tmp_path, 12, max_storage_mb=1)
    assert not list(cached.parent.glob("*.partial"))


@pytest.mark.parametrize(
    "content",
    [
        b"not audio",
        b"#EXTM3U\n#EXT-X-TARGETDURATION:10\n#EXTINF:10,\nhttps://example.invalid/test.ts\n",
        b"ffconcat version 1.0\nfile '/etc/hosts'\n",
        b"",
    ],
)
def test_invalid_content_and_playlists_are_rejected(tmp_path, content):
    src = tmp_path / "fake.mp3"
    src.write_bytes(content)
    with pytest.raises(ValueError):
        transcode(src, tmp_path, 5)
    assert not list((tmp_path / "audio" / "5").iterdir())


def test_reject_special_files_and_oversize(tmp_path):
    src = tmp_path / "source"
    with src.open("wb") as f:
        f.truncate(audio.MAX_INPUT_BYTES + 1)
    with pytest.raises(ValueError, match="100 MiB"):
        transcode(src, tmp_path, 5)
    link = tmp_path / "link"
    link.symlink_to(noise(src))
    with pytest.raises(ValueError):
        transcode(link, tmp_path, 5)
    (tmp_path / "audio" / "6").symlink_to(tmp_path, target_is_directory=True)
    with pytest.raises(ValueError):
        transcode(src, tmp_path, 6)
    fifo = tmp_path / "pipe"
    os.mkfifo(fifo)
    with pytest.raises(ValueError, match="普通文件"):
        transcode(fifo, tmp_path, 5)


def test_timeout_cleans_partial_and_does_not_forward_environment(tmp_path, monkeypatch):
    monkeypatch.setenv("PRIVATE_SETTING", "must-not-be-forwarded")

    def timeout(command, **kwargs):
        assert set(kwargs["env"]) == {"PATH"}
        assert command[command.index("-protocol_whitelist") + 1] == "fd"
        assert command[command.index("-i") + 1] == "fd:"
        assert 0 < kwargs["timeout"] <= 180
        raise subprocess.TimeoutExpired(command, kwargs["timeout"])

    monkeypatch.setattr(subprocess, "run", timeout)
    with pytest.raises(ValueError, match="超时"):
        transcode(noise(tmp_path / "sound"), tmp_path, 15)
    assert not list((tmp_path / "audio" / "15").iterdir())


def test_damaged_cache_is_not_sent(tmp_path):
    bad = tmp_path / "damaged.opus"
    bad.write_bytes(b"OggS")
    with pytest.raises(ValueError, match="音频缓存"):
        BufferedOpusSource(bad, 0.1)
    good = transcode(noise(tmp_path / "sound"), tmp_path, 15)
    good.write_bytes(good.read_bytes()[:-50])
    with pytest.raises(ValueError, match="音频缓存"):
        BufferedOpusSource(good, 8)
    assert transcode(tmp_path / "sound", tmp_path, 15) == good
    repaired = BufferedOpusSource(good, 8)
    assert repaired.read()
    repaired.cleanup()


def test_concurrent_cleanup_wakes_full_prefetch(tmp_path):
    path = transcode(noise(tmp_path / "sound"), tmp_path, 8)
    source = BufferedOpusSource(path, 0.1)
    assert len(source._state.packets) == 5
    assert source._thread.is_alive()
    with ThreadPoolExecutor(max_workers=5) as pool:
        futures = [pool.submit(source.cleanup) for _ in range(10)]
        for future in futures:
            future.result(timeout=1)
    source._thread.join(1)
    assert not source._thread.is_alive()
    assert source.read() == b""


def test_slow_read_does_not_block_and_late_error_is_reported(tmp_path, monkeypatch):
    resume = threading.Event()

    def broken(_):
        yield b"first"
        resume.wait(2)
        raise ValueError("bad page")

    monkeypatch.setattr(audio, "_packets", broken)
    source = BufferedOpusSource(tmp_path / "sound", 0.02)
    try:
        assert source.read() == b"first"
        assert source.read() == b"\xf8\xff\xfe"
        resume.set()
        source._thread.join(1)
        assert source.read() == b""
        assert isinstance(source.error, ValueError)
    finally:
        source.cleanup()


def test_unavailable_storage_cannot_hold_voice_indefinitely(tmp_path, monkeypatch):
    resume = threading.Event()

    def stalled(_):
        yield b"first"
        resume.wait(2)

    monkeypatch.setattr(audio, "_packets", stalled)
    source = BufferedOpusSource(tmp_path / "sound", 0.02)
    try:
        assert source.read() == b"first"
        assert source.read() == b"\xf8\xff\xfe"
        source._state.stalled_at -= 11
        assert source.read() == b""
        assert isinstance(source.error, ValueError)
    finally:
        resume.set()
        source.cleanup()
