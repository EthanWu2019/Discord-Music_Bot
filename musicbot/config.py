"""Configuration is read once. Never place the bot credential in a process argument."""

from __future__ import annotations

import os
import re
import shutil
from dataclasses import dataclass, field
from pathlib import Path
from subprocess import check_output

from dotenv import dotenv_values


@dataclass(frozen=True, slots=True)
class Settings:
    root: Path
    token: str = field(default="", repr=False)
    application_id: int | None = None
    idle_seconds: int = 1200
    buffer_seconds: int = 8
    max_seconds: int = 1200
    max_storage_mb: int = 1024
    # Platform downloads live in their own cache and have their own budget, so they
    # never take space away from the uploaded library.
    platform_storage_mb: int = 512
    metadata: bool = True
    # Fetching public platform audio is opt-in. An existing deployment keeps its
    # current behaviour until the operator turns this on.
    fetch_platform: bool = False
    spotify_client_id: str = field(default="", repr=False)
    spotify_client_secret: str = field(default="", repr=False)
    spotify_market: str = "US"

    @classmethod
    def load(cls) -> Settings:
        file = Path(os.getenv("MUSIC_ENV_FILE", ".env")).expanduser()
        conf = {**dotenv_values(file, interpolate=False), **os.environ}
        os.environ.pop("DISCORD_TOKEN", None)
        os.environ.pop("SPOTIFY_CLIENT_SECRET", None)
        market = (conf.get("SPOTIFY_MARKET") or "US").strip().upper()
        if not re.fullmatch("[A-Z]{2}", market):
            raise ValueError("SPOTIFY_MARKET 应为两位地区代码，例如 US。")

        def number(key: str, default: int, low: int, high: int) -> int:
            try:
                value = int(conf.get(key) or default)
                if low <= value <= high:
                    return value
            except ValueError:
                pass
            raise ValueError(f"{key} 必须为 {low} 至 {high} 的整数。")

        return cls(
            root=Path(conf.get("MUSIC_DATA_DIR") or "./data").expanduser().resolve(),
            token=(conf.get("DISCORD_TOKEN") or "").strip(),
            application_id=number("DISCORD_APPLICATION_ID", 0, 0, 2**63 - 1) or None,
            idle_seconds=number("IDLE_SECONDS", 1200, 10, 86400),
            buffer_seconds=number("BUFFER_SECONDS", 8, 1, 120),
            max_seconds=number("MAX_TRACK_SECONDS", 1200, 1, 7200),
            max_storage_mb=number("GUILD_STORAGE_MB", 1024, 1, 102400),
            platform_storage_mb=number("PLATFORM_STORAGE_MB", 512, 1, 102400),
            metadata=conf.get("FETCH_TITLES", "1") == "1",
            fetch_platform=conf.get("FETCH_PLATFORM", "0") == "1",
            spotify_client_id=(conf.get("SPOTIFY_CLIENT_ID") or "").strip(),
            spotify_client_secret=(conf.get("SPOTIFY_CLIENT_SECRET") or "").strip(),
            spotify_market=market,
        )


def check_audio() -> None:
    executable = shutil.which("ffmpeg")
    if not executable:
        raise ValueError("找不到 ffmpeg，请安装含 libopus 的 FFmpeg。")
    for option, required in (("-protocols", "fd"), ("-encoders", "libopus")):
        out = check_output(
            [executable, "-hide_banner", option],
            timeout=10,
            text=True,
            env={"PATH": os.environ.get("PATH", os.defpath)},
        )
        if required not in out.split():
            raise ValueError(f"当前 FFmpeg 缺少 {required}，请升级至支持该功能的版本。")
