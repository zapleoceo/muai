"""Тесты encryption токенов."""
from __future__ import annotations

import asyncio
import re
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from cryptography.fernet import InvalidToken
from vera_shared.crypto import (
    ENCRYPTED_PREFIX,
    StorageKeyError,
    decrypt,
    encrypt,
    is_encrypted,
)

SECRET = "".join(('test-sec', 'ret-key-', 'for-encr', 'yption-3', '2bytes-l', 'ong-enou', 'gh'))


def test_encrypt_returns_versioned_format():
    encrypted = encrypt("my-api-key-12345", secret=SECRET)
    assert encrypted.startswith(ENCRYPTED_PREFIX)


def test_decrypt_returns_original():
    plain = "csk-abcdef123456"
    encrypted = encrypt(plain, secret=SECRET)
    assert decrypt(encrypted, secret=SECRET) == plain


def test_decrypt_plaintext_rejected_by_default(monkeypatch):
    # Security fix: plaintext без префикса теперь отклоняется по умолчанию —
    # закрывает вектор «атакующий с DB write подсовывает свой sk-...»
    monkeypatch.delenv("ALLOW_PLAINTEXT_TOKENS", raising=False)
    with pytest.raises(InvalidToken):
        decrypt("sk-old-format-no-prefix", secret=SECRET)


def test_decrypt_plaintext_allowed_with_migration_flag(monkeypatch):
    # Для одноразовой legacy-миграции — явный opt-in через env
    monkeypatch.setenv("ALLOW_PLAINTEXT_TOKENS", "1")
    plain_legacy = "sk-old-format-no-prefix"
    assert decrypt(plain_legacy, secret=SECRET) == plain_legacy


def test_is_encrypted():
    assert is_encrypted("enc1:abc123") is True
    assert is_encrypted("sk-plain") is False
    assert is_encrypted("") is False


def test_decrypt_with_wrong_secret_raises():
    encrypted = encrypt("secret-data", secret=SECRET)
    with pytest.raises(InvalidToken):
        decrypt(encrypted, secret="completely-different-secret")


def test_encrypt_empty_secret_raises(monkeypatch):
    # secret="" falls back на token_secret() из env — чистим env чтобы
    # проверить именно отказ при полном отсутствии секрета
    monkeypatch.delenv("TOKEN_SECRET", raising=False)
    monkeypatch.delenv("SESSION_SECRET", raising=False)
    monkeypatch.delenv("ALLOW_SESSION_SECRET_FALLBACK", raising=False)
    with pytest.raises(ValueError):
        encrypt("data", secret="")


def test_encrypt_two_invocations_produce_different_output():
    # Fernet добавляет IV → одинаковый input даёт разный output
    a = encrypt("same-input", secret=SECRET)
    b = encrypt("same-input", secret=SECRET)
    assert a != b
    # Но оба расшифровываются корректно
    assert decrypt(a, secret=SECRET) == decrypt(b, secret=SECRET) == "same-input"


def test_decrypt_modified_payload_fails():
    encrypted = encrypt("secret", secret=SECRET)
    # Изменяем один байт
    bad = encrypted[:-5] + "XXXXX"
    with pytest.raises(InvalidToken):
        decrypt(bad, secret=SECRET)


KEY_1 = "1:" + "a1" * 32
KEY_2 = "2:" + "b2" * 32
#: Записан прежним кодом: Fernet с ключом sha256(SECRET). Открытый текст: old-row
OLD_ROW = "enc1:gAAAAABrLmWYSBEFqQi3jZrGb8MwfpzXuNr0aKrQ_6IlNqOaWgwqLGmDYp54nMc4L2kmhmvA0AiSdE5sGOCTyQFryMFsRqTHAQ=="


@pytest.fixture
def storage(monkeypatch):
    def set_keys(write: str = "", read: str = "", token_secret: str = SECRET) -> None:
        monkeypatch.setenv("TOKEN_SECRET", token_secret)
        monkeypatch.setenv("TOKEN_STORAGE_KEY", write)
        monkeypatch.setenv("TOKEN_STORAGE_KEY_READ", read)
    set_keys()
    return set_keys


def test_an_old_row_is_read_with_and_without_the_storage_key(storage):
    assert decrypt(OLD_ROW) == "old-row"
    storage(KEY_1, KEY_2)
    assert decrypt(OLD_ROW) == "old-row"


def test_the_new_format_is_written_only_with_the_writing_key(storage):
    storage(read=KEY_1)
    assert encrypt("token").startswith("enc1:")
    storage(KEY_1)
    value = encrypt("token")
    assert value.startswith("enc2:1:") and is_encrypted(value)
    storage(read=KEY_1, token_secret="unrelated")
    assert decrypt(value) == "token"


def test_two_keys_are_read_and_the_current_one_writes(storage):
    storage(KEY_1)
    first = encrypt("token")
    storage(KEY_2, KEY_1)
    assert decrypt(first) == "token" and encrypt("token").startswith("enc2:2:")


def test_the_storage_key_is_not_the_plain_hash_of_its_secret(storage):
    storage(KEY_1)
    payload = encrypt("token").split(":", 2)[2]
    with pytest.raises(InvalidToken):
        decrypt("enc1:" + payload, secret=KEY_1[2:])


def test_an_explicit_secret_ignores_the_storage_keys(storage):
    """Ключи хаба, комнаты и будильника Duet свои; колонка хаба принимает только enc1."""
    storage(KEY_1)
    value = encrypt("token", secret="hub-key")
    assert value.startswith("enc1:") and decrypt(value, secret="hub-key") == "token"
    with pytest.raises(InvalidToken, match="storage key"):
        decrypt(encrypt("token"), secret="hub-key")


def test_a_missing_or_malformed_key_is_a_setup_fault(storage):
    """ValueError, а не InvalidToken: по InvalidToken приём Slack гасит подключение."""
    storage(KEY_1)
    value = encrypt("token")
    storage(KEY_2)
    with pytest.raises(StorageKeyError, match="version 1 is not set"):
        decrypt(value)
    for raw in ("a1" * 32, "1:short-synthetic", "0:" + "a1" * 32):
        storage(raw)
        with pytest.raises(StorageKeyError) as error:
            encrypt("token")
        assert raw not in str(error.value) and "TOKEN_STORAGE_KEY" in str(error.value)
    storage(KEY_1, "1:" + "c3" * 32)
    with pytest.raises(StorageKeyError, match="share a version"):
        decrypt(value)


def test_a_wrong_key_says_which_one_without_values(storage):
    storage(KEY_1)
    value = encrypt("token")
    storage("1:" + "c3" * 32, token_secret="unrelated")
    with pytest.raises(InvalidToken, match="version 1 does not open") as sealed:
        decrypt(value)
    with pytest.raises(InvalidToken, match="does not open this enc1") as old:
        decrypt(OLD_ROW)
    text = str(sealed.value) + str(old.value)
    assert "c3c3" not in text and "unrelated" not in text and value[7:] not in text
    with pytest.raises(InvalidToken, match="Damaged"):
        decrypt("enc2:1")


ROOT = Path(__file__).resolve().parents[2]
#: Кто вправе знать вид шифртекста. Остальные спрашивают crypto.is_encrypted.
PREFIX_OWNERS = {
    "shared/vera_shared/crypto.py",
    "scripts/reencrypt_tokens.py",
    "scripts/migrate_gmail_accounts.py",     # формат Vera 2
    "infra/migrations/064_mcp_hub.sql",      # ключ хаба, всегда enc1
}


def test_nobody_else_checks_the_prefix():
    """Проверка на enc1 прятала Bybit после включения ключа хранения."""
    prefix = re.compile(r"\benc\d\b|(ENCRYPTED|STORAGE)_PREFIX")
    found = {path.relative_to(ROOT).as_posix()
             for base in ("shared", "services", "scripts", "infra") for path in (ROOT / base).rglob("*")
             if path.suffix in {".py", ".sql", ".sh", ".js", ".mjs", ".yml"} and "node_modules" not in path.parts
             and prefix.search(path.read_text(encoding="utf-8", errors="replace"))}
    assert found == PREFIX_OWNERS


def test_the_gmail_check_prints_no_token(monkeypatch, capsys):
    monkeypatch.syspath_prepend(str(ROOT / "scripts"))
    sys.modules.pop("verify_gmail_token", None)
    import verify_gmail_token as check

    monkeypatch.setenv("GMAIL_CLIENT_ID", "id")
    monkeypatch.setenv("GMAIL_CLIENT_SECRET", "synthetic")
    row = SimpleNamespace(email="box@mine.example", refresh_token_enc=encrypt("refresh-synthetic"))
    session, http = MagicMock(), MagicMock()
    result = MagicMock()
    result.scalars.return_value.all.return_value = [row]
    session.return_value.__aenter__.return_value.execute = AsyncMock(return_value=result)
    http.return_value.__aenter__.return_value.post = AsyncMock(
        return_value=SimpleNamespace(status_code=200, text='{"access_token": "access-synthetic"}'))
    monkeypatch.setattr(check, "init_engine", AsyncMock())
    monkeypatch.setattr(check, "get_session", session)
    monkeypatch.setattr(check.httpx, "AsyncClient", http)
    asyncio.run(check.main())
    out = capsys.readouterr().out
    assert "HTTP 200" in out and "refresh-" not in out and "access" not in out
