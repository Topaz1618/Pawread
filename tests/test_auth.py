"""登录流程的端到端测试。

**测什么**：
- `/login` 跳转 Google 授权页，并种下 state 与 next cookie。
- `/user/callback` 校验 state，通过后建立会话。
- 会话建立后页面显示头像下拉菜单，不再显示 Login 按钮。
- state 不匹配时拒绝建立会话。

**怎么测**：用 Tornado 的 `AsyncHTTPTestCase` 跑真实的 Tornado 应用，
只在 Google 的两个 HTTP 接口与数据库写入上打桩
（`pawread.web.auth.requests`、`pawread.web.handlers.db`），
其余走真实代码路径。

**不碰真实数据库**：测试用的邮箱是 `reader@example.com`，
打桩后不会真的写进 MySQL。

运行：

```bash
python3 -m unittest tests.test_auth -v
```
"""

import unittest
from unittest import mock

from tornado.testing import AsyncHTTPTestCase

from pawread.web import app as web_app
from pawread.web import auth


class _FakeResponse:
    """模拟 requests 的响应对象。"""

    def __init__(self, status_code, payload):
        """记录状态码与 JSON 载荷。

        Args:
            status_code: HTTP 状态码。
            payload: 会被 `json()` 返回的字典。
        """
        self.status_code = status_code
        self._payload = payload

    def json(self):
        """返回 JSON 载荷。

        Returns:
            构造时传入的字典。
        """
        return self._payload


class AuthFlowTest(AsyncHTTPTestCase):
    """登录流程测试。"""

    #: 打桩用的用户记录。
    FAKE_RECORD = {
        "id": 42,
        "username": "Reader",
        "email": "reader@example.com",
        "profile_picture": "",
        "is_deleted": 0,
    }

    def setUp(self):
        """每个用例前把数据库读写打桩。

        真实库是 `pawread`（生产库）—— 测试不该碰它。
        会话查询（`fetch_user_by_id`）在页面渲染时发生，
        所以打桩必须覆盖整个用例，不能只包住回调那一次请求。

        Returns:
            无。
        """
        super().setUp()
        self._db_patches = [
            mock.patch("pawread.web.auth.db.fetch_user_by_id",
                       return_value=self.FAKE_RECORD),
            mock.patch("pawread.web.handlers.db.upsert_google_user",
                       return_value=self.FAKE_RECORD),
        ]
        for patcher in self._db_patches:
            patcher.start()
        self.addCleanup(lambda: [p.stop() for p in self._db_patches])

    def get_app(self):
        """构造被测应用。

        Returns:
            Tornado 应用实例。
        """
        return web_app.make_app()

    def _cookies_from(self, resp):
        """把响应里的 `Set-Cookie` 收成一个 `Cookie` 请求头。

        `AsyncHTTPTestCase` 不会自动保存并回送 cookie，
        所以每一步都要手动带上。

        Args:
            resp: 响应对象。

        Returns:
            `Cookie` 头的值；没有 cookie 时返回空串。
        """
        parts = []
        for header in resp.headers.get_list("Set-Cookie"):
            first = header.split(";")[0]
            key, _, value = first.partition("=")
            parts.append(f"{key.strip()}={value.strip().strip(chr(34))}")
        return "; ".join(parts)

    def _do_login(self):
        """走一遍登录，返回回调响应。

        Returns:
            `/user/callback` 的响应对象。
        """
        resp = self.fetch("/login?next=/library", follow_redirects=False)
        self.assertEqual(resp.code, 302)

        # state 的原值在跳转地址里 —— cookie 里存的是它的 base64 形式。
        location = resp.headers["Location"]
        state = location.split("state=")[1].split("&")[0]
        self.assertTrue(state, "state 未出现在授权地址里")

        fake_token = _FakeResponse(200, {"access_token": "fake-token"})
        fake_user = _FakeResponse(200, {
            "email": "reader@example.com",
            "name": "Reader",
            "picture": "",
        })

        fake_config = {
            "client_id": "test-client-id",
            "client_secret": "test-client-secret",
            "redirect_uri": "http://127.0.0.1:8026/user/callback",
        }
        with mock.patch.object(auth, "oauth_config", return_value=fake_config), \
                mock.patch.object(auth.requests, "post", return_value=fake_token), \
                mock.patch.object(auth.requests, "get", return_value=fake_user):
            return self.fetch(
                f"/user/callback?code=fake-code&state={state}",
                headers={"Cookie": self._cookies_from(resp)},
                follow_redirects=False,
            )

    def test_login_redirects_to_google(self):
        """未配置 OAuth 时，/login 应提示未启用而不是跳转。

        **必须显式 mock 掉 `oauth_enabled`** —— 开发环境里
        `config/env.local` 通常配好了真实的 Google 凭据，
        不 mock 的话这个测试在有凭据的机器上必然失败。
        """
        with mock.patch.object(auth, "oauth_enabled", return_value=False):
            resp = self.fetch("/login", follow_redirects=False)
        self.assertEqual(resp.code, 302)
        self.assertIn("login=not_configured", resp.headers["Location"])

    def test_login_redirects_to_google_when_enabled(self):
        """配好 OAuth 时，/login 应跳到 Google。

        **这一条是前一条的另一半** —— 两条合起来才覆盖
        「配了」与「没配」两种情况，不受本机环境影响。
        """
        with mock.patch.object(auth, "oauth_enabled", return_value=True):
            resp = self.fetch("/login", follow_redirects=False)
        self.assertEqual(resp.code, 302)
        self.assertIn("accounts.google.com", resp.headers["Location"])

    def test_callback_rejects_state_mismatch(self):
        """state 不匹配时不应建立会话。"""
        resp = self.fetch("/user/callback?code=x&state=wrong", follow_redirects=False)
        self.assertEqual(resp.code, 302)
        self.assertIn("login=state_mismatch", resp.headers["Location"])
        self.assertNotIn(auth.SESSION_COOKIE, self._cookies_from(resp))

    def test_successful_login_shows_avatar(self):
        """登录成功后页面显示头像下拉菜单。"""
        with mock.patch.object(auth, "oauth_enabled", return_value=True):
            resp = self._do_login()
        self.assertEqual(resp.code, 302)
        # 登录后带 welcome_pending=1，供 token 页恢复未登录时暂存的生成动作。
        self.assertEqual(resp.headers["Location"], "/library?welcome_pending=1")

        session = self._cookies_from(resp)
        self.assertIn(auth.SESSION_COOKIE, session)

        page = self.fetch("/library", headers={"Cookie": session}).body.decode("utf-8")
        self.assertIn('id="userMenuButton"', page)
        self.assertIn("reader@example.com", page)
        self.assertNotIn('data-i18n="auth.login"', page)

    def test_login_button_visible_when_signed_out(self):
        """未登录时页面显示 Login 按钮。"""
        page = self.fetch("/library").body.decode("utf-8")
        self.assertIn('data-i18n="t5.login"', page)
        self.assertNotIn('id="userMenuButton"', page)

    def test_logout_clears_session(self):
        """退出登录后不再显示头像。"""
        with mock.patch.object(auth, "oauth_enabled", return_value=True):
            resp = self._do_login()
        session = self._cookies_from(resp)

        out = self.fetch("/user/logout", headers={"Cookie": session},
                         follow_redirects=False)
        cleared = self._cookies_from(out)

        page = self.fetch("/library", headers={"Cookie": cleared}).body.decode("utf-8")
        self.assertIn('data-i18n="t5.login"', page)

    def test_logo_links_to_home_on_every_page(self):
        """三个页面的 logo 都指向首页。

        **`aria-label` 现在走 i18n** —— 模板里写的是英文原文，
        实际文案由 `data-i18n-title="t5.ariaHome"` 在前端替换。
        """
        for path in ("/", "/library", "/pawnotes/poor-charlies-almanack"):
            page = self.fetch(path).body.decode("utf-8")
            self.assertIn('href="/" aria-label="Pawread home"', page,
                          msg=f"{path} 的 logo 未指向首页")
            self.assertIn('data-i18n-title="t5.ariaHome"', page,
                          msg=f"{path} 的 logo 缺少 aria-label 的翻译键")


class AvatarTest(unittest.TestCase):
    """头像样式测试。"""

    def test_same_name_same_color(self):
        """同一个人每次得到相同颜色。"""
        self.assertEqual(auth.avatar_style("Topaz"), auth.avatar_style("Topaz"))

    def test_different_name_may_differ(self):
        """不同名字通常得到不同颜色。"""
        colors = {auth.avatar_style(n)["bg"] for n in ("a", "b", "c", "d", "e", "f")}
        self.assertGreater(len(colors), 1)

    def test_empty_name_uses_fallback(self):
        """空名字回退到中性底。"""
        style = auth.avatar_style("")
        self.assertEqual(style["initial"], "?")
        self.assertEqual(style["bg"], "#E7E5E4")

    def test_initial_is_first_letter_uppercase(self):
        """首字母大写。"""
        self.assertEqual(auth.avatar_style("topaz")["initial"], "T")


class AuthorizeUrlTest(unittest.TestCase):
    """授权地址拼装测试。"""

    def test_contains_required_params(self):
        """授权地址带齐必需参数。"""
        with mock.patch.object(auth, "oauth_config", return_value={
            "client_id": "cid",
            "client_secret": "secret",
            "redirect_uri": "http://127.0.0.1:8026/user/callback",
        }):
            url = auth.build_authorize_url("st-123", "/library")
        self.assertIn("client_id=cid", url)
        self.assertIn("state=st-123", url)
        self.assertIn("response_type=code", url)
        self.assertIn("scope=openid+email+profile", url)


if __name__ == "__main__":
    unittest.main()
