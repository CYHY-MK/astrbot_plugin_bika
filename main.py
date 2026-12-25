"""哔咔漫画 AstrBot 插件。

功能
----
* 排行榜（日榜 / 周榜 / 月榜）
* 关键词搜索、漫画详情、章节列表
* 按章节下载漫画图片，并发送到当前群聊 / 私聊（也支持推送到配置里的其它会话）
* 打包方式：逐张图片 / ZIP / PDF / 长图

依赖：aiohttp（AstrBot 自带）、Pillow（PDF、长图、封面拼图需要）。
"""

from __future__ import annotations

import asyncio
import hashlib
import io
import json
import re
import time
from datetime import datetime, timedelta
from pathlib import Path
from typing import ClassVar

import astrbot.api.message_components as Comp
from astrbot.api import AstrBotConfig, logger
from astrbot.api.event import AstrMessageEvent, MessageChain, filter
from astrbot.api.star import Context, Star

from .core.client import BikaAuthError, BikaClient, BikaError, BikaNetworkError
from .core.constants import PACK_FORMATS, RANK_LABELS, RANK_TYPES, SORTS
from .core.downloader import ChapterDownloader, ChapterResult
from .core.formatter import (
    comic_title,
    format_categories,
    format_category_comics,
    format_detail,
    format_episodes,
    format_favourites,
    format_rank,
    format_search,
)
from .core.packer import (
    long_image_from_images,
    pdf_encryption_available,
    pdf_from_images_single,
    pillow_available,
    prepare_for_send,
    random_password,
    rank_collage,
    zip_encryption_available,
    zip_images,
)
from .core.util import (
    human_size,
    safe_filename,
    to_mirror_url,
)

PLUGIN_NAME = "astrbot_plugin_bika"

COMMAND_NAMES = {"bika", "哔咔", "bkr", "pica"}

HELP_TEXT = """📚 哔咔漫画插件 · 指令一览

/bika 排行 [日|周|月] [数量]
    查看排行榜（默认日榜前 10）
/bika 分区 [序号|名称] [排序] [页码]
    浏览分区；不带参数时列出全部分区
/bika 搜索 <关键词> [页码]
    搜索漫画
/bika 详情 <漫画ID|本页序号>
    查看漫画详情
/bika 章节 <漫画ID|本页序号> [页码]
    查看章节列表
/bika 下载 <漫画ID|本页序号> [章节] [格式] [@目标]
    下载并发送漫画
    · 章节：1 / 1-3 / 1,3,5 / 最新3 / all（默认最新 1 话）
    · 格式：图片（默认）/ zip / pdf / 长图 / 合并
    · 目标：@别名 / @g群号 / @uQQ号，缺省发到当前会话
    · 密码：末尾加 #密码（仅 zip/pdf 生效），如 3 1 zip #abcd12
    · 发送失败会按「发送优先级」换下一种格式，继续发剩余章节
/bika 状态
    查看登录状态、线路、推送与缓存占用
/bika 登录
    用配置里的账号重新登录
/bika 收藏 <漫画ID|本页序号>
    收藏 / 取消收藏
/bika 我的收藏 [页码]
    查看收藏夹
/bika 签到
    哔咔每日签到
/bika 推送测试 [日|周|月]
    立即向 push_targets 推送一次排行榜（验证定时推送配置）

示例：
    /bika 排行 周
    /bika 分区
    /bika 分区 長篇 最多爱心
    /bika 搜索 女仆
    /bika 下载 3 1-2 zip
    /bika 收藏 1
    /bika 签到
"""


class BikaPlugin(Star):
    """哔咔漫画：排行榜、分区、搜索、下载与发送。"""

    def __init__(self, context: Context, config: AstrBotConfig):
        super().__init__(context)
        self.config = config

        # 数据目录：data/plugin_data/astrbot_plugin_bika
        try:
            from astrbot.core.utils.astrbot_path import get_astrbot_plugin_data_path

            base = Path(get_astrbot_plugin_data_path()) / PLUGIN_NAME
        except Exception:  # pragma: no cover - 兼容旧版本
            base = Path.cwd() / "data" / "plugin_data" / PLUGIN_NAME
        self.data_dir = base
        self.download_dir = self.data_dir / "downloads"
        self.pack_dir = self.data_dir / "packs"
        self.cover_dir = self.data_dir / "covers"
        self.session_file = self.data_dir / "session.json"
        for path in (self.download_dir, self.pack_dir, self.cover_dir):
            path.mkdir(parents=True, exist_ok=True)

        self._client: BikaClient | None = None
        self._client_signature: tuple = ()
        self._saved_token = ""
        # 每个会话最近一次排行榜 / 搜索结果，用于「序号」引用
        self._last_results: dict[str, dict] = {}
        # 每个会话最近一次分区列表，用于「/bika 分区 序号」引用
        self._last_categories: dict[str, tuple[float, list[dict]]] = {}
        self._cleanup_task: asyncio.Task | None = None
        self._bg_tasks: set[asyncio.Task] = set()
        self._last_send_at: float = 0.0
        self._push_state_file = self.data_dir / "push_state.json"
        self._schedule_task: asyncio.Task | None = None
        self._cover_prefetch_task: asyncio.Task | None = None

        self._load_session()

    # ==================================================================
    # 生命周期 / 配置
    # ==================================================================
    async def initialize(self) -> None:
        """插件加载完成后异步预热（不阻塞启动）。"""
        try:
            self._cleanup_cache()
        except Exception as exc:  # pragma: no cover
            logger.warning("清理哔咔缓存失败：%s", exc)
        # 排行榜定时推送
        if self._schedule_task is None or self._schedule_task.done():
            self._schedule_task = asyncio.create_task(self._schedule_loop())
            self._bg_tasks.add(self._schedule_task)
            self._schedule_task.add_done_callback(self._bg_tasks.discard)
        # 排行榜封面预缓存
        if self._cover_prefetch_task is None or self._cover_prefetch_task.done():
            self._cover_prefetch_task = asyncio.create_task(self._cover_prefetch_loop())
            self._bg_tasks.add(self._cover_prefetch_task)
            self._cover_prefetch_task.add_done_callback(self._bg_tasks.discard)

    async def terminate(self) -> None:
        """插件卸载 / 重载时关闭连接。"""
        if self._cover_prefetch_task and not self._cover_prefetch_task.done():
            self._cover_prefetch_task.cancel()
        if self._schedule_task and not self._schedule_task.done():
            self._schedule_task.cancel()
        if self._client is not None:
            await self._client.close()
            self._client = None
        if self._cleanup_task and not self._cleanup_task.done():
            self._cleanup_task.cancel()

    def _cfg(self, key: str, default=None):
        value = self.config.get(key, default)
        return default if value is None else value

    @property
    def account(self) -> str:
        return str(self._cfg("account", "")).strip()

    @property
    def password(self) -> str:
        return str(self._cfg("password", ""))

    def _client_options(self) -> dict:
        return {
            "account": self.account,
            "password": self.password,
            "api_base": str(self._cfg("api_base", "")).strip(),
            "proxy": str(self._cfg("proxy", "")).strip(),
            "timeout": int(self._cfg("timeout", 30)),
            "image_quality": str(self._cfg("image_quality", "medium")),
            "max_retry": int(self._cfg("max_retry", 2)),
            "image_host": str(self._cfg("image_host", "自动")),
        }

    def _ensure_client(self) -> BikaClient:
        """按当前配置获取客户端；配置变化时自动重建。"""
        options = self._client_options()
        signature = tuple(sorted(options.items()))
        if self._client is not None and signature == self._client_signature:
            return self._client

        if self._client is not None:
            task = asyncio.create_task(self._client.close())
            self._bg_tasks.add(task)
            task.add_done_callback(self._bg_tasks.discard)
        client = BikaClient(**options)
        if self._saved_token and self._session_account == options["account"]:
            client.load_token(self._saved_token, self._session_expire_at)
        self._client = client
        self._client_signature = signature
        return client

    # ------------------------------------------------------------------
    # 登录态持久化
    # ------------------------------------------------------------------
    def _load_session(self) -> None:
        self._saved_token = ""
        self._session_account = ""
        self._session_expire_at = 0
        try:
            if self.session_file.exists():
                data = json.loads(self.session_file.read_text("utf-8"))
                self._saved_token = str(data.get("token") or "")
                self._session_account = str(data.get("account") or "")
                self._session_expire_at = int(data.get("expire_at") or 0)
        except Exception as exc:
            logger.warning("读取哔咔登录缓存失败：%s", exc)

    def _save_session(self) -> None:
        if self._client is None or not self._client.token:
            return
        try:
            self.session_file.write_text(
                json.dumps(
                    {
                        "account": self._client.account,
                        "token": self._client.token,
                        "expire_at": self._client.token_expire_at,
                        "saved_at": int(time.time()),
                    },
                    ensure_ascii=False,
                ),
                "utf-8",
            )
            self._saved_token = self._client.token
            self._session_account = self._client.account
            self._session_expire_at = self._client.token_expire_at
        except Exception as exc:
            logger.warning("保存哔咔登录缓存失败：%s", exc)

    # ==================================================================
    # 通用工具
    # ==================================================================
    def _split_args(self, event: AstrMessageEvent) -> list[str]:
        text = (event.message_str or "").strip()
        text = text.lstrip("/／!！")
        parts = [p for p in re.split(r"\s+", text) if p]
        if parts and parts[0].lower() in COMMAND_NAMES:
            parts = parts[1:]
        return parts

    def _permission_error(self, event: AstrMessageEvent) -> str | None:
        is_group = bool(event.get_group_id())
        if is_group and not bool(self._cfg("allow_group", False)):
            return "❌ 已关闭群聊使用，请在私聊中使用。"
        if not is_group and not bool(self._cfg("allow_private", True)):
            return "❌ 已关闭私聊使用，请在群聊中使用。"
        if not bool(self._cfg("admin_only", False)):
            return None
        admin_ids = {
            item.strip()
            for item in str(self._cfg("admin_ids", "")).replace("，", ",").split(",")
            if item.strip()
        }
        sender_id = str(event.get_sender_id() or "")
        if event.is_admin() or (sender_id and sender_id in admin_ids):
            return None
        return "❌ 该插件已开启仅管理员可用。"

    def _push_targets(self) -> dict[str, str]:
        targets: dict[str, str] = {}
        raw = self._cfg("push_targets", []) or []
        if isinstance(raw, str):
            raw = [raw]
        for item in raw:
            if not isinstance(item, str) or "=" not in item:
                continue
            alias, umo = item.split("=", 1)
            alias, umo = alias.strip(), umo.strip()
            if alias and umo:
                targets[alias] = umo
        return targets

    def _map_image_url(self, url: str) -> str:
        mode = str(self._cfg("image_host", "镜像")).lower()
        if mode in {"直连", "direct", "origin"}:
            return url
        client = self._client
        domain = client.mirror_domain if client else ""
        return to_mirror_url(url, domain) if domain else url

    def _remember(self, event: AstrMessageEvent, kind: str, docs: list[dict]) -> None:
        self._last_results[event.unified_msg_origin] = {
            "kind": kind,
            "docs": docs,
            "ts": time.time(),
        }

    def _resolve_comic_id(self, event: AstrMessageEvent, token: str) -> str:
        """把用户输入解析成漫画 ID：对象 ID 直接返回，否则按上一条结果的序号取。"""
        token = (token or "").strip()
        if re.fullmatch(r"[0-9a-fA-F]{16,32}", token):
            return token
        if token.isdigit():
            cached = self._last_results.get(event.unified_msg_origin)
            if cached and time.time() - cached["ts"] < 1800:
                docs = cached["docs"]
                index = int(token) - 1
                if 0 <= index < len(docs):
                    comic_id = docs[index].get("_id")
                    if comic_id:
                        return str(comic_id)
            raise BikaError(
                f"序号 {token} 无法解析",
                hint="先发一次「/bika 排行」或「/bika 搜索 关键词」，再用序号引用",
            )
        raise BikaError("漫画 ID 格式不正确", hint="ID 形如 6ad24b390ce6506fcecf8398")

    async def _send_raw(
        self,
        event: AstrMessageEvent,
        target: str,
        chain: list,
    ) -> None:
        """真正执行一次发送（可能抛异常）。"""
        if target and target != event.unified_msg_origin:
            await self.context.send_message(target, MessageChain(chain=chain))
        else:
            await event.send(MessageChain(chain=chain))

    async def _throttle(self, min_interval: float | None = None) -> None:
        """两次发送之间保持最小间隔，降低被 QQ 风控/限流的概率。"""
        base = float(self._cfg("send_interval", 1.2) or 0)
        interval = max(base, float(min_interval or 0))
        if interval <= 0:
            return
        delta = time.monotonic() - self._last_send_at
        if delta < interval:
            await asyncio.sleep(interval - delta)
        self._last_send_at = time.monotonic()

    async def _send(
        self,
        event: AstrMessageEvent,
        target: str,
        chain: list,
        *,
        retries: int = 1,
        allow_text_fallback: bool = True,
        min_interval: float | None = None,
    ) -> bool:
        """发送消息链，失败自动重试；图片/文件发不出去时退化为纯文本。

        QQ 侧偶发 ``retcode=100 / 未返回消息回执``（多为频率限制或图片被拦），
        这里全部吞掉并记录日志，避免一条消息失败导致整个下载任务中断。

        Args:
            min_interval: 本条消息的最小发送间隔（文件/合并转发传入更大的值）。

        Returns:
            是否发送成功（含降级成功）
        """
        await self._throttle(min_interval)
        retry_delay = max(1.0, float(self._cfg("retry_delay", 3.0) or 3.0))
        for attempt in range(max(0, retries) + 1):
            try:
                await self._send_raw(event, target, chain)
                return True
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.warning(
                    "哔咔消息发送失败（第 %s/%s 次，%s）：%s",
                    attempt + 1,
                    retries + 1,
                    type(exc).__name__,
                    exc,
                )
                if attempt < retries:
                    await asyncio.sleep(retry_delay * (attempt + 1))

        # 多图消息容易在 QQ 侧失败：拆成单图再试一次
        images = [item for item in chain if isinstance(item, Comp.Image)]
        if len(images) > 1:
            ok_any = False
            for image in images:
                ok_any = (
                    await self._send(
                        event,
                        target,
                        [image],
                        retries=0,
                        allow_text_fallback=False,
                        min_interval=min_interval,
                    )
                    or ok_any
                )
            if ok_any:
                logger.info("哔咔多图消息已拆分为单图发送")
                return True

        # 降级：只发文字，至少让用户看到结果
        has_media = any(
            isinstance(item, (Comp.Image, Comp.File, Comp.Node, Comp.Nodes)) for item in chain
        )
        texts = [
            item.text
            for item in chain
            if isinstance(item, Comp.Plain) and getattr(item, "text", "").strip()
        ]
        if allow_text_fallback and has_media and texts:
            try:
                await self._throttle(min_interval)
                await self._send_raw(event, target, [Comp.Plain("\n".join(texts))])
                logger.info("哔咔消息已降级为纯文本发送")
                return False
            except Exception as exc:
                logger.error("哔咔消息降级发送仍然失败：%s", exc)
        return False

    # ------------------------------------------------------------------
    # 封面（磁盘缓存 + 校验 + 预取）
    # ------------------------------------------------------------------
    @staticmethod
    def _valid_image(data: bytes) -> bool:
        """校验字节是不是一张能正常解码的图片。"""
        if not data or len(data) < 64:
            return False
        head = data[:12]
        magic_ok = (
            head[:3] == b"\xff\xd8\xff"
            or head[:8] == b"\x89PNG\r\n\x1a\n"
            or head[:4] == b"RIFF"
            or head[:6] in (b"GIF87a", b"GIF89a")
            or head[:2] == b"BM"
        )
        if not magic_ok:
            return False
        try:
            from PIL import Image

            with Image.open(io.BytesIO(data)) as img:
                img.verify()
            return True
        except Exception:
            return False

    def _cover_cache_path(self, url: str) -> Path:
        digest = hashlib.md5(url.encode("utf-8")).hexdigest()[:24]
        return self.cover_dir / f"{digest}.img"

    async def _fetch_cover(self, client: BikaClient, comic: dict) -> bytes | None:
        """取封面：优先读本地缓存（校验过），未命中再下载并写入缓存。"""
        thumb = comic.get("thumb") or {}
        url = BikaClient.page_image_url({"media": thumb})
        if not url:
            return None

        cache_path = self._cover_cache_path(url)
        if cache_path.exists():
            try:
                data = await asyncio.to_thread(cache_path.read_bytes)
                if self._valid_image(data):
                    return data
            except OSError:
                pass
            try:
                cache_path.unlink(missing_ok=True)
            except OSError:
                pass

        last_exc: Exception | None = None
        for attempt in range(2):
            try:
                data = await client.download_image_auto(url)
                if self._valid_image(data):
                    await asyncio.to_thread(cache_path.write_bytes, data)
                    return data
                last_exc = BikaError("封面不是有效图片")
            except BikaError as exc:
                last_exc = exc
            if attempt == 0:
                await asyncio.sleep(0.6)
        logger.debug("封面下载失败：%s", last_exc)
        return None

    async def _cover_prefetch_loop(self) -> None:
        """后台预取排行榜封面并缓存，减少排行指令时封面缺失。"""
        await asyncio.sleep(20)
        while True:
            try:
                if bool(self._cfg("cover_prefetch", True)):
                    await self._prefetch_covers()
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001
                logger.warning("哔咔封面预取失败：%s", exc)
            hours = max(1.0, float(self._cfg("cover_prefetch_hours", 6) or 6))
            await asyncio.sleep(hours * 3600)

    async def _prefetch_covers(self) -> None:
        client = self._ensure_client()
        size = max(1, min(int(self._cfg("rank_size", 10)), 30))
        done: set[str] = set()
        for tt in ("H24", "D7", "D30"):
            try:
                comics = await client.leaderboard(tt)
            except BikaError as exc:
                logger.warning("哔咔封面预取：拉取 %s 榜失败：%s", tt, exc)
                continue
            top = comics[: min(size, 10)]
            for comic in top:
                cid = str(comic.get("_id") or "")
                if cid in done:
                    continue
                done.add(cid)
                try:
                    await self._fetch_cover(client, comic)
                except Exception as exc:  # noqa: BLE001
                    logger.debug("哔咔封面预取失败 %s: %s", cid, exc)
        logger.info("哔咔封面预取完成，本轮处理 %s 个封面", len(done))

    # ==================================================================
    # 指令入口
    # ==================================================================
    @filter.command("bika", alias={"哔咔", "bkr"})
    async def bika_command(self, event: AstrMessageEvent):
        """哔咔漫画主命令。"""
        args = self._split_args(event)
        if not args:
            yield event.plain_result(HELP_TEXT)
            return

        permission_error = self._permission_error(event)
        if permission_error:
            yield event.plain_result(permission_error)
            return

        sub = args[0].lower()
        rest = args[1:]

        if sub in {"帮助", "help", "?", "菜单"}:
            yield event.plain_result(HELP_TEXT)
            return

        client = self._ensure_client()

        try:
            if sub in {"排行", "rank", "top"}:
                await self._cmd_rank(event, client, rest)
            elif sub in {"分区", "category", "categories", "分区浏览"}:
                await self._cmd_categories(event, client, rest)
            elif sub in {"搜索", "search"}:
                await self._cmd_search(event, client, rest)
            elif sub in {"详情", "info", "漫画"}:
                await self._cmd_detail(event, client, rest)
            elif sub in {"章节", "eps", "目录"}:
                await self._cmd_episodes(event, client, rest)
            elif sub in {"下载", "dl", "download"}:
                await self._cmd_download(event, client, rest)
            elif sub in {"状态", "status"}:
                yield event.plain_result(await self._status_text(client, event))
            elif sub in {"收藏", "fav", "favourite", "favorite"}:
                await self._cmd_favourite(event, client, rest)
            elif sub in {"我的收藏", "收藏夹", "favorites", "favlist"}:
                await self._cmd_favourites(event, client, rest)
            elif sub in {"签到", "punch", "signin"}:
                await self._cmd_punch(event, client)
            elif sub in {"推送测试", "pushtest"}:
                await self._cmd_push_test(event, client, rest)
            elif sub in {"登录", "login"}:
                await client.login()
                self._save_session()
                payload = client.token_payload()
                yield event.plain_result(f"✅ 登录成功：{payload.get('name') or client.account}")
            else:
                yield event.plain_result(f"❓ 未知子命令：{sub}\n\n{HELP_TEXT}")
        except BikaAuthError as exc:
            hint = f"\n{exc.hint}" if exc.hint else ""
            yield event.plain_result(f"🔒 {exc.message}{hint}")
        except BikaNetworkError as exc:
            hint = f"\n{exc.hint}" if exc.hint else ""
            yield event.plain_result(f"🌐 {exc.message}{hint}")
        except BikaError as exc:
            hint = f"\n{exc.hint}" if exc.hint else ""
            yield event.plain_result(f"❌ {exc.message}{hint}")
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # pragma: no cover - 兜底
            logger.exception("哔咔插件执行出错")
            detail = str(exc)
            if "retcode" in detail or "ActionFailed" in type(exc).__name__:
                yield event.plain_result(
                    "⚠️ 消息发送失败：QQ 没有确认收件（常见于频率限制或图片被拦截）。\n"
                    "插件已自动重试并降级；可稍后重发，或改用 "
                    "`/bika 下载 <ID> <章节> zip` 避开图片风控。"
                )
            else:
                yield event.plain_result(f"💥 执行失败：{detail}")
        finally:
            self._save_session()

    # ==================================================================
    # 排行榜
    # ==================================================================
    async def _cmd_rank(self, event: AstrMessageEvent, client: BikaClient, args: list[str]) -> None:
        tt = "H24"
        size = int(self._cfg("rank_size", 10))
        for arg in args:
            key = arg.lower()
            if key in RANK_TYPES:
                tt = RANK_TYPES[key]
            elif arg.isdigit() and key not in RANK_TYPES:
                size = max(1, min(int(arg), 30))

        comics = await client.leaderboard(tt)
        if not comics:
            await self._send(event, "", [Comp.Plain("📊 排行榜暂无数据。")])
            return

        comics = comics[:size]
        self._remember(event, "rank", comics)
        text = format_rank(comics, tt)

        # 封面拼图单独发一条：图片被拦/失败也不影响文字榜单送达
        if bool(self._cfg("rank_collage", True)) and pillow_available():
            top = comics[: min(len(comics), 10)]
            gathered = await asyncio.gather(
                *(self._fetch_cover(client, comic) for comic in top),
                return_exceptions=True,
            )
            # 保留 None 占位，名次与封面一一对齐（避免缺口/错位）
            covers = [
                data if isinstance(data, (bytes, bytearray)) and data else None
                for data in gathered
            ]
            if any(c is not None for c in covers):
                out = self.pack_dir / f"rank_{tt}_{int(time.time())}.jpg"
                try:
                    await asyncio.to_thread(rank_collage, covers, out)
                    small = out
                    ok = await self._send(
                        event,
                        "",
                        [Comp.Image.fromFileSystem(str(out))],
                        retries=1,
                        allow_text_fallback=False,
                    )
                    if not ok:
                        # 发送失败时缩小压缩后再试一次（更小消息体，降低被拦概率）
                        small = await asyncio.to_thread(
                            prepare_for_send, out, 150 * 1024, 1000
                        )
                        ok = await self._send(
                            event,
                            "",
                            [Comp.Image.fromFileSystem(str(small))],
                            retries=1,
                            allow_text_fallback=False,
                        )
                    if not ok:
                        # 图片通道仍被拦：改走合并转发通道
                        self_id = str(event.get_self_id() or "0")
                        forward_nick = (
                            str(self._cfg("forward_name", "漫画分享")) or "漫画分享"
                        )[:12]
                        node = Comp.Node(
                            content=[Comp.Image.fromFileSystem(str(small))],
                            name=forward_nick,
                            uin=self_id,
                        )
                        ok = await self._send(
                            event,
                            "",
                            [Comp.Nodes([node])],
                            retries=1,
                            allow_text_fallback=False,
                        )
                    if not ok:
                        # 最后尝试以文件形式发送（中性文件名）
                        ok = await self._send(
                            event,
                            "",
                            [
                                Comp.File(
                                    name=f"bika_rank_{tt}.jpg", file=str(small)
                                )
                            ],
                            retries=1,
                            allow_text_fallback=False,
                        )
                    if not ok:
                        logger.warning("排行榜拼图发送失败（已尝试图片/合并转发/文件）")
                except Exception as exc:
                    logger.warning("生成排行榜封面拼图失败：%s", exc)

        await self._send(event, "", [Comp.Plain(text)])

    # ==================================================================
    # 分区浏览
    # ==================================================================
    async def _cmd_categories(
        self, event: AstrMessageEvent, client: BikaClient, args: list[str]
    ) -> None:
        categories = await client.categories()
        if not categories:
            await self._send(event, "", [Comp.Plain("📂 暂时没有拿到分区数据。")])
            return

        # 无参数：列出全部分区，并缓存供「序号」引用
        if not args:
            self._last_categories[event.unified_msg_origin] = (
                time.time(),
                categories,
            )
            await self._send(event, "", [Comp.Plain(format_categories(categories))])
            return

        category = self._resolve_category(event, categories, args[0])
        if category is None:
            return

        sort = "ua"
        page = 1
        sort_values = set(SORTS.values())
        for arg in args[1:]:
            key = arg.lower()
            if key in SORTS:
                sort = SORTS[key]
            elif key in sort_values:
                sort = key
            elif arg.isdigit():
                page = max(1, int(arg))

        result = await client.comics(category, page=page, sort=sort)
        self._remember(event, "category", result["docs"])
        sort_label = next((k for k, v in SORTS.items() if v == sort), sort)
        await self._send(
            event,
            "",
            [Comp.Plain(format_category_comics(result, category, sort_label))],
        )

    def _resolve_category(
        self,
        event: AstrMessageEvent,
        categories: list[dict],
        token: str,
    ) -> str | None:
        """把「序号」或「名称」解析成分区标题；失败时已回复错误信息。"""
        token = (token or "").strip()
        if not token:
            return None

        if token.isdigit():
            cached = self._last_categories.get(event.unified_msg_origin)
            if not cached or time.time() - cached[0] > 3600:
                raise BikaError(
                    "分区序号需要先查看列表",
                    hint="先发送 /bika 分区 获取分区编号，再发送 /bika 分区 <序号>",
                )
            docs = cached[1]
            index = int(token) - 1
            if not 0 <= index < len(docs):
                raise BikaError(f"分区序号超出范围（共 {len(docs)} 个）")
            return str(docs[index].get("title") or "")

        lowered = token.lower()
        exact = [c for c in categories if str(c.get("title") or "").lower() == lowered]
        if exact:
            return str(exact[0].get("title") or "")
        fuzzy = [c for c in categories if lowered in str(c.get("title") or "").lower()]
        if fuzzy:
            return str(fuzzy[0].get("title") or "")
        raise BikaError(
            f"没有找到分区「{token}」",
            hint="发送 /bika 分区 查看全部分区名称",
        )

    # ==================================================================
    # 搜索
    # ==================================================================
    async def _cmd_search(
        self, event: AstrMessageEvent, client: BikaClient, args: list[str]
    ) -> None:
        if not args:
            await self._send(event, "", [Comp.Plain("🔍 用法：/bika 搜索 <关键词> [页码]")])
            return
        words = list(args)
        page = 1
        if len(words) > 1 and words[-1].isdigit():
            page = max(1, int(words.pop()))
        keyword = " ".join(words).strip()
        if not keyword:
            await self._send(event, "", [Comp.Plain("🔍 用法：/bika 搜索 <关键词> [页码]")])
            return

        result = await client.search(keyword, page=page)
        docs = result["docs"][:]
        self._remember(event, "search", docs)
        text = format_search(result, keyword)

        cover = await self._fetch_cover(client, docs[0]) if docs else None
        if cover:
            path = self.pack_dir / f"search_{int(time.time())}.jpg"
            path.write_bytes(cover)
            await self._send(
                event,
                "",
                [Comp.Image.fromFileSystem(str(path))],
                retries=0,
                allow_text_fallback=False,
            )
        await self._send(event, "", [Comp.Plain(text)])

    # ==================================================================
    # 详情
    # ==================================================================
    async def _cmd_detail(
        self, event: AstrMessageEvent, client: BikaClient, args: list[str]
    ) -> None:
        if not args:
            await self._send(event, "", [Comp.Plain("📖 用法：/bika 详情 <漫画ID|序号>")])
            return
        comic_id = self._resolve_comic_id(event, args[0])
        comic = await client.comic(comic_id)
        text = format_detail(comic)
        cover = await self._fetch_cover(client, comic)
        if cover:
            path = self.pack_dir / f"detail_{comic_id}.jpg"
            path.write_bytes(cover)
            await self._send(
                event,
                "",
                [Comp.Image.fromFileSystem(str(path))],
                retries=0,
                allow_text_fallback=False,
            )
        await self._send(event, "", [Comp.Plain(text)])

    # ==================================================================
    # 章节列表
    # ==================================================================
    async def _cmd_episodes(
        self, event: AstrMessageEvent, client: BikaClient, args: list[str]
    ) -> None:
        if not args:
            await self._send(event, "", [Comp.Plain("📚 用法：/bika 章节 <漫画ID|序号> [页码]")])
            return
        comic_id = self._resolve_comic_id(event, args[0])
        page = int(args[1]) if len(args) > 1 and args[1].isdigit() else 1
        comic = await client.comic(comic_id)
        eps = await client.episodes(comic_id, page)
        docs = sorted(eps["docs"], key=lambda x: int(x.get("order") or 0))
        text = format_episodes(comic, docs, eps["page"], eps["pages"])
        await self._send(event, "", [Comp.Plain(text)])

    # ==================================================================
    # 收藏 / 签到
    # ==================================================================
    async def _cmd_favourite(
        self, event: AstrMessageEvent, client: BikaClient, args: list[str]
    ) -> None:
        if not args:
            await self._send(event, "", [Comp.Plain("💗 用法：/bika 收藏 <漫画ID|本页序号>")])
            return
        comic_id = self._resolve_comic_id(event, args[0])
        action = await client.toggle_favourite(comic_id)
        try:
            comic = await client.comic(comic_id)
            title = comic_title(comic)
        except BikaError:
            title = comic_id
        if action == "favourite":
            text = f"💗 已收藏《{title}》\n🆔 {comic_id}"
        elif action == "un_favourite":
            text = f"💔 已取消收藏《{title}》\n🆔 {comic_id}"
        else:
            text = f"ℹ️ 已提交操作（{action or '未知'}）\n🆔 {comic_id}"
        await self._send(event, "", [Comp.Plain(text)])

    async def _cmd_favourites(
        self, event: AstrMessageEvent, client: BikaClient, args: list[str]
    ) -> None:
        page = int(args[0]) if args and args[0].isdigit() else 1
        result = await client.favourites(page)
        docs = result["docs"]
        self._remember(event, "favourite", docs)
        if docs:
            cover = await self._fetch_cover(client, docs[0])
            if cover:
                path = self.pack_dir / f"fav_{int(time.time())}.jpg"
                path.write_bytes(cover)
                await self._send(
                    event,
                    "",
                    [Comp.Image.fromFileSystem(str(path))],
                    retries=0,
                    allow_text_fallback=False,
                )
        await self._send(event, "", [Comp.Plain(format_favourites(result))])

    async def _cmd_punch(self, event: AstrMessageEvent, client: BikaClient) -> None:
        res = await client.punch_in()
        status = str(res.get("status") or "").lower()
        if status == "ok":
            text = "✅ 签到成功！"
            extra = {
                k: v for k, v in res.items() if k != "status" and isinstance(v, (int, float, str))
            }
            if extra:
                text += "\n" + "，".join(f"{k}: {v}" for k, v in extra.items())
        elif status == "fail":
            text = "ℹ️ 今天已经签到过了～"
        else:
            text = f"ℹ️ 签到返回：{res or '空响应'}"
        await self._send(event, "", [Comp.Plain(text)])

    async def _cmd_push_test(
        self, event: AstrMessageEvent, client: BikaClient, args: list[str]
    ) -> None:
        targets = self._push_targets()
        if not targets:
            await self._send(
                event,
                "",
                [
                    Comp.Plain(
                        "❌ 还没有配置推送目标。\n"
                        "请在插件配置的 push_targets 里添加，例如：\n"
                        "二群=<BOT名>:GroupMessage:123456789\n"
                        "（发送 /bika 状态 可以查看当前会话的 umo，直接复制即可）"
                    )
                ],
            )
            return
        tt = "H24"
        for arg in args:
            key = arg.lower()
            if key in RANK_TYPES:
                tt = RANK_TYPES[key]
        label = f"手动推送 · {RANK_LABELS.get(tt, tt)}"
        ok = await self._push_rank(tt, label)
        await self._send(
            event,
            "",
            [Comp.Plain(f"📮 推送完成：成功 {ok}/{len(targets)} 个目标")],
        )

    # ==================================================================
    # 下载
    # ==================================================================
    async def _cmd_download(
        self, event: AstrMessageEvent, client: BikaClient, args: list[str]
    ) -> None:
        if not args:
            await self._send(
                event,
                "",
                [Comp.Plain("⬇️ 用法：/bika 下载 <漫画ID|序号> [章节] [格式] [@目标]")],
            )
            return

        comic_id = self._resolve_comic_id(event, args[0])
        rest = args[1:]
        fmt = str(self._cfg("pack_format", "图片"))
        fmt_explicit = False
        target_alias = ""
        chapter_spec = ""
        password_override = ""

        for arg in rest:
            low = arg.lower()
            if low.startswith("@"):
                target_alias = arg[1:]
            elif low.startswith("#") and len(arg) > 1:
                # 临时密码：/bika 下载 3 1 zip #abcd1234
                password_override = arg[1:]
            elif low in {f.lower() for f in PACK_FORMATS} or low in {
                "image",
                "images",
                "forward",
                "合并转发",
            }:
                fmt = {
                    "image": "图片",
                    "images": "图片",
                    "图片": "图片",
                    "zip": "zip",
                    "pdf": "pdf",
                    "长图": "长图",
                    "合并": "合并",
                    "forward": "合并",
                    "合并转发": "合并",
                }.get(low, fmt)
                fmt_explicit = True
            else:
                chapter_spec = arg

        # 发送优先级：没指定格式时直接按配置的优先级列表走；
        # 指定格式时把它放到最前面，其余按列表顺序回退。
        formats = self._format_chain(fmt if fmt_explicit else None)
        fmt = formats[0]

        if fmt in {"pdf", "长图"} and not pillow_available():
            await self._send(
                event,
                "",
                [Comp.Plain("❌ 服务器未安装 Pillow，暂时无法生成该格式。")],
            )
            return

        pack_password = self._resolve_pack_password(password_override)
        if pack_password and fmt in {"图片", "长图", "合并"}:
            await self._send(
                event,
                "",
                [Comp.Plain("ℹ️ 图片 / 长图 / 合并转发无法加密；如需加密请改用 zip 或 pdf 格式。")],
            )
        if pack_password and fmt == "zip" and not zip_encryption_available():
            await self._send(
                event,
                "",
                [Comp.Plain("⚠️ 未安装 pyzipper，本次将发送未加密的 ZIP。")],
            )
        if pack_password and fmt == "pdf" and not pdf_encryption_available():
            await self._send(
                event,
                "",
                [Comp.Plain("⚠️ 当前环境无法加密 PDF，本次将发送未加密的 PDF。")],
            )

        target = ""
        if target_alias:
            target, error = self._resolve_push_target(event, target_alias)
            if error:
                await self._send(event, "", [Comp.Plain(error)])
                return

        comic = await client.comic(comic_id)
        episodes = await client.all_episodes(comic_id)
        if not episodes:
            await self._send(event, "", [Comp.Plain("❌ 该漫画没有可下载的章节。")])
            return

        selected = self._parse_chapter_spec(chapter_spec, episodes)
        if not selected:
            await self._send(
                event,
                "",
                [Comp.Plain("❌ 没有匹配的章节。可用：1 / 1-3 / 1,3,5 / 最新3 / all")],
            )
            return

        max_chapters = max(1, int(self._cfg("max_chapters_per_task", 3)))
        if len(selected) > max_chapters:
            selected = selected[:max_chapters]
            logger.info("章节数超过上限，已截断为 %s 话", max_chapters)
            await self._send(
                event,
                "",
                [Comp.Plain(f"⚠️ 单次最多下载 {max_chapters} 话，已自动截取前 {max_chapters} 话。")],
            )

        max_images = max(1, int(self._cfg("max_images_per_task", 200)))
        title = comic_title(comic)
        target_note = f"（推送到 {target_alias}）" if target else ""
        start_text = (
            f"⬇️ 开始下载《{title}》{target_note}\n"
            f"章节：{'、'.join(str(e.get('order')) for e in selected)}\n"
            f"格式：{fmt}　线路：{client.api_base}"
        )
        if pack_password and fmt in {"zip", "pdf"}:
            start_text += "\n🔒 已启用密码保护，密码会随文件一起发送。"
        if fmt == "图片":
            estimated = self._estimate_images(comic, selected, max_images)
            batch = max(1, min(int(self._cfg("send_batch", 3)), 10))
            if estimated / batch > 20:
                start_text += (
                    f"\n\n💡 预计发送约 {max(1, estimated // batch)} 条图片消息，"
                    "若遇发送失败可改用 `zip` 格式。"
                )
        await self._send(event, "", [Comp.Plain(start_text)])

        results = await self._download_chapters(event, client, comic_id, selected, max_images)
        if not results:
            await self._send(event, "", [Comp.Plain("❌ 下载失败，没有拿到任何图片。")])
            return

        # 按优先级依次尝试；已完整发送的章节会跳过，未完成的部分继续用下一种格式
        formats = self._format_chain(fmt if fmt_explicit else None)
        done_orders: set[int] = set()
        failed_msgs = 0
        used_fmt = formats[0]
        remaining = list(results)

        for index, attempt_fmt in enumerate(formats):
            if not remaining:
                break
            if index > 0:
                await self._send(
                    event,
                    "",
                    [
                        Comp.Plain(
                            f"↩️ 「{formats[index - 1]}」未全部发出，"
                            f"改用「{attempt_fmt}」继续发送剩余部分…"
                        )
                    ],
                    retries=0,
                )
            used_fmt = attempt_fmt
            stats = await self._deliver(
                event, client, comic, remaining, attempt_fmt, target, pack_password
            )
            done_orders |= set(stats.get("done") or ())
            failed_msgs += int(stats.get("failed") or 0)
            remaining = [r for r in results if r.order not in done_orders]

        title = comic_title(comic)
        total = sum(len(r.images) for r in results)
        if not done_orders:
            summary = (
                f"❌ 《{title}》发送失败：已尝试 {'、'.join(formats)} 均未成功。\n"
                f"🆔 {comic_id}\n"
                "图片已缓存，可稍后重发，或检查 QQ 上传通道 / 风控。"
            )
        elif remaining:
            summary = (
                f"⚠️ 《{title}》部分章节未发出（已完成 {len(done_orders)}/{len(results)} 话，"
                f"最后尝试：{used_fmt}）\n"
                f"🆔 {comic_id}"
            )
        elif failed_msgs:
            summary = (
                f"⚠️ 《{title}》已发出，期间有 {failed_msgs} 条消息失败后由后续格式补发\n"
                f"🆔 {comic_id}"
            )
        else:
            summary = (
                f"🎉 《{title}》发送完成（{used_fmt}），共 {len(results)} 话 / {total} 张\n"
                f"🆔 {comic_id}"
            )
        await self._send(event, target, [Comp.Plain(summary)], retries=0)

        if target:
            await self._send(
                event,
                "",
                [Comp.Plain(f"✅ 已推送到「{target_alias}」。")],
            )

    # 配置/指令里的格式别名（大小写不敏感，兼容用户手写 PDF/ZIP）
    _FORMAT_ALIASES: ClassVar[dict[str, str]] = {
        "image": "图片",
        "images": "图片",
        "图片": "图片",
        "zip": "zip",
        "压缩包": "zip",
        "pdf": "pdf",
        "长图": "长图",
        "long": "长图",
        "合并": "合并",
        "合并转发": "合并",
        "forward": "合并",
        "node": "合并",
        "nodes": "合并",
    }

    @classmethod
    def _normalize_format(cls, name) -> str | None:
        """把用户写的格式名规范成 PACK_FORMATS 里的值。"""
        text = str(name or "").strip()
        if not text:
            return None
        return cls._FORMAT_ALIASES.get(text.lower()) or cls._FORMAT_ALIASES.get(text)

    def _format_chain(self, requested: str | None) -> list[str]:
        """构造发送格式链。

        - 未指定格式：直接使用配置 ``pack_fallback`` 的顺序（即"选项排序"）；
        - 指定了格式：该格式排第一，后面接 ``pack_fallback`` 的其余项。
        列表为空时退回 ``pack_format``。格式名大小写不敏感。
        """
        priority = self._cfg("pack_fallback", []) or []
        if isinstance(priority, str):
            priority = [priority]

        chain: list[str] = []
        for item in priority:
            name = self._normalize_format(item)
            if name and name not in chain:
                chain.append(name)
        if not chain:
            chain = [self._normalize_format(self._cfg("pack_format", "图片")) or "图片"]

        name = self._normalize_format(requested)
        if name:
            chain = [name] + [item for item in chain if item != name]
        return chain

    def _file_stem(self, title: str, order: int, comic_id: str) -> str:
        """生成上传用文件名前缀。

        QQ 群文件会对**文件名**做关键词风控（命中色情词直接 -134 上传失败），
        所以默认用中性名，标题只保留在消息文字里。
        """
        if not bool(self._cfg("safe_filenames", True)):
            return f"{safe_filename(title)}_{order:03d}"
        digest = hashlib.md5(f"{comic_id}:{order}".encode("utf-8")).hexdigest()[:6]
        return f"bika_{order:03d}_{digest}"

    def _file_stem_multi(self, orders: list[int], comic_id: str) -> str:
        """多话合并成单个文件时的中性文件名前缀。"""
        orders = list(orders) or [1]
        if not bool(self._cfg("safe_filenames", True)):
            if len(orders) == 1:
                return f"{safe_filename(comic_id)}_{orders[0]:03d}"
            return f"{safe_filename(comic_id)}_{orders[0]:03d}-{orders[-1]:03d}"
        key = f"{comic_id}:{','.join(str(o) for o in orders)}"
        digest = hashlib.md5(key.encode("utf-8")).hexdigest()[:6]
        return f"bika_{orders[0]:03d}_{digest}"

    def _resolve_pack_password(self, override: str = "") -> str:
        """确定本次打包密码：指令 #密码 > 配置随机密码 > 配置固定密码。"""
        override = (override or "").strip()
        if override:
            return override
        if bool(self._cfg("pack_password_random", False)):
            length = int(self._cfg("pack_password_length", 6))
            return random_password(length)
        return str(self._cfg("pack_password", "") or "").strip()

    @staticmethod
    def _estimate_images(comic: dict, selected: list[dict], limit: int) -> int:
        """粗略估算本次要发的图片数（用于提前提示消息条数）。"""
        try:
            pages = int(comic.get("pagesCount") or 0)
            eps = int(comic.get("epsCount") or 0)
        except (TypeError, ValueError):
            return 0
        if pages <= 0 or eps <= 0:
            return 0
        per_ep = max(1, pages // max(1, eps))
        return min(limit, per_ep * max(1, len(selected)))

    def _resolve_push_target(self, event: AstrMessageEvent, alias: str) -> tuple[str, str]:
        """解析推送目标，返回 ``(umo, 错误信息)``。

        支持三种写法：
        * ``@别名``：配置项 ``push_targets`` 里的别名；
        * ``@g群号``：直接推送到该群；
        * ``@uQQ号``：直接推送给该用户（私聊）。
        """
        alias = (alias or "").strip().lstrip("@")
        if not alias:
            return "", ""
        targets = self._push_targets()
        if alias in targets:
            return targets[alias], ""
        # 大小写不敏感地匹配别名
        for key, umo in targets.items():
            if key.lower() == alias.lower():
                return umo, ""
        match = re.fullmatch(r"([gG]|[uU])(\d{4,})", alias)
        if match:
            current = event.unified_msg_origin or ""
            platform_id = current.split(":", 1)[0] if ":" in current else ""
            if not platform_id:
                return "", "❌ 无法识别当前平台，暂时不能用 @g / @u 直接指定目标。"
            kind = "GroupMessage" if match.group(1).lower() == "g" else "FriendMessage"
            return f"{platform_id}:{kind}:{match.group(2)}", ""
        return (
            "",
            f"❌ 未找到推送目标「{alias}」。可用 @别名（在 push_targets 中配置）、"
            "@g群号 或 @uQQ号。",
        )

    def _parse_chapter_spec(self, spec: str, episodes: list[dict]) -> list[dict]:
        """解析章节参数，返回按 order 升序的章节列表。"""
        orders = sorted(int(e.get("order") or 0) for e in episodes)
        if not orders:
            return []
        spec = (spec or "").strip()
        if not spec:
            # 缺省只下最新一话，避免误发整本
            return episodes[-1:]
        if spec.lower() == "all" or spec in {"全部", "所有"}:
            return episodes

        if spec.startswith("最新"):
            tail = spec[2:].strip()
            count = int(tail) if tail.isdigit() else 1
            count = max(1, count)
            return episodes[-count:]

        wanted: set[int] = set()
        for part in re.split(r"[,，]", spec):
            part = part.strip()
            if not part:
                continue
            match = re.fullmatch(r"(\d+)\s*[-~]\s*(\d+)", part)
            if match:
                start, end = int(match.group(1)), int(match.group(2))
                wanted.update(range(min(start, end), max(start, end) + 1))
            elif part.isdigit():
                wanted.add(int(part))
        return [e for e in episodes if int(e.get("order") or 0) in wanted]

    async def _download_chapters(
        self,
        event: AstrMessageEvent,
        client: BikaClient,
        comic_id: str,
        episodes: list[dict],
        max_images: int,
    ) -> list[ChapterResult]:
        """逐话下载，进度与完成提示都发到当前会话（内容稍后发到目标会话）。"""
        concurrency = max(1, min(int(self._cfg("concurrency", 6)), 16))
        downloader = ChapterDownloader(client, concurrency=concurrency)
        results: list[ChapterResult] = []
        remaining = max_images
        comic_dir = self.download_dir / safe_filename(comic_id, "comic", 40)

        for episode in episodes:
            if remaining <= 0:
                await self._send(
                    event,
                    "",
                    [Comp.Plain(f"⚠️ 已达单次下载上限 {max_images} 张，剩余章节未下载。")],
                )
                break
            order = int(episode.get("order") or 0)
            ep_title = str(episode.get("title") or f"第{order}话")
            out_dir = comic_dir / f"{order:03d}_{safe_filename(ep_title, 'ep', 30)}"

            last_notice = 0
            total_pages = 1

            async def progress(done: int, total: int, failed: int, _title: str = ep_title) -> None:
                nonlocal last_notice, total_pages
                total_pages = total
                if not bool(self._cfg("progress_notify", True)):
                    return
                if total < int(self._cfg("progress_min_pages", 30)):
                    return
                percent = int(done * 100 / max(1, total))
                step = max(5, int(self._cfg("progress_step_pct", 25)))
                if percent >= last_notice + step or done == total:
                    last_notice = percent
                    await self._send(
                        event,
                        "",
                        [Comp.Plain(f"⏳ {_title} 下载中 {done}/{total}（{percent}%）")],
                    )

            result = await downloader.download(
                comic_id,
                order,
                out_dir,
                title=ep_title,
                progress=progress,
                limit=remaining,
            )
            if result.images:
                remaining -= len(result.images)
                results.append(result)
                await self._send(
                    event,
                    "",
                    [
                        Comp.Plain(
                            f"✅ {ep_title} 完成：{len(result.images)} 张 / {result.size_text}"
                        )
                    ],
                )
            else:
                await self._send(
                    event,
                    "",
                    [Comp.Plain(f"❌ {ep_title} 下载失败（{total_pages} 页均未成功）")],
                )
        return results

    # ==================================================================
    # 发送
    # ==================================================================
    async def _deliver(
        self,
        event: AstrMessageEvent,
        client: BikaClient,
        comic: dict,
        results: list[ChapterResult],
        fmt: str,
        target: str,
        password: str = "",
    ) -> dict:
        """按指定格式发送，返回统计信息（总结由上层决定）。

        Returns:
            ``{"sent": 成功条数, "failed": 失败条数, "skipped": 跳过条数,
            "aborted": 是否因连续失败中止, "format": 实际格式}``
        """
        comic_id = str(comic.get("_id") or "")
        title = comic_title(comic)
        max_send_mb = int(self._cfg("max_send_mb", 50))
        upload_iv = float(self._cfg("upload_interval", 3.0) or 0)
        forward_iv = float(self._cfg("forward_interval", 5.0) or 0)
        stats = {
            "sent": 0,
            "failed": 0,
            "skipped": 0,
            "streak": 0,
            "aborted": False,
            "done": set(),
        }

        async def send(
            chain: list,
            retries: int = 1,
            fallback: bool = True,
            interval: float | None = None,
        ) -> bool:
            """发送并累计成功/失败次数，连续失败时标记中止。"""
            ok = await self._send(
                event,
                target,
                chain,
                retries=retries,
                allow_text_fallback=fallback,
                min_interval=interval,
            )
            if ok:
                stats["sent"] += 1
                stats["streak"] = 0
            else:
                stats["failed"] += 1
                stats["streak"] += 1
                if stats["streak"] >= 2:
                    stats["aborted"] = True
            return ok

        try:
            if fmt == "zip":
                zip_pwd = password if zip_encryption_available() else ""
                note = ""
                if zip_pwd:
                    note = (
                        f"\n🔒 解压密码：{zip_pwd}"
                        if bool(self._cfg("pack_password_notify", True))
                        else "\n🔒 已加密（密码未在消息中提示）"
                    )
                # 整次下载的所有章节打成一个 ZIP（不分段发送）
                orders = [result.order for result in results]
                stem = self._file_stem_multi(orders, comic_id)
                out = self.pack_dir / f"{stem}.zip"
                all_paths: list[Path] = []
                arcnames: list[str] = []
                for result in results:
                    prefix = f"{result.order:03d}/"
                    for index, path in enumerate(result.images, start=1):
                        all_paths.append(path)
                        arcnames.append(f"{prefix}{index:03d}{path.suffix}")
                if all_paths:
                    await asyncio.to_thread(
                        zip_images,
                        all_paths,
                        out,
                        "",
                        zip_pwd,
                        arcnames,
                    )
                    size = out.stat().st_size
                    if size > max_send_mb * 1024 * 1024:
                        stats["skipped"] += 1
                        await self._send(
                            event,
                            target,
                            [
                                Comp.Plain(
                                    f"⚠️ {out.name} 体积 {human_size(size)}，"
                                    f"超过 {max_send_mb}MB 限制，已跳过发送。"
                                )
                            ],
                        )
                    else:
                        label = f"第 {orders[0]} 话" if len(orders) == 1 else (
                            f"第 {orders[0]}-{orders[-1]} 话（共 {len(orders)} 话）"
                        )
                        if await send(
                            [
                                Comp.Plain(
                                    f"📦 {title} · {label} · {len(all_paths)} 张{note}"
                                ),
                                Comp.File(name=out.name, file=str(out)),
                            ],
                            interval=upload_iv,
                        ):
                            stats["done"].update(orders)

            elif fmt == "pdf":
                pdf_pwd = password if pdf_encryption_available() else ""
                note = ""
                if pdf_pwd:
                    note = (
                        f"\n🔒 打开密码：{pdf_pwd}"
                        if bool(self._cfg("pack_password_notify", True))
                        else "\n🔒 已加密（密码未在消息中提示）"
                    )
                # 整次下载的所有章节合成一个 PDF（不分卷）
                orders = [result.order for result in results]
                all_images: list[Path] = []
                for result in results:
                    all_images.extend(result.images)
                if all_images:
                    stem = self._file_stem_multi(orders, comic_id)
                    out = self.pack_dir / f"{stem}.pdf"
                    await asyncio.to_thread(
                        pdf_from_images_single,
                        all_images,
                        out,
                        pdf_pwd,
                    )
                    size = out.stat().st_size
                    if size > max_send_mb * 1024 * 1024:
                        stats["skipped"] += 1
                        await self._send(
                            event,
                            target,
                            [
                                Comp.Plain(
                                    f"⚠️ {out.name} 体积 {human_size(size)}，"
                                    f"超过 {max_send_mb}MB 限制，已跳过发送。"
                                )
                            ],
                        )
                    else:
                        label = f"第 {orders[0]} 话" if len(orders) == 1 else (
                            f"第 {orders[0]}-{orders[-1]} 话（共 {len(orders)} 话）"
                        )
                        if await send(
                            [
                                Comp.Plain(
                                    f"📄 {title} · {label} · {len(all_images)} 页{note}"
                                ),
                                Comp.File(name=out.name, file=str(out)),
                            ],
                            interval=upload_iv,
                        ):
                            stats["done"].update(orders)

            elif fmt == "长图":
                for result in results:
                    stem = f"{safe_filename(title)}_{result.order:03d}"
                    outs = await asyncio.to_thread(
                        long_image_from_images,
                        result.images,
                        self.pack_dir,
                        stem,
                    )
                    chapter_ok = True
                    for out in outs:
                        size = out.stat().st_size
                        if size > max_send_mb * 1024 * 1024:
                            out = prepare_for_send(out, max_send_mb * 1024 * 1024, 1200)
                        chapter_ok = (
                            await send(
                                [
                                    Comp.Plain(f"🖼️ {title} · 第 {result.order} 话"),
                                    Comp.Image.fromFileSystem(str(out)),
                                ],
                                interval=upload_iv,
                            )
                            and chapter_ok
                        )
                        if stats["aborted"]:
                            break
                    if chapter_ok:
                        stats["done"].add(result.order)
                    if stats["aborted"]:
                        break

            elif fmt == "合并":
                await self._deliver_forward(event, title, results, stats, send, forward_iv)

            else:  # 逐张图片
                batch = max(1, min(int(self._cfg("send_batch", 5)), 10))
                compress = bool(self._cfg("compress_send", True))
                max_bytes = int(self._cfg("max_image_mb", 5)) * 1024 * 1024
                for result in results:
                    await send(
                        [
                            Comp.Plain(
                                f"📖 {title} · 第 {result.order} 话（{len(result.images)} 张）"
                            )
                        ]
                    )
                    chapter_ok = True
                    for index in range(0, len(result.images), batch):
                        if stats["aborted"]:
                            break
                        chunk = result.images[index : index + batch]
                        chain: list = []
                        for path in chunk:
                            send_path = (
                                await asyncio.to_thread(prepare_for_send, path, max_bytes)
                                if compress
                                else path
                            )
                            chain.append(Comp.Image.fromFileSystem(str(send_path)))
                        chapter_ok = await send(chain) and chapter_ok
                    if chapter_ok:
                        stats["done"].add(result.order)
                    if stats["aborted"]:
                        break
        except Exception as exc:
            logger.exception("哔咔打包/发送失败")
            stats["failed"] += 1
            await self._send(
                event,
                "",
                [Comp.Plain(f"❌ {fmt} 打包或发送失败：{exc}")],
                retries=0,
            )

        stats["format"] = fmt
        return stats

    async def _deliver_forward(
        self,
        event: AstrMessageEvent,
        title: str,
        results: list[ChapterResult],
        stats: dict,
        send,
        interval: float = 5.0,
    ) -> None:
        """合并聊天记录（OneBot v11 合并转发）发送。

        每若干张图打包成一个 Node，多个 Node 合成一条转发消息，
        走转发通道，可规避直接发图的图片风控。
        """
        self_id = str(event.get_self_id() or "0")
        name = (str(self._cfg("forward_name", "漫画分享")) or "漫画分享")[:12]
        per_node = max(1, min(int(self._cfg("forward_images_per_node", 2)), 10))
        nodes_per_msg = max(1, min(int(self._cfg("forward_nodes_per_msg", 3)), 20))
        max_bytes = max(256 * 1024, int(self._cfg("forward_image_mb", 1)) * 1024 * 1024)

        for result in results:
            images = result.images
            nodes: list = []
            for index in range(0, len(images), per_node):
                chunk = images[index : index + per_node]
                content: list = [
                    Comp.Plain(
                        f"《{title}》第 {result.order} 话 "
                        f"{index + 1}-{index + len(chunk)}/{len(images)}"
                    )
                ]
                for path in chunk:
                    send_path = await asyncio.to_thread(prepare_for_send, path, max_bytes, 1600)
                    content.append(Comp.Image.fromFileSystem(str(send_path)))
                nodes.append(Comp.Node(content=content, name=name, uin=self_id))

            chapter_ok = True
            for index in range(0, len(nodes), nodes_per_msg):
                if stats["aborted"]:
                    break
                batch = nodes[index : index + nodes_per_msg]
                chapter_ok = await send([Comp.Nodes(batch)], interval=interval) and chapter_ok
            if chapter_ok:
                stats["done"].add(result.order)
            if stats["aborted"]:
                break

    # ==================================================================
    # 定时推送（日榜 / 周榜 / 月榜）
    # ==================================================================
    async def _schedule_loop(self) -> None:
        """后台循环：每分钟检查一次是否有到点的排行榜推送。"""
        await asyncio.sleep(20)
        while True:
            try:
                await self._check_schedules()
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("哔咔定时推送检查出错")
            await asyncio.sleep(60)

    @staticmethod
    def _parse_hhmm(text, default: tuple[int, int] = (9, 0)) -> tuple[int, int]:
        match = re.fullmatch(r"(\d{1,2}):(\d{2})", str(text or "").strip())
        if not match:
            return default
        hour, minute = int(match.group(1)), int(match.group(2))
        if not (0 <= hour <= 23 and 0 <= minute <= 59):
            return default
        return hour, minute

    async def _check_schedules(self) -> None:
        """按配置检查日/周/月榜是否到点，到点则推送并记录状态。"""
        if not self._push_targets():
            return
        now = datetime.now()
        state = self._load_push_state()
        week = now.isocalendar()
        jobs = [
            (
                "daily",
                "push_daily_enable",
                "push_daily_time",
                "H24",
                now.strftime("%Y-%m-%d"),
                None,
            ),
            (
                "weekly",
                "push_weekly_enable",
                "push_weekly_time",
                "D7",
                f"{week.year}-W{week.week:02d}",
                ("weekday", int(self._cfg("push_weekly_day", 1))),
            ),
            (
                "monthly",
                "push_monthly_enable",
                "push_monthly_time",
                "D30",
                now.strftime("%Y-%m"),
                ("day", int(self._cfg("push_monthly_day", 1))),
            ),
        ]
        for kind, enable_key, time_key, tt, period_key, day_filter in jobs:
            if not bool(self._cfg(enable_key, True)):
                continue
            if state.get(kind) == period_key:
                continue
            if day_filter is not None:
                mode, value = day_filter
                if mode == "weekday" and now.isoweekday() != value:
                    continue
                if mode == "day" and now.day != value:
                    continue
            hour, minute = self._parse_hhmm(self._cfg(time_key, "09:00"))
            due = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
            if now < due:
                continue
            if now - due > timedelta(hours=int(self._cfg("push_max_delay_hours", 6))):
                continue
            try:
                sent = await self._push_rank(tt, f"{kind} 定时推送")
            except BikaError as exc:
                logger.warning("哔咔定时推送失败：%s", exc.message)
                continue
            logger.info("哔咔%s定时推送完成，成功 %s 个目标", kind, sent)
            state[kind] = period_key
            self._save_push_state(state)

    async def _push_rank(self, tt: str, label: str) -> int:
        """把某个榜单推送到所有 push_targets，返回成功的目标数。"""
        client = self._ensure_client()
        size = max(1, min(int(self._cfg("rank_push_size", 10)), 30))
        comics = (await client.leaderboard(tt))[:size]
        if not comics:
            return 0
        text = f"📅 哔咔{label}\n" + format_rank(comics, tt, with_tip=False)

        image_path: Path | None = None
        if bool(self._cfg("rank_collage", True)) and pillow_available():
            top = comics[: min(len(comics), 10)]
            gathered = await asyncio.gather(
                *(self._fetch_cover(client, comic) for comic in top),
                return_exceptions=True,
            )
            covers = [
                data if isinstance(data, (bytes, bytearray)) and data else None
                for data in gathered
            ]
            if any(c is not None for c in covers):
                out = self.pack_dir / f"rank_push_{tt}_{int(time.time())}.jpg"
                try:
                    await asyncio.to_thread(rank_collage, covers, out)
                    image_path = out
                except Exception as exc:
                    logger.warning("生成推送封面拼图失败：%s", exc)

        sent = 0
        for umo in self._push_targets().values():
            if image_path is not None:
                ok_img = await self._push_to(
                    umo, [Comp.Image.fromFileSystem(str(image_path))]
                )
                small = image_path
                if not ok_img:
                    small = await asyncio.to_thread(
                        prepare_for_send, image_path, 150 * 1024, 1000
                    )
                    ok_img = await self._push_to(
                        umo, [Comp.Image.fromFileSystem(str(small))]
                    )
                if not ok_img:
                    await self._push_to(
                        umo,
                        [Comp.File(name=f"bika_rank_{tt}.jpg", file=str(small))],
                    )
            if await self._push_to(umo, [Comp.Plain(text)]):
                sent += 1
        return sent

    async def _push_to(self, umo: str, chain: list) -> bool:
        """主动发送到指定会话（不带 event）。"""
        await self._throttle()
        for attempt in range(2):
            try:
                await self.context.send_message(umo, MessageChain(chain=chain))
                return True
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.warning("哔咔主动推送失败（第 %s/2 次，%s）：%s", attempt + 1, umo, exc)
                if attempt == 0:
                    await asyncio.sleep(2)
        return False

    def _load_push_state(self) -> dict:
        try:
            if self._push_state_file.exists():
                data = json.loads(self._push_state_file.read_text("utf-8"))
                return data if isinstance(data, dict) else {}
        except Exception as exc:
            logger.warning("读取哔咔推送状态失败：%s", exc)
        return {}

    def _save_push_state(self, state: dict) -> None:
        try:
            self._push_state_file.write_text(json.dumps(state, ensure_ascii=False), "utf-8")
        except Exception as exc:
            logger.warning("保存哔咔推送状态失败：%s", exc)

    # ==================================================================
    # 状态
    # ==================================================================
    async def _status_text(self, client: BikaClient, event: AstrMessageEvent) -> str:
        payload = client.token_payload() if client.token else {}
        lines = ["🩺 哔咔插件状态"]
        if client.token:
            expire = client.token_expire_at
            left = max(0, expire - int(time.time())) // 3600 if expire else -1
            lines.append(f"👤 账号：{payload.get('name') or client.account}")
            lines.append("🔑 登录：正常" + (f"（约 {left} 小时后过期）" if left >= 0 else ""))
        else:
            lines.append("🔑 登录：未登录（发送任意查询指令会自动登录）")
        lines.append(f"🌐 线路：{client.api_base}")
        lines.append(f"🖼️ 图片：{self._cfg('image_quality', 'medium')}")
        lines.append(f"📦 默认格式：{self._cfg('pack_format', '图片')}")
        total_size, count = self._cache_stats()
        lines.append(f"💾 缓存：{count} 个文件 / {human_size(total_size)}")
        lines.append(f"🧩 会话：{event.unified_msg_origin}")
        lines.append("⏰ 定时推送：" + self._schedule_summary())
        targets = self._push_targets()
        if targets:
            lines.append("📮 推送目标：" + "、".join(targets.keys()))
        else:
            lines.append("📮 推送目标：未配置（push_targets）")
        return "\n".join(lines)

    def _schedule_summary(self) -> str:
        parts = []
        if bool(self._cfg("push_daily_enable", True)):
            hour, minute = self._parse_hhmm(self._cfg("push_daily_time", "09:00"))
            parts.append(f"日榜 {hour:02d}:{minute:02d}")
        if bool(self._cfg("push_weekly_enable", True)):
            hour, minute = self._parse_hhmm(self._cfg("push_weekly_time", "09:00"))
            day = int(self._cfg("push_weekly_day", 1))
            parts.append(
                f"周榜 周{'一二三四五六日'[max(1, min(day, 7)) - 1]} {hour:02d}:{minute:02d}"
            )
        if bool(self._cfg("push_monthly_enable", True)):
            hour, minute = self._parse_hhmm(self._cfg("push_monthly_time", "09:00"))
            parts.append(f"月榜 {int(self._cfg('push_monthly_day', 1))} 日 {hour:02d}:{minute:02d}")
        return "；".join(parts) if parts else "未开启"

    # ==================================================================
    # 缓存
    # ==================================================================
    def _cache_stats(self) -> tuple[int, int]:
        total = 0
        count = 0
        for root in (self.download_dir, self.pack_dir):
            if not root.exists():
                continue
            for path in root.rglob("*"):
                if path.is_file():
                    count += 1
                    try:
                        total += path.stat().st_size
                    except OSError:
                        continue
        return total, count

    def _cleanup_cache(self) -> None:
        """删除超过 cache_days 天的下载与打包文件。"""
        days = int(self._cfg("cache_days", 7))
        if days <= 0:
            return
        deadline = time.time() - days * 86400
        removed = 0
        for root in (self.download_dir, self.pack_dir, self.cover_dir):
            if not root.exists():
                continue
            deadline_root = (
                time.time() - max(days, 30) * 86400 if root == self.cover_dir else deadline
            )
            for path in sorted(root.rglob("*"), reverse=True):
                try:
                    if path.is_file() and path.stat().st_mtime < deadline_root:
                        path.unlink()
                        removed += 1
                    elif path.is_dir() and not any(path.iterdir()):
                        path.rmdir()
                except OSError:
                    continue
        if removed:
            logger.info("哔咔插件清理了 %s 个过期缓存文件", removed)
