"""检索与注入测试。"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from harvester.config import Settings
from harvester.models import MemeCandidate
from harvester import search as search_module
from harvester.search import INJECT_HEADER, MemeSearch
from harvester.storage import Storage


class SearchTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.storage = Storage(Path(self._tmp.name) / "harvester.db")
        await self.storage.open()
        self.settings = Settings(inject_enabled=True, inject_max_chars=600)
        self.search = MemeSearch(self.storage, lambda: self.settings)

        await self.storage.upsert_meme(
            MemeCandidate(
                term="尊嘟假嘟",
                definition="真的假的的可爱化谐音",
                usage="表示怀疑",
                confidence=0.9,
                aliases=["尊嘟"],
            ),
            origin="BV1",
            default_status="published",
            min_confidence=0.0,
        )
        await self.storage.upsert_meme(
            MemeCandidate(term="哈基米", definition="形容可爱的小动物", confidence=0.9),
            origin="BV1",
            default_status="published",
            min_confidence=0.0,
        )
        await self.storage.upsert_slang(
            "group:123", "本地黑话", "本群内部才懂的词", aliases=["黑话"]
        )

    async def asyncTearDown(self) -> None:
        await self.storage.close()
        self._tmp.cleanup()

    async def test_lookup_hits_slang_first(self) -> None:
        hits = await self.search.lookup("这个本地黑话是什么意思", scope="group:123")
        self.assertTrue(hits)
        self.assertEqual(hits[0]["source"], "slang")
        self.assertEqual(hits[0]["term"], "本地黑话")

    async def test_lookup_matches_meme_in_sentence(self) -> None:
        hits = await self.search.lookup("你这是在尊嘟假嘟")
        self.assertEqual([h["term"] for h in hits], ["尊嘟假嘟"])

    async def test_lookup_matches_alias_case_insensitive(self) -> None:
        await self.storage.upsert_meme(
            MemeCandidate(
                term="康神开播了",
                definition="瓦区主播康康相关缩写梗",
                confidence=0.95,
                aliases=["kskbl", "KSKBL"],
            ),
            origin="memewiki:康神开播了",
            default_status="published",
            min_confidence=0.0,
        )
        hits = await self.search.lookup("KSKBL 是什么意思")
        self.assertEqual([h["term"] for h in hits], ["康神开播了"])
        hits2 = await self.search.lookup("他又刷了个kskbl")
        self.assertEqual([h["term"] for h in hits2], ["康神开播了"])

    async def test_lookup_scope_isolation(self) -> None:
        hits = await self.search.lookup("本地黑话", scope="group:999")
        self.assertEqual(hits, [])

    async def test_build_injection(self) -> None:
        block = await self.search.build_injection("你这是在尊嘟假嘟", scope="group:123")
        self.assertIn(INJECT_HEADER, block)
        self.assertIn("尊嘟假嘟", block)
        self.assertLessEqual(len(block), 620)

    async def test_build_injection_empty_when_no_hit(self) -> None:
        block = await self.search.build_injection("今天天气不错")
        self.assertEqual(block, "")

    async def test_build_injection_disabled(self) -> None:
        self.settings = Settings(inject_enabled=False)
        block = await self.search.build_injection("你这是在尊嘟假嘟")
        self.assertEqual(block, "")

    async def test_describe(self) -> None:
        text = await self.search.describe("尊嘟假嘟")
        self.assertIn("真的假的", text)
        self.assertIn("用法", text)

    async def test_describe_unknown(self) -> None:
        self.assertEqual(await self.search.describe("不存在的词"), "")

    async def test_describe_does_not_expose_unpublished_terms(self) -> None:
        for term, status in (("待审核梗", "draft"), ("已归档梗", "published")):
            await self.storage.upsert_meme(
                MemeCandidate(term=term, definition="不应出现在聊天中", confidence=0.9),
                origin="BV2",
                default_status=status,
            )
        archived = await self.storage.find_meme("已归档梗")
        await self.storage.update_meme(archived["id"], status="archived")
        self.assertEqual(await self.search.describe("待审核梗"), "")
        self.assertEqual(await self.search.describe("已归档梗"), "")


class EventScopeTests(unittest.TestCase):
    def test_group_scope_takes_precedence_over_sender(self) -> None:
        class Event:
            def get_group_id(self):
                return "123"

            def get_sender_id(self):
                return "456"

        self.assertEqual(search_module.scope_for_event(Event()), "group:123")

    def test_private_scope_uses_sender(self) -> None:
        class Event:
            def get_group_id(self):
                return None

            def get_sender_id(self):
                return "456"

        self.assertEqual(search_module.scope_for_event(Event()), "private:456")


if __name__ == "__main__":
    unittest.main()
