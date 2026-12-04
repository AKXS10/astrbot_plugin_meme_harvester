"""插件装配与启动测试：用桩 Context 走一遍真实 Storage/TaskQueue/AuthManager 组装。"""

from __future__ import annotations

import asyncio
import importlib.util
import json
import logging
import sys
import tempfile
import unittest
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest.mock import AsyncMock, patch

_ROOT = Path(__file__).resolve().parents[2]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

def _astrbot_stubs() -> dict[str, ModuleType]:
    astrbot = ModuleType("astrbot")
    astrbot.__path__ = []
    api = ModuleType("astrbot.api")
    api.__path__ = []
    api.logger = logging.getLogger("test_meme_harvester")
    event = ModuleType("astrbot.api.event")
    event.AstrMessageEvent = type("AstrMessageEvent", (), {})
    identity = lambda fn: fn
    event.filter = SimpleNamespace(
        command=lambda name: identity,
        on_llm_request=lambda: identity,
        event_message_type=lambda kind: identity,
        EventMessageType=SimpleNamespace(GROUP_MESSAGE="group"),
    )
    provider = ModuleType("astrbot.api.provider")
    provider.ProviderRequest = type("ProviderRequest", (), {})
    star = ModuleType("astrbot.api.star")
    star.Context = type("Context", (), {})
    star.Star = type("Star", (), {"__init__": lambda self, context: None})
    star.register = lambda *args: identity
    web = ModuleType("astrbot.api.web")
    web.request = None
    web.json_response = lambda data, status_code=200: SimpleNamespace(
        body=json.dumps(data), status_code=status_code
    )
    web.file_response = lambda path, filename, content_type: SimpleNamespace(
        headers={"content-disposition": filename}
    )
    return {module.__name__: module for module in (astrbot, api, event, provider, star, web)}


if importlib.util.find_spec("astrbot") is None:
    with patch.dict(sys.modules, _astrbot_stubs()):
        import astrbot_plugin_meme_harvester.main as plugin_main  # noqa: E402
        from astrbot_plugin_meme_harvester.harvester import api as api_module  # noqa: E402
else:
    import astrbot_plugin_meme_harvester.main as plugin_main  # noqa: E402
    from astrbot_plugin_meme_harvester.harvester import api as api_module  # noqa: E402

from tests.test_api import FakeRequest, body  # noqa: E402


class StubContext:
    def __init__(self) -> None:
        self.web_apis: list[tuple] = []
        self.stars: dict = {}
        self.tools: list = []

    def register_web_api(self, route, handler, methods, desc=""):
        self.web_apis.append((route, handler, methods, desc))

    def get_all_providers(self):
        return []

    async def get_using_provider_async(self, umo=None):
        return None

    def get_registered_star(self, name):
        return self.stars.get(name)

    def add_llm_tools(self, *tools):
        self.tools.extend(tools)

    async def llm_generate(self, **kwargs):
        raise AssertionError("测试不应调用真实 LLM")

    def get_registered_stars(self):
        return {}


class PluginBootTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.data_dir = Path(self.tmp.name)
        self._original = plugin_main._data_dir
        plugin_main._data_dir = lambda: self.data_dir  # type: ignore[assignment]
        self.context = StubContext()
        self.plugin = plugin_main.MemeHarvesterPlugin(self.context, {})

    def tearDown(self) -> None:
        plugin_main._data_dir = self._original  # type: ignore[assignment]
        self.tmp.cleanup()

    def run_async(self, coro):
        return asyncio.run(coro)

    def test_registers_all_web_apis_with_prefix(self) -> None:
        routes = [item[0] for item in self.context.web_apis]
        self.assertGreaterEqual(len(routes), 20)
        for route in routes:
            self.assertTrue(route.startswith("/astrbot_plugin_meme_harvester/"))
        for _, handler, methods, _ in self.context.web_apis:
            self.assertTrue(callable(handler))
            self.assertTrue(methods)

    def test_lazy_start_opens_storage_and_queue(self) -> None:
        async def scenario():
            await self.plugin.ensure_started()
            self.assertTrue(self.plugin._ready)
            self.assertTrue(Path(self.plugin.storage.db_path).exists())
            stats = await self.plugin.storage.stats()
            return stats

        stats = self.run_async(scenario())
        self.assertEqual(stats["memes"], 0)
        self.run_async(self.plugin.terminate())

    def test_startup_purges_expired_raw_transcripts(self) -> None:
        async def scenario():
            with patch.object(self.plugin.storage, "purge_raw_transcripts", new_callable=AsyncMock) as purge:
                await self.plugin.ensure_started()
                purge.assert_awaited_once_with(30)
                await self.plugin.terminate()

        self.run_async(scenario())

    def test_status_endpoint_after_boot(self) -> None:
        async def scenario():
            await self.plugin.ensure_started()
            api_module.request = FakeRequest()
            return await self.plugin.web_api.status()

        response = self.run_async(scenario())
        data = body(response)["data"]
        self.assertEqual(data["stats"]["videos"], 0)
        self.assertEqual(data["settings"]["review_required"], True)
        self.assertIn("auth", data)
        self.run_async(self.plugin.terminate())

    def test_settings_saved_to_db_survive_reload(self) -> None:
        async def scenario():
            await self.plugin.ensure_started()
            api_module.request = FakeRequest(body={"request_interval": "2.5", "inject_enabled": False})
            await self.plugin.web_api.settings_save()
            await self.plugin.reload_settings()
            return self.plugin.settings()

        settings = self.run_async(scenario())
        self.assertEqual(settings.request_interval, 2.5)
        self.assertFalse(settings.inject_enabled)
        self.run_async(self.plugin.terminate())

    def test_injection_hook_appends_system_prompt(self) -> None:
        class Event:
            unified_msg_origin = "group:1"

            def get_group_id(self):
                return "1"

            message_str = "这波操作太典了"

        class Req:
            prompt = "这波操作太典了"

            def __init__(self):
                self.system_prompt = "base"

        async def scenario():
            await self.plugin.ensure_started()
            await self.plugin.storage.upsert_slang("group:1", "典", "经典、名场面", [], "tester")
            request = Req()
            await self.plugin.inject_meme_context(Event(), request)
            return request.system_prompt

        prompt = self.run_async(scenario())
        self.assertIn("base", prompt)
        self.assertIn("【本群黑话与梗库参考】", prompt)
        self.assertIn("典", prompt)
        self.run_async(self.plugin.terminate())

    def test_parse_command_uses_queue(self) -> None:
        class Event:
            def plain_result(self, text):
                return text

        async def scenario():
            with patch.object(self.plugin, "ensure_started", new_callable=AsyncMock), \
                    patch.object(self.plugin.queue, "submit", new_callable=AsyncMock) as submit, \
                    patch.object(self.plugin.queue, "wait", new_callable=AsyncMock) as wait:
                submit.return_value = "task-1"
                wait.return_value = {"status": "running", "payload": {}}
                messages = [message async for message in self.plugin.cmd_parse(
                    Event(), "https://www.bilibili.com/video/BV1xx411c7mD?p=2"
                )]
                submit.assert_awaited_once()
                self.assertEqual(submit.call_args.args[0], "url")
                self.assertIn("task-1", " ".join(messages))

        self.run_async(scenario())

    def test_auto_parse_only_when_enabled_for_group_bili_links(self) -> None:
        class Event:
            message_str = "看看 https://www.bilibili.com/video/BV1xx411c7mD?p=2"

            def plain_result(self, text):
                return text

        async def scenario():
            with patch.object(self.plugin, "ensure_started", new_callable=AsyncMock), \
                    patch.object(self.plugin.queue, "submit", new_callable=AsyncMock) as submit:
                submit.return_value = "task-2"
                self.assertEqual([m async for m in self.plugin.auto_parse_link(Event())], [])
                self.plugin._settings.auto_parse_on_link = True
                messages = [m async for m in self.plugin.auto_parse_link(Event())]
                submit.assert_awaited_once()
                self.assertEqual(submit.call_args.args[0], "url")
                self.assertIn("task-2", messages[0])
                Event.message_str = "/梗解析 https://www.bilibili.com/video/BV1xx411c7mD"
                self.assertEqual([m async for m in self.plugin.auto_parse_link(Event())], [])
                self.assertEqual(submit.await_count, 1)
                Event.message_str = "看看 https://example.com/article"
                self.assertEqual([m async for m in self.plugin.auto_parse_link(Event())], [])
                self.assertEqual(submit.await_count, 1)

        self.run_async(scenario())

    def test_parse_command_reports_partial_result(self) -> None:
        class Event:
            def plain_result(self, text):
                return text

        async def scenario():
            with patch.object(self.plugin, "ensure_started", new_callable=AsyncMock), \
                    patch.object(self.plugin.queue, "submit", new_callable=AsyncMock) as submit, \
                    patch.object(self.plugin.queue, "wait", new_callable=AsyncMock) as wait:
                submit.return_value = "task-3"
                wait.return_value = {"status": "done", "payload": {"result": {
                    "status": "partial", "title": "测试视频", "video_key": "BV1xx411c7mD"
                }}}
                messages = [m async for m in self.plugin.cmd_parse(Event(), "BV1xx411c7mD")]
                self.assertIn("部分解析", messages[-1])

        self.run_async(scenario())


if __name__ == "__main__":
    unittest.main()
