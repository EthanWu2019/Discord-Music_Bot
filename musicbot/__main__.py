from __future__ import annotations

import argparse
import asyncio
import fcntl
import logging
import os
import signal
import sys
import tempfile
from contextlib import contextmanager
from logging.handlers import RotatingFileHandler
from pathlib import Path

import discord

from .audio import BufferedOpusSource, transcode
from .client import MusicClient
from .config import Settings, check_audio
from .ingest import SOUNDCHECK_SECONDS, test_signal
from .library import Library, normalize_url


@contextmanager
def single_writer(root: Path):
    with (root / "bot.lock").open("a") as handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise ValueError(
                "该数据目录已有机器人或导入任务正在运行。离线导入前请先暂停服务。"
            ) from None
        yield


def setup_logging(settings: Settings):
    folder = settings.root / "logs"
    folder.mkdir(exist_ok=True)
    handler = RotatingFileHandler(
        folder / "bot.log", maxBytes=2_000_000, backupCount=4, encoding="utf-8"
    )

    class SafeLog(logging.Formatter):
        def format(self, record):
            message = super().format(record)
            return message.replace(settings.token, "<redacted>") if settings.token else message

    formatter = SafeLog("%(asctime)s %(levelname)s %(name)s %(message)s")
    handler.setFormatter(formatter)
    handlers = [handler]
    if sys.stderr.isatty():
        console = logging.StreamHandler()
        console.setFormatter(formatter)
        handlers.append(console)
    logging.basicConfig(level=logging.INFO, handlers=handlers, force=True)
    logging.getLogger("discord").setLevel(logging.WARNING)


async def run(settings: Settings):
    if not settings.token or settings.token.lower().startswith(("replace_", "your_")):
        raise ValueError("请在私有配置文件中设置 DISCORD_TOKEN。")
    async with MusicClient(settings) as client:
        loop = asyncio.get_running_loop()

        def stop():
            asyncio.create_task(client.close())

        for event in (signal.SIGINT, signal.SIGTERM):
            loop.add_signal_handler(event, stop)
        try:
            await client.start(settings.token, reconnect=True)
        finally:
            for event in (signal.SIGINT, signal.SIGTERM):
                loop.remove_signal_handler(event)


def import_file(settings: Settings, args):
    if not 0 < args.guild < 2**63:
        raise ValueError("请输入有效的 Discord 服务器 ID。")
    if args.link:
        normalize_url(args.link)
    lib = Library(settings.root)
    try:
        output = transcode(
            args.file,
            settings.root,
            args.guild,
            max_seconds=settings.max_seconds,
            max_storage_mb=settings.max_storage_mb,
        )
        try:
            track = lib.register(args.guild, args.title or args.file.stem, output, args.link)
        except ValueError:
            if not lib.uses_path(args.guild, output):
                output.unlink(missing_ok=True)
            raise
        print(f"已导入 #{track.id}  {track.title}")
    finally:
        lib.close()


async def check():
    with tempfile.TemporaryDirectory() as temp:
        root = Path(temp)
        test_signal(root / "input.wav")
        opus = transcode(root / "input.wav", root, 1)
        audio = BufferedOpusSource(opus, 8)
        try:
            packets = 0
            while audio.read():
                packets += 1
            if audio.error or packets != SOUNDCHECK_SECONDS * 50 + 1:
                raise ValueError("预缓冲读取失败。")
        finally:
            audio.cleanup()
        async with MusicClient(Settings(root)) as bot:
            commands = bot.tree.get_commands()
            for item in commands:
                item.to_dict(bot.tree)
            print(
                f"OK  discord.py {discord.__version__}  语音依赖和编码正常  {packets} 个 Opus 包  {len(commands)} 个顶层指令"
            )
        # Report the platform fetch stack. It is optional, so a missing component is
        # reported as such instead of being counted as a success.
        from .providers.remote import javascript_runtime

        runtime = javascript_runtime()
        if not fetch_enabled():
            print("SKIP  平台抓取未启用  仅使用授权曲库")
            return
        try:
            import yt_dlp  # noqa: F401
        except ImportError:
            raise ValueError(
                "已启用平台抓取，但缺少 yt-dlp。请执行 uv sync --frozen --no-dev。"
            ) from None
        if not runtime:
            raise ValueError("已启用平台抓取，但缺少 JavaScript 运行时（deno）。请重新执行 uv sync。")
        name = next(iter(runtime))
        print(f"OK  平台抓取已就绪  yt-dlp 可用  JavaScript 运行时 {name}")


def fetch_enabled() -> bool:
    """Whether the operator asked for public platform audio."""
    try:
        return Settings.load().fetch_platform
    except ValueError:
        return False


def main():
    os.umask(0o077)
    parser = argparse.ArgumentParser(description="Discord Music Bot")
    commands = parser.add_subparsers(dest="action", required=True)
    commands.add_parser("run", help="启动 Discord 机器人")
    commands.add_parser("check", help="离线检查运行环境、转码与指令")
    ingest = commands.add_parser("import", help="服务停止时导入一首本地授权音频")
    ingest.add_argument("--guild", required=True, type=int)
    ingest.add_argument("--file", required=True, type=Path)
    ingest.add_argument("--title")
    ingest.add_argument("--link")
    args = parser.parse_args()
    try:
        settings = Settings.load()
        check_audio()
        if args.action == "check":
            asyncio.run(check())
            return
        settings.root.mkdir(parents=True, exist_ok=True)
        with single_writer(settings.root):
            if args.action == "import":
                import_file(settings, args)
            else:
                setup_logging(settings)
                asyncio.run(run(settings))
    except (ValueError, discord.LoginFailure) as exc:
        message = (
            "Discord 登录失败，请核对令牌。" if isinstance(exc, discord.LoginFailure) else str(exc)
        )
        print(message, file=sys.stderr)
        sys.exit(2)
    except Exception as exc:
        # Network exceptions may carry signed URLs. Never print request headers or bodies.
        logging.getLogger(__name__).error("Startup failed (%s)", type(exc).__name__)
        print(f"运行失败 ({type(exc).__name__})", file=sys.stderr)
        sys.exit(1)


if __name__ == "__main__":
    main()
