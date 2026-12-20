"""登录与会话（Google OAuth）。

**职责**：发起 Google 授权、处理回调、用 Google 用户信息建立会话、
读写会话 cookie、生成头像样式。

**用户数据存哪**：MySQL 的 `pawread.user` 表，表结构与 codepaw 家族
共用的 `user` 表一致（见 `data/schema.sql`）。用户信息不进 cookie。

**会话**：会话 cookie 的值只有一个数字 —— 用户 id。由 Tornado 的
`cookie_secret` 签名，客户端改不了。每次请求用这个 id 查库取用户信息，
所以用户改名或注销能立刻生效。
cookie_secret 来自环境变量 `PAWREAD_COOKIE_SECRET`；
未配置时每次进程启动随机生成一份，重启后旧会话全部失效。

**为什么不用 requests_oauthlib**：Pawrune 用的是它，但本项目只需要
标准的 authorization code 流程，用已有的 `requests` 直接调三个接口即可，
不新增依赖。

**上游**：`pawread/web/handlers.py`。
**下游**：`config/env.local` 的配置项、MySQL 的 `pawread.user` 表、浏览器 cookie。
"""

from __future__ import annotations

import asyncio
import hashlib
import secrets
import urllib.parse
from typing import Any, Dict, Optional, Tuple

import requests
from sqlalchemy.exc import SQLAlchemyError

from ..env import get_str
from . import db
#: Google 授权端点。
AUTHORIZE_URL = "https://accounts.google.com/o/oauth2/v2/auth"

#: Google 换取令牌的端点。
TOKEN_URL = "https://oauth2.googleapis.com/token"

#: Google 用户信息端点。
USERINFO_URL = "https://www.googleapis.com/oauth2/v3/userinfo"

#: 请求的用户信息范围。
SCOPE = "openid email profile"

#: 会话 cookie 名。
SESSION_COOKIE = "pawread_session"

#: 未配置环境变量时复用的进程内签名密钥。
_RUNTIME_COOKIE_SECRET: Optional[str] = None

#: OAuth state 的 cookie 名。
STATE_COOKIE = "pawread_oauth_state"

#: 会话有效期（秒），30 天。
SESSION_TTL = 30 * 24 * 3600

#: 授权请求超时（秒）。
HTTP_TIMEOUT = 20

#: 头像底色板。浅底深字，保证在白色半透明顶栏上仍能看清首字母。
AVATAR_COLORS = [
    ("#FBCFE8", "#9D174D"),
    ("#E9D5FF", "#6B21A8"),
    ("#DBEAFE", "#1D4ED8"),
    ("#CFFAFE", "#0E7490"),
    ("#D1FAE5", "#047857"),
    ("#FEF3C7", "#B45309"),
    ("#E2E8F0", "#334155"),
]


def cookie_secret() -> str:
    """取 cookie 签名密钥。

    优先读环境变量 `PAWREAD_COOKIE_SECRET`。
    未配置时随机生成一份 —— 这意味着服务重启后旧会话全部失效。

    Returns:
        密钥字符串。
    """
    configured = get_str("PAWREAD_COOKIE_SECRET", "")
    if configured:
        return configured
    # 未配置固定密钥时，进程级缓存随机值；不能每次调用都重新生成，
    # 否则 make_app() 与后续请求会用不同密钥，所有会话立即失效。
    global _RUNTIME_COOKIE_SECRET
    if _RUNTIME_COOKIE_SECRET is None:
        _RUNTIME_COOKIE_SECRET = secrets.token_hex(32)
    return _RUNTIME_COOKIE_SECRET


def oauth_config() -> Dict[str, str]:
    """取 OAuth 配置。

    **变量名**：优先用 `PAWREAD_` 前缀的那套；没配时回退到项目里
    已经在用的 `GOOGLE_CLIENT_ID` / `GOOGLE_SECRET` / `PAWREAD_REDIRECT_URI`
    （见 `config/env.local` 与 `config/env_prod`）。

    Returns:
        含 `client_id`、`client_secret`、`redirect_uri` 的字典；
        任意一项缺失时，对应值为空串。
    """
    client_id = (get_str("PAWREAD_GOOGLE_CLIENT_ID", "")
                 or get_str("GOOGLE_CLIENT_ID", ""))
    client_secret = (get_str("PAWREAD_GOOGLE_CLIENT_SECRET", "")
                     or get_str("GOOGLE_SECRET", ""))
    redirect_uri = (get_str("PAWREAD_GOOGLE_REDIRECT_URI", "")
                    or get_str("PAWREAD_REDIRECT_URI", ""))
    return {
        "client_id": client_id,
        "client_secret": client_secret,
        "redirect_uri": redirect_uri,
    }


def oauth_enabled() -> bool:
    """判断 OAuth 是否已配置可用。

    Returns:
        三项配置齐全时返回 True。
    """
    cfg = oauth_config()
    return all(cfg[k] for k in ("client_id", "client_secret", "redirect_uri"))


def avatar_style(name: str) -> Dict[str, str]:
    """生成头像样式：首字母 + 确定性底色。

    同一个人永远同一个颜色 —— 用名字做种子，取 md5 摘要后映射到色板下标。
    不用内置 `hash()`，因为它带进程级随机种子，重启后颜色会变。

    Args:
        name: 显示名或邮箱前缀。空则用中性底。

    Returns:
        `{"initial": 首字母, "bg": 背景色, "fg": 文字色}`。
    """
    letter = (name or "").strip()[:1].upper() or "?"
    if not name:
        return {"initial": letter, "bg": "#E7E5E4", "fg": "#444652"}
    digest = hashlib.md5(name.encode("utf-8")).hexdigest()
    bg, fg = AVATAR_COLORS[int(digest, 16) % len(AVATAR_COLORS)]
    return {"initial": letter, "bg": bg, "fg": fg}


def build_authorize_url(state: str, next_url: str = "/") -> str:
    """拼 Google 授权跳转地址。

    Args:
        state: 防 CSRF 的随机串。
        next_url: 登录成功后要跳回的页面。

    Returns:
        完整的授权地址。
    """
    cfg = oauth_config()
    params = {
        "client_id": cfg["client_id"],
        "redirect_uri": cfg["redirect_uri"],
        "response_type": "code",
        "scope": SCOPE,
        "access_type": "offline",
        "prompt": "select_account",
        "state": state,
        "next": next_url,
    }
    return AUTHORIZE_URL + "?" + urllib.parse.urlencode(params)


async def exchange_code(code: str, state: str) -> Tuple[bool, str, Optional[Dict[str, Any]]]:
    """用授权码换用户信息。

    **异步实现**：`requests` 是同步库，直接在 handler 里调用会阻塞
    事件循环。这里把两次网络请求丢到线程池里跑。

    Args:
        code: Google 回带的授权码。
        state: Google 回带的 state，用于与本地记录比对。

    Returns:
        `(是否成功, 错误信息, 用户信息)`。
        成功时用户信息含 `email`、`name`、`picture`；
        失败时错误信息是可展示的原因。
    """
    cfg = oauth_config()
    if not all(cfg[k] for k in ("client_id", "client_secret", "redirect_uri")):
        return False, "oauth_not_configured", None

    loop = asyncio.get_running_loop()
    return await loop.run_in_executor(
        None, _exchange_code_blocking, code, state, cfg)


def _exchange_code_blocking(
        code: str,
        state: str,
        cfg: Dict[str, str]
) -> Tuple[bool, str, Optional[Dict[str, Any]]]:
    """用授权码换用户信息（同步实现，跑在线程池里）。

    Args:
        code: Google 回带的授权码。
        state: Google 回带的 state。
        cfg: OAuth 配置。

    Returns:
        `(是否成功, 错误信息, 用户信息)`。
    """
    try:
        resp = requests.post(
            TOKEN_URL,
            data={
                "code": code,
                "client_id": cfg["client_id"],
                "client_secret": cfg["client_secret"],
                "redirect_uri": cfg["redirect_uri"],
                "grant_type": "authorization_code",
                "state": state,
            },
            timeout=HTTP_TIMEOUT,
        )
    except requests.RequestException as exc:
        return False, f"token_request_failed: {exc}", None

    if resp.status_code != 200:
        return False, f"token_status_{resp.status_code}", None

    try:
        token = resp.json().get("access_token")
    except ValueError:
        return False, "token_response_invalid", None
    if not token:
        return False, "token_missing", None

    try:
        info_resp = requests.get(
            USERINFO_URL,
            headers={"Authorization": f"Bearer {token}"},
            timeout=HTTP_TIMEOUT,
        )
    except requests.RequestException as exc:
        return False, f"userinfo_request_failed: {exc}", None

    if info_resp.status_code != 200:
        return False, f"userinfo_status_{info_resp.status_code}", None

    try:
        info = info_resp.json()
    except ValueError:
        return False, "userinfo_response_invalid", None

    email = (info.get("email") or "").strip()
    if not email:
        return False, "email_missing", None

    return True, "", {
        "email": email,
        "name": (info.get("name") or email.split("@")[0]).strip(),
        "picture": info.get("picture") or "",
    }


def sign_in(handler, user: Dict[str, Any]) -> None:
    """写会话 cookie。

    cookie 的值只有用户 id。用户名、邮箱、头像都在库里，
    每次请求现查 —— 用户改了资料或被注销，不用等 cookie 过期。

    Args:
        handler: Tornado handler。
        user: 用户记录，含 `id`。

    Returns:
        无。
    """
    handler.set_secure_cookie(
        SESSION_COOKIE, str(user["id"]), expires_days=SESSION_TTL // 86400,
        httponly=True, samesite="Lax",
        secure=bool((getattr(handler.request, "protocol", "") or "") == "https"),
    )


def sign_out(handler) -> None:
    """清会话 cookie。

    Args:
        handler: Tornado handler。

    Returns:
        无。
    """
    handler.clear_cookie(SESSION_COOKIE, httponly=True, samesite="Lax")


async def current_user(handler) -> Optional[Dict[str, Any]]:
    """取当前登录用户。

    Args:
        handler: Tornado handler。

    Returns:
        含 `id`、`email`、`name`、`picture` 的字典；
        未登录、cookie 损坏、用户已删除时返回 None。
    """
    raw = handler.get_secure_cookie(SESSION_COOKIE)
    if not raw:
        return None
    try:
        user_id = int(raw.decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        return None

    try:
        record = await db.fetch_user_by_id(user_id)
    except SQLAlchemyError:
        # 数据库不可用时按未登录处理 —— 不能让一个查询失败把整个页面打挂。
        return None

    if not record or record.get("is_deleted"):
        return None

    return {
        "id": record["id"],
        "email": record.get("email", ""),
        "name": record.get("username", ""),
        "picture": record.get("profile_picture") or "",
    }
