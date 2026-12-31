"""Install the optional, app-owned playback icons. Never touch a server's emoji set."""

import argparse
import asyncio
from pathlib import Path

import discord

from musicbot.config import Settings


def load_images() -> dict[str, bytes]:
    folder = Path(__file__).resolve().parents[1] / "assets" / "panel"
    images = {file.stem: file.read_bytes() for file in sorted(folder.glob("np_*.png"))}
    if not images or any(len(body) > 256 * 1024 for body in images.values()):
        raise SystemExit("请检查 assets/panel 下的图标。")
    return images


async def main(apply: bool) -> None:
    settings = Settings.load()
    if not settings.application_id or not settings.token:
        raise SystemExit("请先在私有配置中设置 DISCORD_APPLICATION_ID 和 DISCORD_TOKEN。")
    images = await asyncio.to_thread(load_images)
    async with discord.Client(intents=discord.Intents.none()) as client:
        await client.login(settings.token)
        if client.application_id != settings.application_id:
            raise SystemExit("应用 ID 与令牌不匹配，已取消。")
        existing = {emoji.name for emoji in await client.fetch_application_emojis()}
        missing = sorted(images.keys() - existing)
        print(f"播放图标共 {len(images)} 个，还需安装 {len(missing)} 个。", flush=True)
        if not missing:
            return
        if not apply:
            print("此为只读检查。加上 --apply 安装缺少的图标。")
            return
        for name in missing:
            await client.create_application_emoji(name=name, image=images[name])
            print(f"已添加 {name}", flush=True)
        installed = {emoji.name for emoji in await client.fetch_application_emojis()}
        if images.keys() - installed:
            raise SystemExit("部分应用图标尚未同步，请稍后重新运行。")
        print("已回读确认全部图标。重启机器人即可生效。")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--apply", action="store_true")
    try:
        asyncio.run(main(parser.parse_args().apply))
    except discord.HTTPException as exc:
        raise SystemExit(f"Discord API 错误 {exc.status}，已安装的图标会保留。") from None
    except Exception as exc:
        raise SystemExit(f"未完成图标安装 ({type(exc).__name__})。") from None
