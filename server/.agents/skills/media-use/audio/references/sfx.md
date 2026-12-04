# 离线音效

音效只来自随包的 [19 文件音效库](../assets/sfx/manifest.json)，由 `audio/scripts/lib/sfx.mjs` 复制到项目 `assets/sfx/`。不联网搜索或生成音效。

## 选择与放置

在 `audio_request.json` 的 `lines[].sfx` 中写音效名称，例如 `"sfx": ["whoosh", "click"]`。
优先使用清单中的键：`click`、`click-soft`、`pop`、`chime`、`notification`、`ping`、`whoosh`、`whoosh-short`、`whoosh-cinematic`、`riser`、`impact-bass-1`、`impact-bass-2`、`glitch-1`、`glitch-2`、`glitch-3`、`typing`、`key-press`、`sparkle`、`error`。

- 同一行重复的 `(id, name)` 只处理一次，多场景复用同一素材。
- 音效与对应旁白的场景起点对齐，默认 `offset_s: 0`，音量 `0.35`。
- 只给可见动作配音效，按清单中实际时长安排；如 `riser` 为 10.03 秒，应提前放置使高潮落在目标动作。
- 找不到名称或素材缺失时记录 anomaly，不写悬空元数据；检查并改用有效键。单个音效缺失不阻止旁白和 BGM 管线。

元数据示例：

```json
{
  "id": "01",
  "name": "whoosh",
  "file": "assets/sfx/whoosh.mp3",
  "source": "local",
  "offset_s": 0,
  "duration_s": 0.57,
  "volume": 0.35
}
```

来源与许可随素材保留于 [CREDITS.md](../assets/sfx/CREDITS.md)。
