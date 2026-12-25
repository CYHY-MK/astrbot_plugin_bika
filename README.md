# 哔咔漫画 · AstrBot 插件

哔咔漫画插件 - 排行榜/分区浏览/搜索/详情/章节/收藏/签到/整话下载，支持日/周/月榜定时推送，打包支持图片/zip/pdf/长图。

> 对接第三方漫画平台，内容由平台提供；请遵守所在地法律法规，勿在未成年人可接触的场景使用。
> 本项目完全由 AI 编写，如有侵权请联系 **3033980089@qq.com**（QQ 邮箱）。

## 功能

- 📊 **排行榜**：日榜 / 周榜 / 月榜，Top N + 封面拼图（封面本地缓存 + 后台预取）
- ⏰ **定时推送**：日/周/月榜按时推到指定会话
- 📂 **分区浏览**：列出全部分区，按分区 + 排序 + 页码浏览
- 🔍 **搜索**：关键词搜索，支持翻页
- 📖 **详情 / 📚 章节**：作者、分类、标签、页数、章节列表
- ⬇️ **下载**：按话下载（`1` / `1-3` / `最新3` / `all`），发送到群聊或私聊
- 📦 **打包**：逐张图片 / ZIP / PDF / 长图 / 合并聊天记录
  - ZIP / PDF 会把本次下载的所有章节**合成一个文件**发送（ZIP 内按 `001/`、`002/` 分话），不分卷、不分段
- 🔁 **失败回退**：按「发送优先级」依次尝试，没发完的部分自动换下一种继续
- 🔒 **加密**：ZIP（AES-256）/ PDF（打开密码），密码随消息提示
- 💗 **收藏**：收藏 / 取消收藏、收藏夹翻页
- ✅ **签到**：每日签到

## 安装

1. 把 `astrbot_plugin_bika` 文件夹放进 AstrBot 的 `data/plugins/`；
2. 在 WebUI 插件页重载插件；
3. 在插件配置里填写哔咔账号与密码；
4. 发送 `/bika 帮助` 验证。

依赖：`aiohttp`（AstrBot 自带）、`Pillow`（PDF / 长图 / 封面拼图）、`pyzipper`（ZIP 加密）、`pypdf`（PDF 加密）。

## 配置

| 配置 | 默认 | 说明 |
| --- | --- | --- |
| `account` / `password` | 空 | 哔咔账号与密码 |
| `api_base` | `https://picaapi.go2778.com` | 接口线路，失败自动切备用 |
| `proxy` | 空 | 代理，如 `http://127.0.0.1:7897` |
| `image_host` | 自动 | 图片线路：自动 / 镜像优先 / 直连优先（失败自动切换） |
| `image_quality` | `medium` | `medium` / `original` / `low` |
| `pack_format` | 图片 | 优先级为空时的默认格式 |
| `pack_fallback` | `["合并","zip","图片"]` | **发送优先级列表**，顺序即尝试顺序 |
| `forward_name` | 漫画分享 | 合并转发显示的昵称 |
| `forward_images_per_node` / `forward_nodes_per_msg` | 2 / 3 | 合并转发的分片粒度 |
| `forward_image_mb` | 1 | 合并转发单图上限（base64 会膨胀） |
| `forward_interval` | 5 | 两条合并转发的最小间隔（秒） |
| `upload_interval` | 3 | 两个文件上传的最小间隔（秒） |
| `retry_delay` | 3 | 失败重试等待（第 N 次 = N × 该值） |
| `cover_prefetch` | 开 | 后台预取日/周/月榜封面并缓存 |
| `cover_prefetch_hours` | 6 | 封面预取间隔（小时） |
| `pack_password` | 空 | 非空时 ZIP 加密 / PDF 加打开密码 |
| `pack_password_random` / `pack_password_length` | 关 / 6 | 每个文件随机密码 |
| `pack_password_notify` | 开 | 在消息里提示密码 |
| `safe_filenames` | 开 | 上传文件名脱敏为 `bika_001_xxxx.zip`，规避 QQ 文件名关键词风控 |
| `send_batch` / `send_interval` | 3 / 1.2 | 发送节流，降低 QQ 风控 |
| `push_targets` | `[]` | 定时推送目标，格式 `别名=unified_msg_origin` |
| `push_daily_*` / `push_weekly_*` / `push_monthly_*` | 开 / 09:00 | 日/周/月榜推送开关与时间 |
| `allow_group` | 关 | 默认仅私聊可用 |

完整配置项见插件配置面板。

## 指令

```
/bika 排行 [日|周|月] [数量]
/bika 分区 [序号|名称] [排序] [页码]
/bika 搜索 <关键词> [页码]
/bika 详情 <漫画ID|本页序号>
/bika 章节 <漫画ID|本页序号> [页码]
/bika 下载 <漫画ID|本页序号> [章节] [格式] [@目标]
/bika 收藏 <漫画ID|本页序号>
/bika 我的收藏 [页码]
/bika 签到
/bika 状态
/bika 推送测试 [日|周|月]
/bika 帮助
```

示例：

```
/bika 排行 周
/bika 分区 長篇 最多爱心 2
/bika 详情 3
/bika 下载 3 1-2 zip
/bika 下载 3 1 合并              ← 合并聊天记录（规避发图风控）
/bika 下载 3 1 zip #abcd12       ← 临时密码
```

**发送优先级**：`pack_fallback` 的**列表顺序就是发送顺序**（例如 `合并 → zip → 图片`）；
指令里指定格式时该格式排最前。某一级没发完就自动换下一级，**只补发剩余章节**，
并提示「改用 xxx 继续发送剩余部分」。

发送/上传之间有独立间隔阈值，避免触发 QQ 限流：

| 配置 | 默认 | 作用 |
| --- | --- | --- |
| `send_interval` | 1.2s | 普通消息（文本/图片）间隔 |
| `upload_interval` | 3s | 文件（zip/pdf/长图）上传间隔 |
| `forward_interval` | 5s | 合并转发消息间隔 |
| `retry_delay` | 3s | 失败重试等待（第 N 次 = N×该值） |

**加密说明**：`pack_password` 非空（或指令末尾加 `#密码`）时，
ZIP 使用 AES-256 加密（需要 7-Zip / WinRAR / Bandizip 等支持 AES 的解压工具打开），
PDF 加打开密码；密码会随文件消息一起提示。图片 / 长图无法加密。

**文件上传失败？** QQ 的 `highway upload transport failed / peer idle` 属于文件上传通道超时，
常见于内容风控或网络抖动。可以：

1. 改用 `zip` 并设置密码（加密后内容不可扫描，成功率更高）；
2. 调小 `max_send_mb`、把大文件拆成多话分批发送；
3. 重试一次；仍失败则检查 NapCat / QQ 版本与网络。

**关于 QQ 文件名风控（重要）**：QQ 群文件会按**文件名**做关键词过滤，
命中色情关键词（例如日文 `中出し調教`）会直接返回 `-134 文件上传失败`。
插件默认 `safe_filenames=true`，上传时使用 `bika_001_<hash>.zip` 这类中性文件名，
标题只保留在消息文字里；如果关掉该选项，带敏感词的标题会原样作为文件名，可能被 QQ 拒绝。

## 说明

- 接口签名：`HMAC-SHA256(SECRET, lower(path + time + nonce + method + API_KEY))`，`nonce` 为 32 位网页版字符集随机串（镜像站 Cloudflare 会校验该格式）。
- 图片地址由 `fileServer + /static/ + path` 拼接。新格式 `m/v1/...` 走 `part26.*` 镜像（直连 `storage1.picacomic.com` 兜底），
  旧格式 `tobeimg/...` 走 `go2778.com` 镜像；插件会按顺序自动尝试并记住可用线路。
- 请求固定使用 IPv4（部分图片域名有 AAAA 记录但 IPv6 不通，会导致下载超时）。
- 排名封面会落到本地缓存（`covers/`），并每 `cover_prefetch_hours` 小时后台预取一次日/周/月榜封面。
- 下载缓存在 `data/plugin_data/astrbot_plugin_bika/`，按 `cache_days` 自动清理。

## License

MIT（详见 [LICENSE](LICENSE)）
