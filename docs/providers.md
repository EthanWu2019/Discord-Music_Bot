# 接入四个平台的音源

要接入已有授权曲库，先看 [Provider 接口](../musicbot/providers/base.py)。四个平台都已经注册，默认使用同一套曲库匹配逻辑。只改一个平台时，在下表对应的类里重写 `resolve_audio()` 即可。点歌、歌单、语音连接和播放控制共用同一条处理流程。

| 平台 | 模块及类 | `request.ref.source_id` |
| --- | --- | --- |
| B站 | [bilibili.py](../musicbot/providers/bilibili.py) · `BilibiliProvider` | BV 号或 av 号。第 2 P 起保留 `?p=2` 等分 P 信息。 |
| Spotify | [spotify.py](../musicbot/providers/spotify.py) · `SpotifyProvider` | 22 位单曲 ID，兼容地区和嵌入链接。 |
| YouTube | [youtube.py](../musicbot/providers/youtube.py) · `YouTubeProvider` | 11 位视频 ID，兼容 YouTube Music、youtu.be、Shorts、embed 和 live 链接。 |
| SoundCloud | [soundcloud.py](../musicbot/providers/soundcloud.py) · `SoundCloudProvider` | 转为小写的 `artist/track`。拒绝带私密分享令牌的链接。 |

`b23.tv` 和 `on.soundcloud.com` 的短链单独保存，标识为 `short:<分享码>`，不会访问重定向地址。长链和短链可分别指向同一份音频。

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
- 用 `/play query:单曲链接` 或 `/playlist add` 验证。只想离线测试时，按下方命令运行测试套件，无需 Discord 令牌。
- 修改映射后下次查询生效，无需重启。已入队的歌曲保留入队时的选择。文件模式在轮到该曲时重新打开源文件，文件已移除就跳过。已开始播放的歌曲可用 `/skip` 停止。
- 目录和索引保存在私有数据目录。不要把真实曲库、服务器配置或凭据提交到公开仓库。

## 接口约定

[注册表](../musicbot/providers/registry.py) 根据完整域名选择平台。平台类提供三个方法。

| 方法 | 职责 |
| --- | --- |
| `parse(url, params) -> Reference` | 离线校验并规范化单曲链接。无效链接抛出 `ValueError`。用规范链接再解析一次应得到相同结果。 |
| `title_request(ref) -> TitleRequest \| None` | 可选的公开标题查询。仅使用固定的 HTTPS 元数据端点。客户端只读取最多 64 KiB 的 JSON，不跟随跳转，超时 3.5 秒。设置 `FETCH_TITLES=0` 可关闭。 |
| `async resolve_audio(request, catalog) -> AudioMatch \| None` | 按服务器和平台标识查找授权音频。默认调用 `catalog.lookup(request)`。找不到时返回 `None`。 |

`AudioRequest` 包含 `guild_id` 和 `ref`。后者提供 `key`、`platform`、`source_id`、规范化 `url` 和备用 `title`。请用 `(guild_id, ref.key, ref.source_id)` 做索引，避免不同服务器或平台之间混用歌曲。每批请求共享一份当前服务器的只读 `Catalog`。

**返回值有三种。**

- `LibraryMatch(request.guild_id, track_id)` 指向已入库的本服歌曲。
- `LibraryFile(request.guild_id, name)` 指向本服专用目录的一份授权文件。机器人检查归属、大小与文件类型，播放前用 FFmpeg 转码并预读 Opus。相同内容复用缓存，转码结果计入本服额度。
- `None` 保留待绑定状态。用户可以继续收藏链接，之后用 `/upload` 或 `/bind` 补齐。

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
- 输出仅接受上述两类曲库引用。当前版本没有接入平台在线音频流。跨服引用、无效结果、查询异常或超时仅影响相关条目。整批都无法播放时会提示补齐音频。
- `/library` 和 `/playlist show` 只匹配当前页。播放文件时，[播放器](../musicbot/player.py) 才调用 `Ingest.prepare_asset()`。切歌后迟到的结果不会插播。无需在平台模块里操作 Discord、FFmpeg 或队列。

## 离线验证

在仓库根目录安装开发依赖，再运行下面的命令。测试使用临时曲库、模拟请求和本地生成的测试信号。

```bash
uv sync --locked --python 3.12
.venv/bin/python -m pytest -q tests/test_providers.py tests/test_provider_files.py tests/test_commands.py tests/test_player.py
.venv/bin/python -m pytest -q
.venv/bin/ruff check musicbot scripts tests
.venv/bin/ruff format --check musicbot scripts tests
.venv/bin/python -m musicbot check
```
