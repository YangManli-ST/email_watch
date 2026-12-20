"""Web 安全基础测试：密码哈希、授权码加密、密钥文件、CSRF 与会话令牌。"""

from __future__ import annotations

import base64

import pytest

from mailwatch import webauth
from mailwatch.config import ConfigError


def _tamper(blob: str, position: int = 20) -> str:
    raw = bytearray(base64.urlsafe_b64decode(blob.encode("ascii")))
    raw[position % len(raw)] ^= 0x01
    return base64.urlsafe_b64encode(bytes(raw)).decode("ascii")


def test_password_hash_and_verify():
    hashed = webauth.hash_password("MailPass@123")
    assert hashed.startswith("pbkdf2_sha256$200000$")
    assert "MailPass@123" not in hashed
    assert webauth.verify_password("MailPass@123", hashed)
    assert not webauth.verify_password("mailpass@123", hashed)
    assert not webauth.verify_password("", hashed)


def test_password_hash_uses_unique_salt():
    first = webauth.hash_password("same-password")
    second = webauth.hash_password("same-password")
    assert first != second
    assert webauth.verify_password("same-password", first)
    assert webauth.verify_password("same-password", second)


@pytest.mark.parametrize(
    "stored",
    [
        "",
        "plain-text-password",
        "pbkdf2_sha256$abc$00$00",
        "pbkdf2_sha256$1000$zz$00",
        "md5$1000$00$00",
        "pbkdf2_sha256$999999999$00$00",
        "pbkdf2_sha256$1000$00$00",
    ],
)
def test_verify_password_rejects_malformed_hashes(stored):
    assert not webauth.verify_password("anything", stored)


def test_hash_password_rejects_empty_password():
    with pytest.raises(ValueError, match="密码不能为空"):
        webauth.hash_password("")


def test_key_file_created_once_with_32_bytes(tmp_path):
    key = webauth.load_or_create_key(tmp_path)
    assert len(key) == 32
    path = webauth.key_path(tmp_path)
    assert path.is_file()
    assert len(path.read_text(encoding="ascii").strip()) == 64
    assert webauth.load_or_create_key(tmp_path) == key


@pytest.mark.parametrize("content", ["not-hex", "abcd", "00" * 31])
def test_corrupted_key_file_raises_config_error(tmp_path, content):
    path = webauth.key_path(tmp_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="ascii")
    with pytest.raises(ConfigError, match="加密密钥文件损坏"):
        webauth.load_or_create_key(tmp_path)


def test_encrypt_secret_roundtrip_and_random_nonce(tmp_path):
    key = webauth.load_or_create_key(tmp_path)
    plain = "AuthCode-授权码-123_xyz"
    first = webauth.encrypt_secret(plain, key)
    second = webauth.encrypt_secret(plain, key)
    assert first != second
    assert plain not in first
    assert webauth.decrypt_secret(first, key) == plain
    assert webauth.decrypt_secret(second, key) == plain
    assert webauth.decrypt_secret(webauth.encrypt_secret("", key), key) == ""


def test_decrypt_secret_rejects_tampered_or_wrong_key(tmp_path):
    key = webauth.load_or_create_key(tmp_path)
    other_key = webauth.load_or_create_key(tmp_path / "other")
    blob = webauth.encrypt_secret("AuthCode-123456", key)

    with pytest.raises(webauth.InvalidToken):
        webauth.decrypt_secret(_tamper(blob, 5), key)  # 密文位被改
    with pytest.raises(webauth.InvalidToken):
        webauth.decrypt_secret(_tamper(blob, -1), key)  # 校验标签被改
    with pytest.raises(webauth.InvalidToken):
        webauth.decrypt_secret(blob, other_key)  # 密钥不匹配
    with pytest.raises(webauth.InvalidToken):
        webauth.decrypt_secret(base64.urlsafe_b64encode(b"short").decode("ascii"), key)
    with pytest.raises(webauth.InvalidToken):
        webauth.decrypt_secret("不是base64", key)


def test_session_tokens_are_random_and_hashed():
    first = webauth.new_session_token()
    second = webauth.new_session_token()
    assert first != second and len(first) >= 32
    assert webauth.session_token_hash(first) != first
    assert webauth.session_token_hash(first) == webauth.session_token_hash(first)


def test_csrf_token_bound_to_session_and_key(tmp_path):
    key = webauth.load_or_create_key(tmp_path)
    token = webauth.new_session_token()
    csrf = webauth.csrf_token(token, key)

    assert csrf != token and token not in csrf
    assert webauth.verify_csrf(csrf, token, key)
    assert not webauth.verify_csrf(csrf, webauth.new_session_token(), key)
    assert not webauth.verify_csrf("forged", token, key)
    assert not webauth.verify_csrf(None, token, key)
    assert not webauth.verify_csrf(csrf, "", key)
    assert not webauth.verify_csrf(csrf, token, webauth.load_or_create_key(tmp_path / "other"))
