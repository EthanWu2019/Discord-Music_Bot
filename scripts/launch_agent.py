"""Manage the current checkout's own macOS user service. Never embed the token in a plist."""

from __future__ import annotations

import argparse
import os
import plistlib
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
LABEL = "io.github.discord-music-bot"
PLIST = Path.home() / "Library" / "LaunchAgents" / (LABEL + ".plist")
DOMAIN = f"gui/{os.getuid()}"
TARGET = f"{DOMAIN}/{LABEL}"


def launchctl(*args: str, check: bool = True):
    return subprocess.run(["/bin/launchctl", *args], text=True, capture_output=True, check=check)


def running() -> bool:
    return launchctl("print", TARGET, check=False).returncode == 0


def verify_owner() -> None:
    if PLIST.is_symlink() or not PLIST.is_file():
        raise SystemExit("未安装该项目的启动项。")
    saved = plistlib.loads(PLIST.read_bytes())
    if saved.get("Label") != LABEL or saved.get("WorkingDirectory") != str(ROOT):
        raise SystemExit("同名启动项来自其他项目，已取消操作。")


def install(env: Path, logs: Path):
    python = ROOT / ".venv" / "bin" / "python"
    if not python.is_file() or not env.is_file():
        raise SystemExit("请先安装独立 .venv 并创建配置文件。")
    if (env.stat().st_mode & 0o077) or env.stat().st_uid != os.getuid():
        raise SystemExit("配置文件应归当前用户所有，权限设为 600。")
    if PLIST.exists() or running():
        raise SystemExit("已有同名启动项。使用 status 核对，更新代码后使用 restart。")
    logs.mkdir(parents=True, mode=0o700, exist_ok=True)
    PLIST.parent.mkdir(parents=True, exist_ok=True)
    spec = {
        "Label": LABEL,
        "ProgramArguments": [str(python), "-B", "-m", "musicbot", "run"],
        "WorkingDirectory": str(ROOT),
        "EnvironmentVariables": {
            "MUSIC_ENV_FILE": str(env.resolve()),
            "PATH": "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin",
        },
        "RunAtLoad": True,
        "KeepAlive": {"SuccessfulExit": False},
        "ThrottleInterval": 40,
        "ProcessType": "Background",
        "ExitTimeOut": 25,
        "Umask": 0o077,
        "StandardOutPath": str(logs.resolve() / "stdout.log"),
        "StandardErrorPath": str(logs.resolve() / "stderr.log"),
    }
    with PLIST.open("xb") as f:
        plistlib.dump(spec, f)
    launchctl("bootstrap", DOMAIN, str(PLIST))
    print(f"Installed {LABEL}")


def main():
    if sys.platform != "darwin":
        raise SystemExit("此管理工具仅适用于 macOS。")
    os.umask(0o077)
    p = argparse.ArgumentParser()
    p.add_argument("action", choices=["install", "start", "stop", "restart", "status", "uninstall"])
    p.add_argument("--env-file", type=Path, default=ROOT / ".env")
    p.add_argument("--log-dir", type=Path, default=ROOT / "logs")
    args = p.parse_args()
    if args.action == "install":
        install(args.env_file, args.log_dir)
        return
    verify_owner()
    live = running()
    if args.action == "status":
        if not live:
            print(f"{LABEL} stopped")
            return
        print(LABEL)
        for line in launchctl("print", TARGET).stdout.splitlines():
            if line.startswith(("\tstate = ", "\tpid = ", "\truns = ", "\tlast exit code = ")):
                print(line.strip())
    elif args.action in ("stop", "uninstall"):
        if live:
            launchctl("bootout", TARGET)
        if args.action == "uninstall":
            PLIST.unlink()
    elif not live:
        launchctl("bootstrap", DOMAIN, str(PLIST))
    elif args.action == "restart":
        launchctl("kickstart", "-k", TARGET)
    else:
        launchctl("kickstart", TARGET)


if __name__ == "__main__":
    try:
        main()
    except subprocess.CalledProcessError as exc:
        raise SystemExit(exc.stderr.strip() or "launchctl 操作失败。") from None
