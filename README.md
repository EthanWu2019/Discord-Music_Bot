# Discord 听歌机器人

加入普通语音频道，选中 `/play` 后直接粘贴单曲链接或输入歌名。不同 Discord 服务器可以同时播放，各自拥有独立的曲库、歌单和队列。播放结束、停止或暂停满 **20 分钟** 后，机器人默认自动离开。

B站、Spotify、YouTube 和 SoundCloud 的单曲链接可以混合收藏。播放时使用你上传、导入或通过[音源接口](docs/providers.md)匹配的授权音频。授权曲库里没有对应音频时，可以开启从平台获取公开音频：B站、YouTube 和 SoundCloud 的公开音轨，以及 Spotify 官方 embed 页发布的短预览。该能力**默认关闭**，开启方式见[音源接口](docs/providers.md)。

## 在自己的主机上运行

### 1. 准备 Discord 应用

在 [Discord Developer Portal](https://discord.com/developers/applications) 创建应用，进入 **Bot** 页面获取机器人令牌，在 **General Information** 查看 Application ID。请把令牌保存在本机的私有配置中，不要写入代码、Git 或邀请链接。

使用 Discord 网关接收指令，请将 **Interactions Endpoint URL** 留空。无需启用特权 Intents。在安装设置中启用 **Guild Install**。选择 [OAuth2 授权范围](https://docs.discord.com/developers/topics/oauth2) `bot` 和 `applications.commands`，按下表授予[频道权限](https://docs.discord.com/developers/topics/permissions)。合计权限值为 `3165184`，无需管理员权限。

| 使用位置 | 机器人需要的权限 |
| --- | --- |
| 发布播放卡片的文字频道 | 查看频道、发送消息、嵌入链接 |
| 播放音乐的语音频道 | 查看频道、连接、说话 |

在 **Installation → Default Install Settings → Guild Install** 保存这两项授权范围及上表权限。若服务器里能使用 `/play`，但成员列表里没有机器人，可能只安装了应用命令。请有「管理服务器」权限的成员通过下面的链接重新授权，确认选择「添加到服务器」。将 `YOUR_APPLICATION_ID` 换成自己的应用 ID，每个目标服务器都要邀请一次。

```text
https://discord.com/oauth2/authorize?client_id=YOUR_APPLICATION_ID&scope=bot%20applications.commands&permissions=3165184&integration_type=0
```

### 2. 安装和配置

以下命令适用于 macOS 和 Linux。先安装 Git、[uv](https://docs.astral.sh/uv/getting-started/installation/) 与 FFmpeg。建议使用支持 `fd` 协议和 `libopus` 编码器的 FFmpeg 7 或 8。macOS 安装了 Homebrew 时可执行 `brew install git uv ffmpeg`。

用运行服务的普通用户执行下列命令。项目依赖安装到本目录的 `.venv`。

```bash
umask 077
mkdir -p "$HOME/Services"
cd "$HOME/Services"
git clone https://github.com/EthanWu2019/Discord-Music_Bot.git
cd Discord-Music_Bot
uv venv --python 3.12
uv sync --frozen --no-dev
cp .env.example .env
chmod 600 .env
```

编辑 `.env`，把 **Bot 令牌** 填到 `DISCORD_TOKEN`。可选填同一应用的数字 `DISCORD_APPLICATION_ID`。不要把公钥或 Client Secret 填到令牌字段。已有配置时请保留原文件，不要再次复制模板。

**可选的 Spotify 歌名搜索**　要让机器人按歌名搜 Spotify，请在 [Spotify 开发者后台](https://developer.spotify.com/dashboard) 获取应用的 Client ID 和 Client Secret。按照官方 [Client Credentials 流程](https://developer.spotify.com/documentation/web-api/tutorials/client-credentials-flow)，将这两项分别填入同一份私有配置的 `SPOTIFY_CLIENT_ID` 和 `SPOTIFY_CLIENT_SECRET`。可用 `SPOTIFY_MARKET` 指定搜索地区，默认 `US`。不要把凭据写进仓库或发到 Discord。

搜索只返回歌曲信息，不提供完整音轨，也不会延长试听时间。无需配置 Spotify 凭据即可使用链接、曲库编号和本地附件。

### 3. 启动并试音

在仓库根目录执行离线检查，看到 `OK` 后启动前台进程。只有 `run` 会使用令牌登录 Discord。

```bash
.venv/bin/python -m musicbot check
.venv/bin/python -m musicbot run
```

在 Discord 服务器的文字频道输入 `/help`。加入普通语音频道，在队列为空时执行 `/soundcheck`。语音连接就绪后，7 秒内会响四声。确认听到后，选中 `/play`，在第一格选「上传本地音频」，再用 `audio` 附上一段有权播放的音频。执行 `/now` 和 `/queue` 检查播放状态。用 `/leave` 立即退出。

如需单独保存配置，可在运行命令前执行 `export MUSIC_ENV_FILE="$HOME/.config/discord-music/bot.env"`。先在该位置放好配置文件，并将其权限设为 `600`。后台服务需要单独指定相同的环境变量。

## 在 Discord 点歌

`/play` 的第一格「歌名或链接」必填。下表用 `/play #12` 表示选中指令后在第一格输入 `#12`，无需再选 `query`。这里的 `#12` 是曲库返回的歌曲编号，歌单里的 `position` 则是从 1 开始的排列序号。

| 指令 | 操作 |
| --- | --- |
| `/play 单曲链接` | 加入你的语音频道并排队。B 站可直接粘贴整段 `【标题】 链接`。YouTube 可用地址栏网址、分享链接或 Shorts 链接。 |
| `/play 歌名` | 默认在 Spotify 搜索。可加上歌手名帮助区分同名歌曲。 |
| `/play #12` | 直接点本服务器曲库中的第 12 号歌曲。 |
| `/play 上传本地音频 audio:文件` | 入库并播放。第一格选「上传本地音频」会沿用文件名，也可填自定义歌名或要绑定的链接。`/play` 不再单列 `title`。 |
| `/upload audio:文件 link:单曲链接` | 只入库。`link` 和 `title` 都可以省略。 |
| `/library keyword:关键词` | 搜索本服务器曲库。省略关键词可查看最近入库的歌曲。 |
| `/bind query:#12 link:单曲链接` | 将库内音频绑定到另一个平台链接，无需再次上传。 |
| `/now`、`/queue` | 打开仅自己可见的播放卡片，或查看当前队列。 |
| `/pause`、`/resume`、`/skip` | 暂停、继续、切到下一首。 |
| `/shuffle`、`/clear` | 打乱或清空等待队列，保留当前歌曲。 |
| `/stop`、`/leave` | 两者都停止并清空队列。前者留在频道等待点歌，后者立即退出。 |
| `/help`、`/soundcheck` | 查看帮助或在空闲时试音。 |

输入时的自动补全仅查询本服曲库。选中本服候选会填入编号。直接提交歌名时，机器人优先查 Spotify。若未配置搜索、服务暂时不可用或没有结果，机器人会尝试匹配本服曲库。两边都找不到时，可点「在 Spotify 搜索」并将找到的单曲链接贴回 `/play`。

同一服务器一次只能使用一个普通语音频道。播放或暂停期间，请先加入机器人所在的频道再点歌或控制播放。空闲时在另一个频道点歌，机器人会移过去。每个服务器最多排队 200 首，包含当前歌曲。

### 播放卡片

在同一个文字频道连续播放时，机器人在原消息里更新曲名、封面、作者、来源、点播人和进度。点蓝色曲名可打开原链接。拿不到封面时使用默认唱片。进度按播放文件的实际时长计算，约每 6 秒刷新，暂停期间冻结。用 `/now` 打开的个人卡片可以手动刷新。

| 按钮 | 操作 |
| --- | --- |
| 循环 | 在关闭、单曲循环和队列循环之间切换。队列结束时恢复关闭。 |
| 上一首 | 回到本次播放的上一首，当前歌曲排在它后面。最多保留最近 50 首历史。 |
| 暂停、继续 | 暂停或恢复当前歌曲。 |
| 下一首 | 跳过当前歌曲。队列循环时，有其他待播歌曲就把当前歌曲放到队尾。 |
| 队列 | 仅自己可见的队列快照，每 10 首一页。 |
| 刷新 | 立即请求更新卡片。 |
| 移除 | 从本次队列移除当前条目并切歌，即使开启循环也不再回放该条目。曲库、歌单和重复点播的其他条目保留。 |

播放控制只对同一语音频道的成员生效。切歌后，旧卡片上的延迟操作不会作用到下一首。

**可选的薄荷色图标**　在私有配置中填好 `DISCORD_APPLICATION_ID` 和 `DISCORD_TOKEN`，然后在仓库根目录执行下列命令。安装脚本仅补齐此应用缺少的图标，无需服务器表情管理权限。安装后重启服务。未安装时使用标准符号。

```bash
.venv/bin/python -m scripts.install_player_icons
.venv/bin/python -m scripts.install_player_icons --apply
```

### 一起维护混合歌单

1. `/playlist create name:夜间电台` 创建共享歌单。
2. `/playlist add name:夜间电台 query:#12` 加入库内歌曲。其他成员也可以使用同一条指令，把 `query` 换成本服曲库的歌名或任一受支持平台的单曲链接。
3. `/playlist list` 查看所有歌单，`/playlist show name:夜间电台` 查看歌曲和绑定状态。列表类指令可用 `page` 翻页，每页 10 项。
4. 遇到「待绑定」，用 `/upload` 的 `link` 或 `/bind` 补齐音频。短链接不会自动展开，绑定时请使用收藏时的同一条短链接。
5. `/playlist play name:夜间电台` 按顺序加入队列，跳过待绑定项。默认取前 200 条。可指定 `start:201 count:50` 选取第 201 至 250 首。

歌单创建者或拥有「管理服务器」权限的成员可以用 `/playlist remove name:夜间电台 position:2` 移除第 2 首，或用 `/playlist delete name:夜间电台 confirm:夜间电台` 删除歌单。两种操作都会保留曲库文件。

### 从主机导入音频

**先停止服务。** 在 Discord 客户端开启开发者模式，右键目标服务器并复制服务器 ID。将下面的 `YOUR_NUMERIC_GUILD_ID` 换成该数字，填写自己的文件路径和单曲链接。`--title` 和 `--link` 可省略。

```bash
.venv/bin/python -m musicbot import \
  --guild YOUR_NUMERIC_GUILD_ID \
  --file "/path/to/audio.flac" \
  --title "我的录音" \
  --link "对应的单曲链接"
```

导入命令和后台进程应使用同一份配置和数据目录。看到「已导入」及歌曲编号后，重新启动服务，在该服务器执行 `/library` 确认，再用 `/play` 点歌。

## 后台运行

用 `Ctrl+C` 停止前台进程，再选用下列一种方式。一个机器人令牌只启动一个实例。

### macOS

在仓库根目录执行 `.venv/bin/python scripts/launch_agent.py install` 安装并启动当前用户的登录启动项。默认从仓库读取 `.env`。使用外置配置时，在安装命令末尾追加 `--env-file "$MUSIC_ENV_FILE"`。启动输出位于 `logs/`，运行日志默认位于 `data/logs/bot.log`。

| 操作 | 命令 |
| --- | --- |
| 查询 | `.venv/bin/python scripts/launch_agent.py status` |
| 启动 | `.venv/bin/python scripts/launch_agent.py start` |
| 停止 | `.venv/bin/python scripts/launch_agent.py stop` |
| 重启 | `.venv/bin/python scripts/launch_agent.py restart` |
| 卸载启动项 | `.venv/bin/python scripts/launch_agent.py uninstall` |

### Linux

以运行机器人的普通用户执行 `mkdir -p ~/.config/systemd/user`，再创建 `~/.config/systemd/user/discord-music.service`。以下[用户服务](https://www.freedesktop.org/software/systemd/man/latest/systemd.unit.html)示例假设仓库位于该用户的 `~/Services/Discord-Music_Bot`。如果安装在别处，请同步修改两个路径。运行用户需要能读取配置、执行 Python 和 FFmpeg、写入数据目录。

```ini
[Unit]
Description=Discord voice playback

[Service]
Type=simple
WorkingDirectory=%h/Services/Discord-Music_Bot
ExecStart=%h/Services/Discord-Music_Bot/.venv/bin/python -m musicbot run
Environment=PATH=/usr/local/bin:/usr/bin:/bin
# 使用外置配置时，取消下一行注释并核对路径
# Environment=MUSIC_ENV_FILE=%h/.config/discord-music/bot.env
UMask=0077
NoNewPrivileges=yes
Restart=on-failure
RestartSec=10

[Install]
WantedBy=default.target
```

```bash
systemctl --user daemon-reload
systemctl --user enable --now discord-music.service
systemctl --user status discord-music.service
journalctl --user -u discord-music.service -n 50
```

日常管理可用 `systemctl --user start discord-music.service`，将 `start` 换成 `stop` 或 `restart` 即可停止或重启。需要开机后无需登录也能运行时，可为服务用户[开启 lingering](https://www.freedesktop.org/software/systemd/man/latest/loginctl.html)，执行 `loginctl enable-linger "$USER"`。

## 配置与维护

修改配置后重启服务。单个附件上限为 100 MiB，同时受 Discord 实际上传限制约束。

| 配置项 | 默认值 | 用途 |
| --- | --- | --- |
| `IDLE_SECONDS` | `1200` | 队列播完、停止或持续暂停后自动退出的秒数。 |
| `BUFFER_SECONDS` | `8` | 本地音频预读秒数。主机到 Discord 的网络中断仍可能影响收听。 |
| `MAX_TRACK_SECONDS` | `1200` | 单首音频最大时长，单位为秒。 |
| `GUILD_STORAGE_MB` | `1024` | 每个服务器的音频存储额度，单位为 MiB。 |
| `PLATFORM_STORAGE_MB` | `512` | 每个服务器的平台下载缓存额度，单位为 MiB。与上传曲库分开。 |
| `MUSIC_DATA_DIR` | `./data` | 曲库、歌单和音频目录。可使用独立的绝对路径。 |
| `FETCH_TITLES` | `1` | 尝试查询公开标题。设为 `0` 可关闭。 |
| `FETCH_PLATFORM` | `0` | 设为 `1` 时从平台获取公开音频。默认关闭，详见[音源接口](docs/providers.md)。 |
| `SPOTIFY_CLIENT_ID` | 空 | Spotify 应用的 Client ID。两项凭据齐全才启用歌名搜索。 |
| `SPOTIFY_CLIENT_SECRET` | 空 | Spotify 应用的 Client Secret。只保存在私有配置中。 |
| `SPOTIFY_MARKET` | `US` | 搜索使用的两字母地区代码。 |

- **更新与备份**　停止服务，备份整个数据目录和私有配置。执行 `git pull --ff-only`、`uv sync --frozen --no-dev` 和 `.venv/bin/python -m musicbot check`，通过后重新启动。曲库和歌单会保留，当前播放队列不会跨重启保留。
- **回退到旧版本**　停止服务后，在代码目录执行 `git switch --detach <旧版本号>`，再用该版本的锁文件执行 `uv sync --frozen --no-dev`，确认 `.venv/bin/python -m musicbot check` 通过后重新启动。注意 `git merge --ff-only <旧版本号>` **不能**用来回退，Git 只会提示 `Already up to date.`。长期回退请改用 `git revert` 生成新提交。
- **查看日志**　运行日志保存在数据目录下的 `logs/bot.log`。默认可执行 `tail -n 50 data/logs/bot.log` 查看近期记录。
- **首播等待较长**　查看 `Play request` 和 `Playback startup` 两类日志，区分查歌、加入频道、排队和准备音频的时间。各项以毫秒计，详见[首播耗时](docs/providers.md#首播耗时)。
- **看不到指令**　确认已安装到目标服务器，成员有「使用应用程序命令」权限。检查服务日志中是否有登录或同步错误。
- **机器人在线但听不到声音**　检查频道覆盖权限、服务器静音状态、主机的出站 UDP 和 FFmpeg 检查结果，再在空闲频道执行 `/soundcheck`。
