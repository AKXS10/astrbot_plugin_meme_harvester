"""登录态管理测试：加密、扫码状态机、粘贴 Cookie、恢复与退出。"""

from __future__ import annotations

import asyncio
import json
import tempfile
import unittest
from pathlib import Path

from harvester.auth import AuthManager, AuthError, Fernet
from harvester.bili.client import BiliClient, BiliError
from harvester.bili.http import HttpResponse
from harvester.constants import ErrorCode
from harvester.storage import Storage


class FakeStorage:
    def __init__(self) -> None:
        self.accounts: dict[int, dict] = {}
        self.status_calls: list[tuple[int, str]] = []

    async def latest_account(self):
        return next((row for row in self.accounts.values() if row["status"] == "ok"), None)

    async def save_account(self, mid: int, uname: str, cookies_enc: str, source: str = "") -> None:
        for row in self.accounts.values():
            if row["status"] == "ok":
                row["status"] = "inactive"
        self.accounts[mid] = {
            "mid": mid,
            "uname": uname,
            "cookies_enc": cookies_enc,
            "source": source,
            "status": "ok",
            "last_ok_at": "2026-01-01 00:00:00",
        }

    async def update_account_status(self, mid: int, status: str) -> None:
        self.status_calls.append((mid, status))
        if mid in self.accounts:
            self.accounts[mid]["status"] = status

    async def clear_account_sessions(self, mid: int | None) -> None:
        self.accounts.pop(mid, None)
        for row in self.accounts.values():
            row.update(status="inactive", cookies_enc="")


class FakeClient(BiliClient):
    def __init__(self) -> None:
        super().__init__(None)
        self.nav = {"isLogin": True, "mid": 1001, "uname": "测试用户"}
        self.qr = {"code": 86101, "message": "等待扫码", "url": "https://example.com/qr"}
        self.qr_cookies: dict[str, str] = {}
        self.generated = {"url": "https://passport.bilibili.com/h5/qr?k=1", "qrcode_key": "KEY123"}

    async def get_nav(self):
        return dict(self.nav)

    async def qr_generate(self):
        return dict(self.generated)

    async def qr_poll(self, key: str):
        self.update_cookies(self.qr_cookies)
        return dict(self.qr)

    async def close(self) -> None:
        pass


def run(coro):
    return asyncio.run(coro)


class AuthTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.data_dir = Path(self.tmp.name)
        self.storage = FakeStorage()
        self.client = FakeClient()
        self.auth = AuthManager(self.storage, self.client, self.data_dir)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_encrypt_roundtrip_and_key_file(self) -> None:
        cookies = {"SESSDATA": "abc123", "bili_jct": "xyz"}
        token = self.auth.encrypt_cookies(cookies)
        if Fernet is None:
            # 没装 cryptography 时降级为 b64（等价明文），不会生成密钥文件。
            # 断言必须跟着环境走，否则没有 cryptography 的 CI 会假红。
            self.assertTrue(token.startswith("b64:"))
            self.assertFalse(self.auth.key_path.exists())
        else:
            self.assertTrue(token.startswith("fernet:"))
            self.assertTrue(self.auth.key_path.exists())
        self.assertEqual(self.auth.decrypt_cookies(token), cookies)

    def test_decrypt_garbage_returns_empty(self) -> None:
        self.assertEqual(self.auth.decrypt_cookies("fernet:not-a-token"), {})
        self.assertEqual(self.auth.decrypt_cookies("b64:!!!not-base64!!!"), {})
        self.assertEqual(self.auth.decrypt_cookies(""), {})

    def test_save_cookie_requires_sessdata(self) -> None:
        with self.assertRaises(AuthError) as ctx:
            run(self.auth.save_cookie_text("bili_jct=1; DedeUserID=2"))
        self.assertEqual(ctx.exception.code, ErrorCode.LOGIN_REQUIRED)

    def test_save_cookie_success_persists(self) -> None:
        result = run(
            self.auth.save_cookie_text("SESSDATA=abc; bili_jct=jct; DedeUserID=1001")
        )
        self.assertTrue(result["status"])
        self.assertEqual(self.auth.state, "ok")
        self.assertIn(1001, self.storage.accounts)
        token = self.storage.accounts[1001]["cookies_enc"]
        self.assertEqual(self.auth.decrypt_cookies(token)["SESSDATA"], "abc")

    def test_save_cookie_rejected_when_nav_not_login(self) -> None:
        self.client.nav = {"isLogin": False}
        with self.assertRaises(AuthError):
            run(self.auth.save_cookie_text("SESSDATA=abc"))
        self.assertNotIn(1001, self.storage.accounts)

    def test_qr_flow_states(self) -> None:
        started = run(self.auth.start_qr())
        self.assertEqual(started["qrcode_key"], "KEY123")

        self.assertEqual(run(self.auth.poll_qr())["status"], "waiting")

        self.client.qr.update(code=86090, message="已扫码")
        self.assertEqual(run(self.auth.poll_qr("KEY123"))["status"], "scanned")

        self.client.qr.update(code=86038, message="二维码已过期")
        self.assertEqual(run(self.auth.poll_qr("KEY123"))["status"], "expired")

    def test_qr_success_finalizes_account(self) -> None:
        run(self.auth.start_qr())
        self.client.qr.update(code=0, message="成功")
        self.client.qr_cookies.update(SESSDATA="s", bili_jct="j")
        result = run(self.auth.poll_qr("KEY123"))
        self.assertEqual(result["status"], "ok")
        self.assertEqual(result["account"]["mid"], 1001)
        self.assertIn(1001, self.storage.accounts)

    def test_poll_without_key_raises(self) -> None:
        with self.assertRaises(AuthError):
            run(self.auth.poll_qr(""))

    def test_restore_round_trip(self) -> None:
        run(self.auth.save_cookie_text("SESSDATA=abc; bili_jct=j"))
        other = AuthManager(self.storage, FakeClient(), self.data_dir)
        restored = run(other.restore())
        self.assertEqual(restored["mid"], 1001)
        self.assertEqual(other.client.cookies["SESSDATA"], "abc")

    def test_status_flattens_fields(self) -> None:
        run(self.auth.save_cookie_text("SESSDATA=abcdefgh; bili_jct=j"))
        data = run(self.auth.status())
        self.assertTrue(data["logged_in"])
        self.assertEqual(data["status"], "ok")
        self.assertEqual(data["mid"], 1001)
        self.assertEqual(data["uname"], "测试用户")
        self.assertNotIn("abcdefgh", data["masked"])

    def test_refresh_marks_expired(self) -> None:
        run(self.auth.save_cookie_text("SESSDATA=abc; bili_jct=j"))
        self.client.nav = {"isLogin": False}
        data = run(self.auth.refresh())
        self.assertFalse(data["logged_in"])
        self.assertEqual(data["status"], "expired")
        self.assertEqual(self.storage.status_calls[-1], (1001, "expired"))

    def test_refresh_empty_nav_keeps_unknown_without_persisting(self) -> None:
        """nav 返回空 dict（风控页被折成 {}）不能当成「已退出」写库。"""
        run(self.auth.save_cookie_text("SESSDATA=abc; bili_jct=j"))
        self.client.nav = {}
        data = run(self.auth.refresh())
        self.assertEqual(data["status"], "unknown")
        self.assertFalse(data["logged_in"])
        self.assertEqual(self.storage.status_calls, [])
        self.assertEqual(self.storage.accounts[1001]["status"], "ok")
        # 账号仍在，重启后 latest_account() 还能拿到 -> 不用重新扫码
        self.assertIsNotNone(run(self.storage.latest_account()))

    def test_logout_clears(self) -> None:
        run(self.auth.save_cookie_text("SESSDATA=abc; bili_jct=j"))
        run(self.auth.logout())
        self.assertEqual(self.auth.state, "none")
        self.assertEqual(self.client.cookies, {})
        self.assertEqual(self.storage.accounts, {})

    def test_poll_qr_without_code_stays_waiting(self) -> None:
        """轮询拿不到 code 时保持等待，既不判成功也不判过期。"""
        run(self.auth.start_qr())
        self.client.qr.clear()
        result = run(self.auth.poll_qr())
        self.assertEqual(result["status"], "waiting")
        self.assertNotIn(1001, self.storage.accounts)


class NavTransport:
    def __init__(self) -> None:
        self.response = HttpResponse(200, '{"code": 0, "data": {"isLogin": true, "mid": 1001}}')
        self.qr_generated = HttpResponse(
            200,
            '{"code": 0, "data": {"url": "https://passport.bilibili.com/qr", "qrcode_key": "key"}}',
            set_cookies=["buvid3=anonymous"],
        )
        self.qr_polled = HttpResponse(
            200, '{"code": 0, "data": {"code": 0}}', set_cookies=["SESSDATA=candidate"]
        )
        self.request_started = asyncio.Event()
        self.response_ready = asyncio.Event()
        self.response_ready.set()
        self.cookie_header = ""
        self.polled_keys: list[str] = []

    async def get(self, url, *, params=None, headers=None):
        self.cookie_header = headers.get("Cookie", "")
        if url.endswith("/qrcode/generate"):
            return self.qr_generated
        if url.endswith("/qrcode/poll"):
            self.polled_keys.append(params["qrcode_key"])
            return self.qr_polled
        self.request_started.set()
        await self.response_ready.wait()
        return self.response


class AuthSessionTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.data_dir = Path(directory.name)
        self.storage = await Storage(self.data_dir / "harvester.db").open()
        self.addAsyncCleanup(self.storage.close)
        self.transport = NavTransport()
        self.client = BiliClient(self.transport, interval=0)
        self.auth = AuthManager(self.storage, self.client, self.data_dir)

    async def test_failed_cookie_validation_preserves_active_session(self) -> None:
        await self.auth.save_cookie_text("SESSDATA=active; bili_jct=active-csrf")
        previous_account = await self.storage.latest_account()
        active_cookies = {"SESSDATA": "active", "bili_jct": "active-csrf"}
        self.transport.response = HttpResponse(412, "", set_cookies=["SESSDATA=expired"])
        self.transport.request_started.clear()
        self.transport.response_ready.clear()

        attempt = asyncio.create_task(self.auth.save_cookie_text("SESSDATA=candidate"))
        try:
            await asyncio.wait_for(self.transport.request_started.wait(), timeout=2)
            cookies_during_validation = self.client.export_cookies()
        finally:
            self.transport.response_ready.set()
        with self.assertRaises(BiliError):
            await attempt

        self.assertEqual(cookies_during_validation, active_cookies)
        self.assertEqual(self.transport.cookie_header, "SESSDATA=candidate")
        self.assertEqual(self.client.export_cookies(), active_cookies)
        self.assertFalse(self.client.is_risk_blocked())
        self.assertTrue((await self.auth.status())["logged_in"])
        self.assertEqual(await self.storage.latest_account(), previous_account)

    async def test_successful_cookie_switch_replaces_old_cookie_set(self) -> None:
        await self.auth.save_cookie_text("SESSDATA=active; bili_jct=active-csrf")
        self.transport.response = HttpResponse(
            200,
            json.dumps({"code": 0, "data": {"isLogin": True, "mid": 2002}}),
            set_cookies=["SESSDATA=renewed"],
        )

        result = await self.auth.save_cookie_text("SESSDATA=candidate")

        self.assertEqual(result["account"]["mid"], 2002)
        self.assertEqual(self.transport.cookie_header, "SESSDATA=candidate")
        self.assertEqual(self.client.export_cookies(), {"SESSDATA": "renewed"})
        latest = await self.storage.latest_account()
        self.assertEqual(latest["mid"], 2002)
        self.assertEqual(self.auth.decrypt_cookies(latest["cookies_enc"]), {"SESSDATA": "renewed"})

    async def test_failed_qr_validation_preserves_active_session(self) -> None:
        await self.auth.save_cookie_text("SESSDATA=active; bili_jct=active-csrf")
        previous_account = await self.storage.latest_account()
        self.transport.response = HttpResponse(200, '{"code": 0, "data": {"isLogin": false}}')

        qr = await self.auth.start_qr()
        with self.assertRaises(AuthError):
            await self.auth.poll_qr(qr["qrcode_key"])

        self.assertEqual(self.client.export_cookies(), {"SESSDATA": "active", "bili_jct": "active-csrf"})
        self.assertEqual(self.transport.cookie_header, "buvid3=anonymous; SESSDATA=candidate")
        self.assertTrue((await self.auth.status())["logged_in"])
        self.assertEqual(await self.storage.latest_account(), previous_account)

    async def test_logout_does_not_restore_older_saved_account(self) -> None:
        legacy_cookie = self.auth.encrypt_cookies({"SESSDATA": "legacy"})
        await self.storage.save_account(1001, "旧账号", legacy_cookie, "cookie")
        self.assertEqual((await self.auth.restore())["mid"], 1001)
        self.transport.response = HttpResponse(
            200, json.dumps({"code": 0, "data": {"isLogin": True, "mid": 2002}})
        )
        await self.auth.save_cookie_text("SESSDATA=current")

        await self.auth.logout()

        self.assertEqual((await self.auth.status())["status"], "none")
        self.assertEqual(self.client.export_cookies(), {})
        restarted = AuthManager(self.storage, BiliClient(self.transport), self.data_dir)
        self.assertIsNone(await restarted.restore())
        self.assertEqual(restarted.client.export_cookies(), {})
        self.assertEqual([row["mid"] for row in await self.storage.list_accounts()], [1001])

    async def test_logout_invalidates_pending_qr(self) -> None:
        await self.auth.save_cookie_text("SESSDATA=active")
        key = (await self.auth.start_qr())["qrcode_key"]
        await self.auth.logout()

        self.assertEqual((await self.auth.poll_qr(key))["status"], "expired")
        self.assertEqual(self.transport.polled_keys, [])
        self.assertIsNone(await self.storage.latest_account())

    async def test_new_qr_invalidates_previous_key(self) -> None:
        old_key = (await self.auth.start_qr())["qrcode_key"]
        self.transport.qr_generated = HttpResponse(
            200, '{"code": 0, "data": {"url": "https://passport.bilibili.com/qr", "qrcode_key": "new"}}'
        )
        new_key = (await self.auth.start_qr())["qrcode_key"]

        self.assertEqual((await self.auth.poll_qr(old_key))["status"], "expired")
        self.assertEqual(self.transport.polled_keys, [])
        self.assertEqual((await self.auth.poll_qr(new_key))["status"], "ok")

    async def test_cookie_login_invalidates_pending_qr(self) -> None:
        key = (await self.auth.start_qr())["qrcode_key"]
        await self.auth.save_cookie_text("SESSDATA=current")

        self.assertEqual((await self.auth.poll_qr(key))["status"], "expired")
        self.assertEqual(self.transport.polled_keys, [])
        self.assertEqual(self.client.export_cookies(), {"SESSDATA": "current"})


if __name__ == "__main__":
    unittest.main()
