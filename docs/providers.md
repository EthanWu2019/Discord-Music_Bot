# 接入四个平台的音源

要接入已有授权曲库，先看 [Provider 接口](../musicbot/providers/base.py)。四个平台都已经注册，默认使用同一套曲库匹配逻辑。只改一个平台时，在下表对应的类里重写 `resolve_audio()` 即可。点歌、歌单、语音连接和播放控制共用同一条处理流程。

| 平台 | 模块及类 | `request.ref.source_id` |
| --- | --- | --- |
| B站 | [bilibili.py](../musicbot/providers/bilibili.py) · `BilibiliProvider` | BV 号或 av 号。第 2 P 起保留 `?p=2` 等分 P 信息。 |
| Spotify | [spotify.py](../musicbot/providers/spotify.py) · `SpotifyProvider` | 22 位单曲 ID，兼容地区和嵌入链接。 |
| YouTube | [youtube.py](../musicbot/providers/youtube.py) · `YouTubeProvider` | 11 位视频 ID，兼容 YouTube Music、youtu.be、Shorts、embed 和 live 链接。 |
| SoundCloud | [soundcloud.py](../musicbot/providers/soundcloud.py) · `SoundCloudProvider` | 转为小写的 `artist/track`。拒绝带私密分享令牌的链接。 |

`b23.tv` 和 `on.soundcloud.com` 的短链单独保存，标识为 `short:<分享码>`，不会访问重定向地址。长链和短链可分别指向同一份音频。

## 解析点歌输入

选中 `/play` 后，直接在必填的「歌名或链接」一格输入内容。以下输入只定位一首歌曲。

| 输入示例 | 识别结果 |
| --- | --- |
| `【现场版】 https://www.bilibili.com/video/BV1234abcdEF/?share_source=copy_web&p=2` | 识别第 2 P，丢弃分享跟踪参数。分享标题可用于本次显示，不会改写已保存的曲名。 |
| `www.youtube.com/watch?list=example&v=a_12-bCDEfg&index=2&t=60s` | 识别地址栏中的视频 ID，和 `https://youtu.be/a_12-bCDEfg` 对应同一条记录。不会导入整个播放列表或跳到指定时间。 |
| `#12` | 直接从本服曲库取第 12 号条目。 |

每次只接受一个明确的单曲链接。多个网址、重复的视频 ID 参数或无法识别的网址会被拒绝。附带 `audio` 时，第一格可以填歌名、填用于绑定的链接，或选择「上传本地音频」以沿用文件名。

### Spotify 歌名搜索

只有提交 `/play` 的纯歌名时才会调用 [Spotify 搜索模块](../musicbot/spotify_search.py)。自动补全、本服编号、附件和单曲链接均不触发歌名搜索。`/playlist add` 仍按本服歌名、编号或链接入库。

在服务读取的私有 `.env` 或 `MUSIC_ENV_FILE` 指向的文件中填写 `SPOTIFY_CLIENT_ID` 与 `SPOTIFY_CLIENT_SECRET`，保存后重启。凭据来自同一个 Spotify 应用，使用官方 [Client Credentials 流程](https://developer.spotify.com/documentation/web-api/tutorials/client-credentials-flow)。应用访问令牌只缓存在进程内。`SPOTIFY_MARKET` 接受两字母地区代码，默认 `US`。

搜索最多请求 5 个单曲候选，按返回顺序取第一个符合条件的条目。机器人从单曲 ID 构造规范链接，用曲名和歌手作显示标题，再走已有的曲库匹配流程。搜索权限只用于元数据，不能解锁音频或延长预览。`FETCH_TITLES` 控制链接的标题查询，`FETCH_PLATFORM` 控制平台音频获取，这两项与歌名搜索独立。

未配置凭据、查询失败或搜索无结果时，会回到本服曲库查找同名或包含该名称的歌曲。若有多个匹配项且无法唯一确定，请选曲库编号。若本服也没有匹配项，机器人会显示「在 Spotify 搜索」按钮，用户可在网页找到单曲后粘贴链接。

## 从平台获取公开音频

授权曲库里没有对应音频时，机器人可以直接抓取平台公开提供的音频。抓取只发生在轮到该曲播放的那一刻，不在匹配阶段，因此队列里其他歌曲不受影响，一个条目失败也不会卡住整队。

**这项能力默认关闭。** 现有部署升级后行为不变，只有把 `FETCH_PLATFORM` 设为 `1` 才会启用。启用前请先读完本节。

| 平台 | 可获取的内容 |
| --- | --- |
| B站 | 公开视频的音频流，支持 `?p=` 分 P。 |
| YouTube | 公开视频的音频流。 |
| SoundCloud | 公开单曲的音频流。 |
| Spotify | 仅官方 embed 页发布的约 30 秒预览片段。 |

抓取器只收到由平台标识重建出的地址和一套固定参数，Discord 消息无法决定主机、命令、输出路径或格式过滤器，全程不使用 shell，也不使用任何登录、Cookie 或账号令牌。平台在元数据中标记为私密、会员或付费的内容会在传输音频之前被拒绝，直播同样被拒绝。短链需要跟随跳转才能确定目标，因此不参与抓取。

平台自身可能改变接口或加入限制，这类内容可能抓取失败。抓取失败只跳过该曲，不影响其余歌曲。

Spotify 没有公开的完整音轨，只有官方发布的短预览。预览不存在时该曲保持待绑定。

抓取到的文件先落在数据目录下的临时目录，再交给和上传完全相同的 FFmpeg 流程转码为 Opus，按内容哈希存入本服独立的 `platform` 缓存。该缓存有自己的额度（`PLATFORM_STORAGE_MB`），超限时只清理其中可重新下载的条目，不占用上传曲库的空间，也不会删除你上传的文件。

平台暂时无法回答时，播放器跳过当前曲目并提示稍后重试。用户切歌或取消时，播放器不会发送失败通知。其他错误使用固定提示，不会把异常原文或地址发送到频道。

Spotify 的不可用记录按服务器和曲目标识区分，在内存中保留一小时，所有服务器合计最多 512 条。空响应、过大或不完整的响应，以及用户取消都不会写入这份记录。同一首歌在其他服务器上仍可独立判断。

把 `FETCH_PLATFORM` 设为 `0` 可以关闭抓取，只使用授权曲库里的音频。

## 先用自有录音跑通

不改代码也能试。使用 `/upload` 上传自己的录音并记下曲库编号，或者把有权播放的音频放在服务器专属目录。以下示例使用默认数据目录 `data`，把 `123456789` 换成 Discord 服务器 ID。配置了 `MUSIC_DATA_DIR` 时使用该目录。

```text
data/
└── sources/
    ├── 123456789.json
    └── 123456789/
        ├── 现场录音.wav
        └── 排练.flac
```

`123456789.json` 使用 UTF-8 编码，最大 1 MiB。以下链接、编号和文件名都是示例，可只保留要测试的一行。

```json
{
  "https://www.bilibili.com/video/BV1234abcdEF?p=2": {"file": "现场录音.wav"},
  "https://open.spotify.com/track/abcdefghijklmnopqrstuv": 12,
  "https://youtu.be/a_12-bCDEfg": 12,
  "https://soundcloud.com/sample-artist/sample-track": {"file": "排练.flac"}
}
```

- 数字 `12` 对应本服务器 `/library` 里的 `#12`，必须是已有音频的曲目。多个链接可以共用它。
- `file` 是专属目录内的文件名。仅放入允许该服务器成员收听的文件。支持 WAV、FLAC、MP3、M4A、Opus 等格式。单文件上限 100 MiB。不能填写 URL、子目录、绝对路径、隐藏文件或符号链接。
- 用 `/play` 的「歌名或链接」一格粘贴对应的单曲链接，或用 `/playlist add` 验证。只想离线测试时，按下方命令运行测试套件，无需 Discord 令牌。
- 修改映射后下次查询生效，无需重启。已入队的歌曲保留入队时的选择。文件模式在轮到该曲时重新打开源文件，文件已移除就跳过。已开始播放的歌曲可用 `/skip` 停止。
- 目录和索引保存在私有数据目录。不要把真实曲库、服务器配置或凭据提交到公开仓库。

## 接口约定

[注册表](../musicbot/providers/registry.py) 根据完整域名选择平台。平台类提供这几个方法。

| 方法 | 职责 |
| --- | --- |
| `parse(url, params) -> Reference` | 离线校验并规范化单曲链接。无效链接抛出 `ValueError`。用规范链接再解析一次应得到相同结果。 |
| `title_request(ref) -> TitleRequest \| None` | 可选的公开标题查询。仅使用固定的 HTTPS 元数据端点。客户端只读取最多 64 KiB 的 JSON，不跟随跳转，超时 3.5 秒。设置 `FETCH_TITLES=0` 可关闭。 |
| `async resolve_audio(request, catalog) -> AudioMatch \| None` | 按服务器和平台标识查找授权音频。默认先调用 `catalog.lookup(request)`，找不到且平台能提供公开音频时返回平台抓取。 |
| `can_fetch(ref) -> bool` | 该平台能否为此标识提供公开音频。默认 `False`。 |
| `remember(ref, available) -> None` | 记录一次尝试的结果，让状态保持诚实。默认空实现。 |
| `async fetch_audio(ref, destination, *, cancelled=None, client=None) -> RemoteAudio \| None` | 把公开音频下载到调用方提供的目录。没有公开音频时返回 `None`。 |

`AudioRequest` 包含 `guild_id` 和 `ref`。后者提供 `key`、`platform`、`source_id`、规范化 `url` 和备用 `title`。请用 `(guild_id, ref.key, ref.source_id)` 做索引，避免不同服务器或平台之间混用歌曲。每批请求共享一份当前服务器的只读 `Catalog`。

**返回值有四种。**

- `LibraryMatch(request.guild_id, track_id)` 指向已入库的本服歌曲。
- `LibraryFile(request.guild_id, name)` 指向本服专用目录的一份授权文件。机器人检查归属、大小与文件类型，播放前用 FFmpeg 转码并预读 Opus。相同内容复用缓存，转码结果计入本服额度。
- `PlatformAudio(request.guild_id, ref)` 表示可以从平台获取公开音频。播放前才下载，失败只跳过该曲。
- `None` 保留待绑定状态。用户可以继续收藏链接，之后用 `/upload` 或 `/bind` 补齐。

授权曲库始终优先于平台抓取。覆盖 `resolve_audio()` 时请保留这个顺序。

抓取结果必须自证：返回的 `RemoteAudio` 的 `reference` 必须与请求一致，`path` 必须位于本次传入的目录内。两者不符一律拒绝，转码不会被调用。

例如，下面的类优先读取运维配置，再按已有授权录音的索引查找文件。示例中的字典只包含虚构数据。

```python
from musicbot.providers import AudioMatch, AudioRequest, Catalog, LibraryFile
from musicbot.providers.youtube import YouTubeProvider


class RecordingIndex(YouTubeProvider):
    files = {(123456789, "youtube", "a_12-bCDEfg"): "排练.flac"}

    async def resolve_audio(self, request: AudioRequest, catalog: Catalog) -> AudioMatch | None:
        match = catalog.lookup(request)
        if match is not None:
            return match
        key = (request.guild_id, request.ref.key, request.ref.source_id)
        name = self.files.get(key)
        return LibraryFile(request.guild_id, name) if name else None
```

若使用子类，在 `DEFAULT_PROVIDERS` 中用子类实例替换原实例，避免重复注册。若直接在对应的平台类中实现该方法，注册表无需改动。新增平台时才需要声明新的 `key`、`label` 和 `hosts`。平台代码随机器人进程运行，请只加载经过审查的代码。

## 调用时机和失败处理

- [Ingest](../musicbot/ingest.py) 负责单曲和标题。[AudioResolver](../musicbot/resolution.py) 为单曲、歌单和曲库列表统一匹配音频。显式上传或绑定优先，匹配不会改写数据库中的原链接、曲目编号和歌单顺序。
- 同一批里的重复链接只查一次，重复点歌照常保留。每个平台最多同时查 8 条，整批匹配共享 3 秒期限，包含等待并发名额的时间。查询应使用可取消的异步调用，阻塞操作移到工作线程。不要吞掉 `CancelledError`。
- 匹配阶段只判断能否获取，不下载。跨服引用、无效结果、查询异常或超时仅影响相关条目。整批都无法播放时会提示补齐音频。
- 匹配时比较的是完整的规范化引用，只有平台标识相同但指向另一首歌的结果会被拒绝。批量解析中如果某条记录消失，该条目保留自己的编号并清空媒体字段，不会让相邻歌曲顶替它的位置。
- `/library` 和 `/playlist show` 只匹配当前页。轮到该曲播放时，[播放器](../musicbot/player.py) 才调用 `Ingest.prepare_asset()` 或 `Ingest.prepare_stream()`。切歌后迟到的结果不会插播。无需在平台模块里操作 Discord、FFmpeg 或队列。
- 同一服务器只有一首当前曲目。跳过、停止或离开时，播放器取消旧请求。只要还有空闲名额，下一首就可以开始准备，无需等待旧请求的网络操作返回。
- 单次请求进入准备流程后，等待平台响应的时限为 180 秒。每个机器人实例最多同时准备 4 个平台请求。阻塞式后台任务另有全进程 4 个名额，超时后仍在运行的线程直到退出才归还名额。已过期的等待者不能开始新的工作。
- 每次请求使用独立的临时目录。转码开始后若发生取消，输入文件会保留到编码线程退出。发布时在锁内按替换后的实际用量计算空间，单首超过额度直接拒绝。需要回收空间时，先暂存最旧的平台缓存，取消或替换失败时恢复。上传库不参与自动回收。

## 卡片上的曲目信息

播放卡片在后台补齐作者与封面。优先使用搜歌或标题查询已经返回的信息。如果公开标题接口不可用，播放准备完成后可从已校验的同一条目补齐缺失的显示字段。这个过程不额外请求媒体，不覆盖本地曲名，也不把原始响应写入数据库。封面仅允许对应平台的图片域名，展示时去掉查询参数。设为 `FETCH_TITLES=0` 可关闭这项补全。

显示缓存按服务器和规范链接区分，最多 512 条。正常结果保留 30 分钟，未取得任何信息时保留 30 秒。进度取自本地播放文件的 Opus 采样位置，暂停和临时补静音时不会增加。每个服务器独立更新卡片，切换点歌文字频道时，原卡片会结束显示并收起按钮。

## 首播耗时

在数据目录的 `logs/bot.log` 中查看 `Play request` 和 `Playback startup`。前者记录 `/play` 入队前的 `lookup_ms`，包括本次查歌、解析或处理附件所用的时间。后者在成功把音频交给 Discord 播放器时记录下表各阶段，单位为毫秒。音频准备失败时，`Playback preparation failed` 单独记录加入频道、排队和准备音频的耗时。

| 字段 | 计时范围 |
| --- | --- |
| `admission_ms` | 进入播放器到开始连接语音频道前的校验和等待。 |
| `join_ms` | 加入或移动语音频道。复用现有连接时为 0，同批歌单只计入第一首。 |
| `queue_ms` | 从入队到开始准备本曲，可能包括前面几首歌的播放时间。 |
| `prepare_ms` | 准备本曲音频，包括按需读取来源和转码。 |
| `prefetch_wait_ms`、`prefetch_ms` | 分别是等待本服预读任务空闲和预读本地 Opus 包的时间。 |
| `ready_ms` | 预读完成后仍需等待语音连接就绪的时间。 |
| `handoff_ms` | 从确认就绪到调用本地 Discord 播放器并返回。 |
| `total_ms` | 上述阶段之和。包含排队，不含 `lookup_ms`、网络传输和收听端播放延迟。 |

首次尝试标为 `retry=0`。连接中断后重试会重新计时，标为 `retry=1`。排查首播时可在空队列中单独点一首，先看 `prepare_ms`、`join_ms` 和 `ready_ms`。默认预读 8 秒音频指预读的内容长度，读取本地文件通常无需等待 8 秒。新连接的 400 毫秒稳定等待可与音频准备重叠，前提是语音连接和会话保持就绪且未切换。

## 离线验证

在仓库根目录安装开发依赖，再运行下面的命令。测试使用临时曲库、模拟请求和本地生成的测试信号。

```bash
uv sync --locked --python 3.12
.venv/bin/python -m pytest -q tests/test_providers.py tests/test_provider_files.py tests/test_platform_fetch.py tests/test_commands.py tests/test_player.py
.venv/bin/python -m pytest -q tests/test_play_input.py tests/test_shared_links.py tests/test_spotify_search.py tests/test_startup_timing.py
.venv/bin/python -m pytest -q
.venv/bin/ruff check musicbot scripts tests
.venv/bin/ruff format --check musicbot scripts tests
.venv/bin/python -m musicbot check
```
