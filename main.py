"""梗采集器：从 B 站字幕抽取网络梗，落本地库并同步到「梗百科」。"""

from __future__ import annotations

import asyncio
import re
from pathlib import Path
from typing import Any

from astrbot.api import logger
from astrbot.api.event import AstrMessageEvent, filter
from astrbot.api.provider import ProviderRequest
from astrbot.api.star import Context, Star, register

from .harvester import __version__
from .harvester.api import WebApi
from .harvester.auth import AuthManager
from .harvester.bili.client import BiliClient
from .harvester.bili.http import AiohttpTransport
from .harvester.bili.urls import parse_target
from .harvester.config import Settings
from .harvester.constants import DB_FILENAME, ERROR_MESSAGES, PLUGIN_NAME, ErrorCode
from .harvester.extractor import MemeExtractor
from .harvester.llm import LLMService
from .harvester.memewiki import MemewikiAdapter
from .harvester.pipeline import VideoPipeline, VideoResult
from .harvester.search import MemeSearch, scope_for_event
from .harvester.sources.asr import Transcriber
from .harvester.sources.classify import classify_url
from .harvester.sources.media import MediaResolver
from .harvester.sources.webpage import WebPageResolver
from .harvester.storage import Storage
from .harvester.tasks import TaskQueue
from .harvester.tempstore import TempStore

try:  # 4.9.2+ 提供 StarTools
    from astrbot.core.star.star_tools import StarTools
except Exception:  # pragma: no cover
    StarTools = None  # type: ignore[assignment]


def _data_dir() -> Path:
    if StarTools is not None:
        try:
            return StarTools.get_data_dir(PLUGIN_NAME)
        except Exception:  # pragma: no cover - 直接实例化（测试）
            pass
    base = Path.home() / ".astrbot" / "data" / "plugin_data"
    path = base / PLUGIN_NAME
    path.mkdir(parents=True, exist_ok=True)
    return path


@register(
    PLUGIN_NAME,
    "MemeHarvester",
    "从 B 站字幕自动抽取网络梗，支持合集批量解析、WebUI 管理与梗百科同步",
    __version__,
    "https://github.com/AKXS10/astrbot_plugin_meme_harvester",
)
class MemeHarvesterPlugin(Star):
    def __init__(self, context: Context, config: dict | None = None) -> None:
        super().__init__(context)
        self.raw_config = dict(config or {})
        self.version = __version__
        self.data_dir = _data_dir()
        self.data_dir.mkdir(parents=True, exist_ok=True)

        self.storage = Storage(self.data_dir / DB_FILENAME)
        self.client = BiliClient(AiohttpTransport())
        self.llm = LLMService(context, self._get_settings)
        self.extractor = MemeExtractor(self.llm.complete_json)
        self.transcriber = Transcriber(self._get_settings, logger=logger)
        self.media = MediaResolver(
            AiohttpTransport(), self._get_settings, transcriber=self.transcriber, logger=logger
        )
        self.web = WebPageResolver(AiohttpTransport(), self._get_settings, logger=logger)
        self.temp = TempStore(self.data_dir / "temp", logger=logger)
        self.pipeline = VideoPipeline(
            self.client,
            self.storage,
            self.extractor,
            self._get_settings,
            logger=logger,
            media_resolver=self.media,
            web_resolver=self.web,
            tmp_root=self.data_dir / "tmp",
            asr=self.transcriber,
            temp_store=self.temp,
        )
        self.queue = TaskQueue(
            self.storage,
            self.pipeline,
            self._get_settings,
            sync_fn=self._sync_memewiki,
            logger=logger,
        )
        self.auth = AuthManager(self.storage, self.client, self.data_dir, logger=logger)
        self.memewiki = MemewikiAdapter(
            context, self.storage, self.data_dir, logger=logger,
            settings_getter=self._get_settings,
        )
        self.search = MemeSearch(self.storage, self._get_settings)
        self.web_api = WebApi(self)

        self._settings = Settings.from_config(self.raw_config)
        self._ready = False
        self._start_lock = asyncio.Lock()

        self.web_api.register(context)

    # ------------------------------------------------------------ 生命周期

    def _get_settings(self) -> Settings:
        return self._settings

    def settings(self) -> Settings:
        return self._settings

    async def ensure_started(self) -> None:
        """首个请求 / 事件到达时懒初始化（Star 的构造函数是同步的）。"""
        if self._ready:
            return
        async with self._start_lock:
            if self._ready:
                return
            await self.storage.open()
            await self.reload_settings()
            await self.auth.restore()
            await self.queue.start()
            await self._cleanup_temp()
            await self._cleanup_raw()
            self._temp_task = asyncio.create_task(self._temp_loop())
            self._ready = True
            logger.info("[meme_harvester] 初始化完成，数据目录 %s", self.data_dir)

    async def reload_settings(self) -> Settings:
        overrides = await self.storage.get_settings()
        merged = Settings.from_config(self.raw_config).merge(overrides)
        self._settings = merged
        interval = float(merged.request_interval)
        self.client.interval = interval
        self.client.risk_cooldown = float(merged.risk_cooldown)
        # user_agent 是暴露给用户的配置项：漏同步会让设置页改了不生效。
        self.client.user_agent = merged.user_agent or self.client.user_agent
        return merged

    async def terminate(self) -> None:
        task = getattr(self, "_temp_task", None)
        if task is not None:
            task.cancel()
            try:
                await task
            except (asyncio.CancelledError, Exception):  # noqa: BLE001
                pass
        # 逐个资源独立收尾：半初始化（_ready 仍为 False，例如 storage.open() 之后
        # queue.start() 抛错）也要把已经打开的 sqlite 句柄关掉，否则热重载撞
        # database is locked。每步各自兜异常，一个失败不影响后面的清理。
        closers: list[tuple[str, Any]] = [
            ("queue", getattr(self.queue, "shutdown", None)),
            ("client", getattr(self.client, "close", None)),
            ("media", getattr(self.media, "close", None)),
            ("web", getattr(self.web, "close", None)),
            ("storage", getattr(self.storage, "close", None)),
        ]
        self._ready = False
        for name, closer in closers:
            if closer is None:
                continue
            try:
                await closer()
            except Exception:  # noqa: BLE001
                logger.exception("[meme_harvester] 关闭 %s 时出错", name)

    # ------------------------------------------------------------ 临时文件

    async def _cleanup_temp(self) -> int:
        days = int(getattr(self._settings, "temp_retention_days", 3) or 3)
        try:
            return await asyncio.to_thread(self.temp.cleanup, days)
        except Exception:  # noqa: BLE001
            logger.exception("[meme_harvester] 清理字幕临时文件失败")
            return 0

    async def _cleanup_raw(self) -> int:
        days = int(getattr(self._settings, "raw_retention_days", 30))
        try:
            return await self.storage.purge_raw_transcripts(days)
        except Exception:  # noqa: BLE001
            logger.exception("[meme_harvester] 清理数据库原始字幕失败")
            return 0

    async def _temp_loop(self) -> None:
        while True:
            try:
                await asyncio.sleep(6 * 3600)
                await self._cleanup_temp()
                await self._cleanup_raw()
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001
                logger.exception("[meme_harvester] temp 定时清理异常")

    # ------------------------------------------------------------ 业务封装

    async def _sync_memewiki(self):
        return await self.memewiki.sync(limit=200)

    async def parse_video(self, bvid: str, page: int = 1, force: bool = False) -> VideoResult:
        await self.ensure_started()
        return await self.pipeline.process_video(bvid, page=page, force=force)

    # ------------------------------------------------------------ 提示词注入

    @filter.on_llm_request()
    async def inject_meme_context(self, event: AstrMessageEvent, req: ProviderRequest) -> None:
        try:
            await self.ensure_started()
        except Exception:  # noqa: BLE001
            return
        if not self._settings.inject_enabled:
            return
        text = (req.prompt or getattr(event, "message_str", "") or "").strip()
        if not text:
            return
        scope = scope_for_event(event)
        try:
            block = await self.search.build_injection(
                text, scope=scope, max_chars=int(self._settings.inject_max_chars)
            )
        except Exception:  # noqa: BLE001
            return
        if block:
            req.system_prompt = (req.system_prompt or "") + "\n\n" + block

    # ------------------------------------------------------------ 命令

    @filter.command("梗解析")
    async def cmd_parse(self, event: AstrMessageEvent, url: str = "") -> None:
        """解析视频 / 网页并抽取梗：/梗解析 <链接>"""
        raw = (url or "").strip()
        if not raw:
            yield event.plain_result(
                "用法：/梗解析 <B 站视频/BV 号、其它平台视频链接、百科网页链接>\n"
                "合集请在插件 WebUI 的「合集解析」页提交。"
            )
            return
        route = classify_url(raw)
        if route.kind == "unsupported":
            yield event.plain_result(route.reason or "无法识别的链接。")
            return
        if route.kind == "bilibili" and parse_target(raw).kind in ("season", "series"):
            yield event.plain_result("这是合集/系列链接，请到插件 WebUI 的「合集解析」页提交。")
            return
        try:
            await self.ensure_started()
            task_id = await self.queue.submit("url", route.url, {"url": route.url})
        except Exception as exc:  # noqa: BLE001
            logger.exception("[meme_harvester] 提交解析任务失败")
            yield event.plain_result(f"提交解析任务失败：{exc}")
            return
        yield event.plain_result(f"已加入解析队列（任务 {task_id}），可在 WebUI 查看进度。")
        snapshot = await self.queue.wait(task_id, timeout=60)
        if not snapshot:
            return
        status = snapshot.get("status")
        if status == "done":
            data = (snapshot.get("payload") or {}).get("result") or {}
            if isinstance(data, dict) and "status" in data:
                yield event.plain_result(self._format_result(VideoResult(**data)))
        elif status == "failed":
            detail = (snapshot.get("payload") or {}).get("result") or {}
            yield event.plain_result(f"解析失败：{detail.get('message') or snapshot.get('last_error') or '未知错误'}")
        elif status == "cancelled":
            yield event.plain_result("解析任务已取消。")

    @filter.event_message_type(filter.EventMessageType.GROUP_MESSAGE)
    async def auto_parse_link(self, event: AstrMessageEvent):
        """开启自动解析时，每条群消息最多提交一个 B 站视频链接。"""
        await self.ensure_started()
        if not self._settings.auto_parse_on_link:
            return
        message = (event.message_str or "").strip()
        if message.startswith(("/", "／")):
            return
        for match in re.finditer(r"https?://[^\s<>\"'，。！？]+", message, re.IGNORECASE):
            raw = match.group(0).rstrip(".,;:!?)]}、")
            target = parse_target(raw)
            if target.kind not in ("video", "short"):
                continue
            task_id = await self.queue.submit("url", target.raw, {"url": target.raw})
            yield event.plain_result(f"B 站链接已加入解析队列（任务 {task_id}）。")
            return

    @filter.command("梗查")
    async def cmd_lookup(self, event: AstrMessageEvent, term: str = "") -> None:
        """查询词条：/梗查 <词>"""
        keyword = (term or "").strip()
        if not keyword:
            yield event.plain_result("用法：/梗查 <梗名称>")
            return
        await self.ensure_started()
        text = await self.search.describe(keyword, scope=scope_for_event(event))
        yield event.plain_result(text)

    @filter.command("梗库")
    async def cmd_stats(self, event: AstrMessageEvent) -> None:
        """查看本地梗库统计。"""
        await self.ensure_started()
        stats = await self.storage.stats()
        yield event.plain_result(
            f"梗库：{stats.get('memes', 0)} 条词条，{stats.get('videos', 0)} 个视频，"
            f"待审核 {stats.get('reviews', 0)} 条，群黑话 {stats.get('slangs', 0)} 条。"
        )

    @filter.command("梗同步")
    async def cmd_sync(self, event: AstrMessageEvent) -> None:
        """把待同步词条写入「梗百科」。"""
        await self.ensure_started()
        try:
            result = await self.memewiki.sync(limit=200)
        except Exception as exc:  # noqa: BLE001
            yield event.plain_result(f"同步失败：{exc}")
            return
        mode = getattr(result, "mode", "")
        if mode == "disabled":
            yield event.plain_result("梗百科同步已关闭，可在设置中开启。")
            return
        if mode == "unavailable":
            yield event.plain_result("未检测到「梗百科」插件，已跳过。可在 WebUI 导出 JSONL 手动导入。")
            return
        yield event.plain_result(
            f"同步完成：新增 {getattr(result, 'synced', 0)}，已存在 {getattr(result, 'existed', 0)}，"
            f"跳过 {getattr(result, 'skipped', 0)}（模式 {mode}）。"
        )

    # ------------------------------------------------------------ 工具

    @staticmethod
    def _format_result(result: VideoResult) -> str:
        if result.status == "skipped":
            return f"已解析过：{result.title or result.video_key}（跳过）"
        if result.status == "failed":
            try:
                hint = ERROR_MESSAGES.get(ErrorCode(result.error), "")
            except ValueError:
                hint = ""
            return f"解析失败：{hint or result.error}"
        label = result.bvid or result.video_key
        heading = "部分解析完成（可重试）" if result.status == "partial" else "解析完成"
        lines = [
            f"《{result.title or label}》{heading}",
            f"来源：{result.platform or 'bilibili'}｜文本轨：{result.track_lan or '-'}（{result.provider}）"
            f"｜分块 {result.chunks}",
            f"抽取 {result.memes_total} 条，新增 {result.memes_created} 条，"
            f"冲突 {result.conflicts}，待审核 {result.reviews}",
        ]
        if result.provider.startswith("ai"):
            lines.append("提示：该视频只有 AI 字幕，个别专有名词可能有识别误差。")
        elif result.provider == "whisper":
            lines.append("提示：本地转写可能有错字，专有名词建议人工核对。")
        return "\n".join(lines)
