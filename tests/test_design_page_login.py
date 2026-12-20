"""D3：登录后刷新 /design/token，登录态仍在。

复用 test_auth 的登录流程（Google 接口与数据库查询打桩），
登录后带着会话 Cookie 连续请求 /design/token 两次，
确认页面注入了同一个用户，而不是回退成未登录。

不碰真实数据库：邮箱是 reader@example.com，用户查询被替换。
"""

from __future__ import annotations

import json
import re
import unittest

from tests import test_auth as _auth_module


class DesignPageLoginPersistenceTest(_auth_module.AuthFlowTest):
    """登录后的会话在 /design/token 上跨请求保持。"""

    # 基类的用例在 test_auth 里已经跑过，这里只跑新增的一条。
    test_logo_links_to_home_on_every_page = None

    def _design_user(self, page_body: str):
        """从服务端渲染的顶栏里取出用户信息。"""
        # 顶栏用户区由 base.html 渲染：登录后显示用户邮箱，
        # 未登录显示 Login 链接。
        self.assertNotIn(
            'href="/login?next=/"', page_body, "/design/token 仍是未登录状态")
        match = re.search(
            r'text-\[13px\] font-semibold text-\[#161c27\] truncate">([^<]+)</div>',
            page_body)
        self.assertIsNotNone(match, "/design/token 没有渲染用户邮箱")
        return {"email": match.group(1).strip()}

    def test_design_page_keeps_login_after_refresh(self):
        from unittest import mock
        from pawread.web import auth

        with mock.patch.object(auth, "oauth_enabled", return_value=True):
            resp = self._do_login()
        self.assertEqual(resp.code, 302)
        session = self._cookies_from(resp)
        self.assertIn(auth.SESSION_COOKIE, session)

        first = self.fetch("/design/token", headers={"Cookie": session})
        self.assertEqual(first.code, 200)
        first_user = self._design_user(first.body.decode("utf-8"))

        # 第二次请求等价于刷新页面。
        second = self.fetch("/design/token", headers={"Cookie": session})
        self.assertEqual(second.code, 200)
        second_user = self._design_user(second.body.decode("utf-8"))

        self.assertEqual(first_user, second_user)
        self.assertEqual(first_user.get("email"), "reader@example.com")


if __name__ == "__main__":
    unittest.main()
