"""
auth_core.py —— 密码的保存与校验（发布时用 build_so.sh 编译成 auth_core*.so）
作用：
  - hash_password：先用本机密钥（pepper）做 HMAC，再用 argon2id 哈希。数据库里只有哈希，读不出原密码；
  - verify_password：校验密码，参数过时会提示需要重新哈希；
  - 本机密钥保存在 data/auth_secret（权限 600），换一台电脑或丢了这个文件，旧密码全部失效。
边界说明：
  编译成 .so 只是让逻辑和密钥位置不那么容易被直接读到，真正的保护来自不可逆的哈希和文件权限。
"""
from __future__ import annotations
import hashlib
import hmac
import os
import secrets

from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerificationError, VerifyMismatchError

from meagent import paths

_HASHER = PasswordHasher(time_cost=3, memory_cost=64 * 1024, parallelism=2)
MIN_PASSWORD_LEN = 8


def _secret_file() -> str:
    return os.getenv("AUTH_SECRET_FILE") or paths.data("auth_secret")


def _pepper() -> bytes:
    path = _secret_file()
    try:
        with open(path, "rb") as f:
            data = f.read()
        if len(data) >= 32:
            return data
    except OSError:
        pass
    data = secrets.token_bytes(32)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "wb") as f:
        f.write(data)
    return data


def _peppered(password: str) -> str:
    return hmac.new(_pepper(), password.encode("utf-8"), hashlib.sha256).hexdigest()


def check_strength(password: str) -> str:
    """不合格时返回原因，合格返回空字符串。"""
    if len(password or "") < MIN_PASSWORD_LEN:
        return f"密码至少 {MIN_PASSWORD_LEN} 位"
    if password.isdigit() or password.isalpha():
        return "密码需要同时包含字母和数字（或符号）"
    return ""


def hash_password(password: str) -> str:
    return _HASHER.hash(_peppered(password))


def verify_password(stored: str, password: str) -> tuple[bool, bool]:
    """返回 (是否正确, 是否需要用新参数重新哈希)。"""
    try:
        _HASHER.verify(stored or "", _peppered(password or ""))
    except (VerifyMismatchError, VerificationError, InvalidHashError):
        return False, False
    return True, _HASHER.check_needs_rehash(stored)


def generate_password(length: int = 12) -> str:
    alphabet = "abcdefghjkmnpqrstuvwxyzABCDEFGHJKMNPQRSTUVWXYZ23456789"
    while True:
        text = "".join(secrets.choice(alphabet) for _ in range(length))
        if not check_strength(text):
            return text


def new_token() -> tuple[str, str]:
    """返回 (发给浏览器的令牌, 存进数据库的令牌哈希)。"""
    token = secrets.token_urlsafe(32)
    return token, hashlib.sha256(token.encode()).hexdigest()


def token_digest(token: str) -> str:
    return hashlib.sha256((token or "").encode()).hexdigest()
