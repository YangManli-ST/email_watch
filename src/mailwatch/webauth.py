"""Web 登录安全基础：密码哈希、授权码加密、CSRF 令牌与会话令牌。

- 密码：PBKDF2-HMAC-SHA256 + 每账号随机盐，库内只存哈希；
- 授权码：IMAP 同步需要原文，因此加密保存。密钥在本机 data/web_secret.key，
  密文 = nonce || ciphertext || tag，加密流与 tag 均由 HMAC-SHA256 派生，
  篡改密文或密钥不匹配时抛 InvalidToken；
- 所有摘要/令牌比较使用 hmac.compare_digest，任何函数都不打印明文凭证。
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import os
import secrets
from pathlib import Path

from .config import ConfigError

_PBKDF2_PREFIX = "pbkdf2_sha256"
_PBKDF2_ITERATIONS = 200_000
_MAX_ITERATIONS = 2_000_000
_SALT_BYTES = 16
_NONCE_BYTES = 16
_TAG_BYTES = 32
_KEY_BYTES = 32
_KEY_HEX_LEN = _KEY_BYTES * 2


class InvalidToken(ValueError):
    """密文格式非法、被篡改或密钥不匹配。"""


def hash_password(password: str, *, iterations: int = _PBKDF2_ITERATIONS) -> str:
    """生成带随机盐的密码哈希串：pbkdf2_sha256$迭代次数$盐$摘要。"""
    if not password:
        raise ValueError("密码不能为空")
    salt = secrets.token_bytes(_SALT_BYTES)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, iterations)
    return f"{_PBKDF2_PREFIX}${iterations}${salt.hex()}${digest.hex()}"


def verify_password(password: str, stored: str) -> bool:
    """常量时间校验密码；哈希格式非法一律视为不匹配。"""
    if not password or not stored:
        return False
    try:
        prefix, iterations_text, salt_hex, digest_hex = stored.split("$")
        iterations = int(iterations_text)
        salt = bytes.fromhex(salt_hex)
        expected = bytes.fromhex(digest_hex)
    except (ValueError, AttributeError):
        return False
    if prefix != _PBKDF2_PREFIX or not salt or not expected:
        return False
    if iterations < 1 or iterations > _MAX_ITERATIONS:
        return False
    digest = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, iterations)
    return hmac.compare_digest(digest, expected)


def key_path(root: str | Path) -> Path:
    """本机加密密钥文件路径（不入库、不进版本库）。"""
    return Path(root) / "data" / "web_secret.key"


def _read_key(path: Path) -> bytes:
    try:
        raw = path.read_text(encoding="ascii").strip()
        key = bytes.fromhex(raw)
    except (OSError, ValueError) as exc:
        raise ConfigError(f"加密密钥文件损坏：{path}（请删除后重新登录生成）") from exc
    if len(key) != _KEY_BYTES:
        raise ConfigError(f"加密密钥文件损坏：{path}（请删除后重新登录生成）")
    return key


def load_or_create_key(root: str | Path) -> bytes:
    """读取本机密钥；不存在时以 0600 权限创建 32 字节随机密钥。"""
    path = key_path(root)
    if path.is_file():
        return _read_key(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    key = secrets.token_bytes(_KEY_BYTES)
    try:
        fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    except FileExistsError:
        return _read_key(path)
    try:
        os.write(fd, key.hex().encode("ascii"))
    finally:
        os.close(fd)
    return key


def _keystream(key: bytes, nonce: bytes, length: int) -> bytes:
    """HMAC-SHA256 计数器模式密钥流（仅用于本机凭证加密）。"""
    out = bytearray()
    counter = 0
    while len(out) < length:
        block = hmac.new(
            key, b"mw-enc-v1" + nonce + counter.to_bytes(4, "big"), hashlib.sha256
        ).digest()
        out.extend(block)
        counter += 1
    return bytes(out[:length])


def _tag(key: bytes, nonce: bytes, cipher: bytes) -> bytes:
    return hmac.new(key, b"mw-tag-v1" + nonce + cipher, hashlib.sha256).digest()


def encrypt_secret(plaintext: str, key: bytes) -> str:
    """加密短凭证（邮箱授权码），返回 urlsafe base64 字符串。"""
    data = plaintext.encode("utf-8")
    nonce = secrets.token_bytes(_NONCE_BYTES)
    stream = _keystream(key, nonce, len(data))
    cipher = bytes(a ^ b for a, b in zip(data, stream))
    blob = nonce + cipher + _tag(key, nonce, cipher)
    return base64.urlsafe_b64encode(blob).decode("ascii")


def decrypt_secret(blob: str, key: bytes) -> str:
    """校验并解密凭证；格式非法、被篡改或密钥不匹配抛 InvalidToken。"""
    try:
        raw = base64.urlsafe_b64decode(blob.encode("ascii"))
    except (ValueError, UnicodeEncodeError) as exc:
        raise InvalidToken("密文格式非法") from exc
    if len(raw) < _NONCE_BYTES + _TAG_BYTES:
        raise InvalidToken("密文长度非法")
    nonce = raw[:_NONCE_BYTES]
    cipher = raw[_NONCE_BYTES:-_TAG_BYTES]
    tag = raw[-_TAG_BYTES:]
    if not hmac.compare_digest(tag, _tag(key, nonce, cipher)):
        raise InvalidToken("密文校验失败")
    stream = _keystream(key, nonce, len(cipher))
    try:
        return bytes(a ^ b for a, b in zip(cipher, stream)).decode("utf-8")
    except UnicodeDecodeError as exc:
        raise InvalidToken("明文解码失败") from exc


def new_session_token() -> str:
    """浏览器 cookie 中保存的随机会话令牌（不落库，库内只存摘要）。"""
    return secrets.token_urlsafe(32)


def session_token_hash(token: str) -> str:
    return hashlib.sha256(token.encode("ascii")).hexdigest()


def csrf_token(session_token: str, key: bytes) -> str:
    """由会话令牌与密钥派生的 CSRF 令牌；不暴露会话令牌本身。"""
    digest = hmac.new(key, b"mw-csrf-v1" + session_token.encode("ascii"), hashlib.sha256).digest()
    return base64.urlsafe_b64encode(digest).decode("ascii").rstrip("=")


def verify_csrf(submitted: str | None, session_token: str, key: bytes) -> bool:
    if not submitted or not session_token:
        return False
    return hmac.compare_digest(submitted, csrf_token(session_token, key))
