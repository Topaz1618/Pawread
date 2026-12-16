"""用户 API Key 的加密存储与掩码显示。

**职责**：把用户填的服务商 API Key 加密后存进 `user.llm_api_key`，
读取时解密；对外展示时一律掩码，接口永远不回传明文。

**为什么必须可逆**：Key 要在调用模型时原样发出去，
所以不能用哈希。对称加密是唯一的选择。

**为什么用 Fernet**：`cryptography` 库的 Fernet 是 AES-128-CBC
加 HMAC 认证的标准组合，密钥一次派生、加解密都带完整性校验，
数据被篡改会直接抛错而不是解出一段垃圾。

**密钥从哪来**：不新增一个必须配置的密钥项，从已有的
`PAWREAD_COOKIE_SECRET` 派生 —— 它本来就要求部署时固定配置。
换了它，旧的密文解不开（解密返回空串，用户需要重填 Key），
这与会话失效是同一个后果，语义一致。

**上游**：`pawread/web/user_llm.py`、`pawread/web/api.py`。
"""

from __future__ import annotations

import base64
import hashlib

from cryptography.fernet import Fernet, InvalidToken

from ..env import get_str

#: 密文的展示前缀。用来区分「已加密」与「旧数据里的明文」。
CIPHER_PREFIX = "enc:"


_WARNED_EMPTY_SECRET = False


def _fernet() -> Fernet:
    """从 `PAWREAD_COOKIE_SECRET` 派生 Fernet 密钥。

    **必须是确定性的**：同一份配置每次启动派生出同一个密钥，
    否则重启后所有已存的 Key 都解不开。

    Returns:
        Fernet 实例。
    """
    # 核心代码：sha256 摘要后转 urlsafe base64，
    # 得到 Fernet 要求的 32 字节 urlsafe base64 编码的 key。
    secret = get_str("PAWREAD_COOKIE_SECRET", "")
    if not secret:
        raise RuntimeError(
            "PAWREAD_COOKIE_SECRET is not configured; refusing to encrypt API keys "
            "with a publicly derivable empty-string key. Set a long random secret.")
    digest = hashlib.sha256(secret.encode("utf-8")).digest()
    return Fernet(base64.urlsafe_b64encode(digest))


def encrypt_api_key(plain: str) -> str:
    """加密 API Key。

    Args:
        plain: 明文 Key。空串原样返回。

    Returns:
        带 `enc:` 前缀的密文字符串。
    """
    if not plain:
        return ""
    # 空密钥时 _fernet 抛 RuntimeError —— 调用方（Profile 保存）应提示用户配置，
    # 这里不静默降级为明文/弱密钥。测试可显式设置 env。
    token = _fernet().encrypt(plain.encode("utf-8")).decode("ascii")
    return CIPHER_PREFIX + token


def decrypt_api_key(cipher: str) -> str:
    """解密 API Key。

    **失败返回空串，不抛异常**：Key 解不开时用户只是需要重填，
    不应该让整个请求 500。没有 `enc:` 前缀的值按旧明文数据处理。

    Args:
        cipher: 存库的字符串。

    Returns:
        明文 Key；解不开时返回空串。
    """
    if not cipher:
        return ""
    if not cipher.startswith(CIPHER_PREFIX):
        # 兼容早期直接存明文的数据。
        return cipher
    token = cipher[len(CIPHER_PREFIX):]
    try:
        return _fernet().decrypt(token.encode("ascii")).decode("utf-8")
    except (InvalidToken, ValueError, RuntimeError):
        return ""


def mask_api_key(plain: str) -> str:
    """把 API Key 掩码成可展示的样子。

    规则：保留前 3 个字符与末 4 个字符，中间用 `…`；
    太短的 Key 全部打码，避免掩码反而泄露了大部分内容。

    Args:
        plain: 明文 Key。

    Returns:
        掩码后的字符串；空串返回空串。
    """
    if not plain:
        return ""
    if len(plain) <= 10:
        return "•" * len(plain)
    return f"{plain[:3]}…{plain[-4:]}"
