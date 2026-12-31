"""scripts/reencrypt_tokens.py: показ, запись, повтор, обрыв, откат и полнота списка мест."""
from __future__ import annotations

import os
import sys

import pytest
import pytest_asyncio
import reencrypt_kit as kit
from reencrypt_kit import (
    KEPT,
    KEY_1,
    KEY_2,
    keys,
    readable,
    script,
    seed,
    stored,
    untouched,
)
from vera_shared import crypto
from vera_shared.db import (  # noqa: F401
    models_console,
    models_hub,
    models_room_events,
    models_room_oauth,
)
from vera_shared.db.engine import Base, get_session
from vera_shared.db.models_sources import SlackAuthRow


@pytest_asyncio.fixture
async def sessions(sqlite_db, tmp_path, monkeypatch):
    keys(monkeypatch)
    await seed(tmp_path)
    return tmp_path


@pytest.mark.asyncio
async def test_the_preview_counts_and_changes_nothing(sessions, monkeypatch, capsys) -> None:
    before = await stored(sessions)
    keys(monkeypatch, KEY_1)
    assert await script.run(False, sessions) == 0
    out = capsys.readouterr().out
    assert await stored(sessions) == before
    assert "gmail_accounts.refresh_token_enc: всего 1, enc1 1, перешифровать 1" in out
    assert "Итого: всего 9, enc1 9, перешифровать 9" in out
    assert "console_secrets.value_enc: 1 на своём ключе" in out
    assert kit.says_nothing_secret(out, before)


@pytest.mark.asyncio
async def test_everything_moves_once_and_nothing_else_changes(sessions, monkeypatch, capsys) -> None:
    os.utime(sessions / kit.FILES[0], (1000, 1000))
    keys(monkeypatch, KEY_1)
    assert await script.run(True, sessions) == 0
    moved = await stored(sessions)
    assert all(value.startswith("enc2:1:") for value in moved)
    assert (sessions / kit.FILES[0]).stat().st_mtime == 1000
    assert await untouched() == KEPT
    keys(monkeypatch, KEY_1, token_secret="another-synthetic-secret")
    assert await readable(sessions)
    capsys.readouterr()
    assert await script.run(True, sessions) == 0
    out = capsys.readouterr().out
    assert await stored(sessions) == moved and "перешифровано" not in out
    assert kit.says_nothing_secret(out, moved)


@pytest.mark.asyncio
async def test_a_stop_in_the_middle_keeps_every_value_readable(sessions, monkeypatch) -> None:
    keys(monkeypatch, KEY_1)
    encrypt, calls = crypto.encrypt, []

    def failing(plain: str) -> str:
        calls.append(plain)
        if len(calls) == 4:
            raise RuntimeError("stop")
        return encrypt(plain)

    monkeypatch.setattr(crypto, "encrypt", failing)
    with pytest.raises(RuntimeError):
        await script.run(True, sessions)
    assert await readable(sessions) and sorted({v[:5] for v in await stored(sessions)}) == ["enc1:", "enc2:"]
    monkeypatch.setattr(crypto, "encrypt", encrypt)
    assert await script.run(True, sessions) == 0
    assert await readable(sessions) and {v[:7] for v in await stored(sessions)} == {"enc2:1:"}
    assert await untouched() == KEPT


@pytest.mark.asyncio
async def test_a_mailbox_and_its_grant_change_together(sessions, monkeypatch) -> None:
    async def stop(*_args) -> None:
        raise RuntimeError("stop")

    keys(monkeypatch, KEY_1)
    monkeypatch.setattr(script, "_keep_gmail_grant", stop)
    with pytest.raises(RuntimeError):
        await script.run(True, sessions)
    assert await untouched() == KEPT


@pytest.mark.asyncio
async def test_a_file_survives_a_stop_before_its_replacement(sessions, monkeypatch) -> None:
    def stop(*_args) -> None:
        raise RuntimeError("stop")

    keys(monkeypatch, KEY_1)
    with monkeypatch.context() as patch:
        patch.setattr(script.os, "fsync", stop)
        with pytest.raises(RuntimeError):
            await script.run(True, sessions)
    assert await readable(sessions)
    assert await script.run(True, sessions) == 0
    assert await readable(sessions) and not list(sessions.rglob("*.rekey"))


@pytest.mark.asyncio
async def test_a_delivered_message_does_not_come_back(sessions, monkeypatch) -> None:
    keys(monkeypatch, KEY_1)
    path = sessions / kit.FILES[0]
    with monkeypatch.context() as patch:
        patch.setattr(script.os, "fsync", lambda _fd: path.unlink(missing_ok=True))
        assert await script.run(True, sessions) == 0
    assert not path.exists() and not list(sessions.rglob("*.rekey"))


@pytest.mark.skipif(sys.platform != "linux", reason="renameat2")
@pytest.mark.asyncio
async def test_a_message_deleted_right_before_the_swap_stays_deleted(sessions, monkeypatch) -> None:
    keys(monkeypatch, KEY_1)
    path, swap = sessions / kit.FILES[0], script._swap

    def deleted_first(draft, target) -> None:
        path.unlink(missing_ok=True)
        swap(draft, target)

    monkeypatch.setattr(script, "_swap", deleted_first)
    assert await script.run(True, sessions) == 0
    assert not path.exists() and not list(sessions.rglob("*.rekey"))
    assert crypto.decrypt((sessions / kit.FILES[1]).read_text("ascii")) == "stuck"


@pytest.mark.asyncio
async def test_without_a_storage_key_values_return_to_the_old_format(sessions, monkeypatch) -> None:
    keys(monkeypatch, KEY_1)
    await script.run(True, sessions)
    keys(monkeypatch, read=KEY_1)
    assert await script.run(True, sessions) == 0
    keys(monkeypatch)
    assert await readable(sessions) and {v[:5] for v in await stored(sessions)} == {"enc1:"}
    assert await untouched() == KEPT


@pytest.mark.asyncio
async def test_a_wrong_key_is_named_and_leaves_the_rows(sessions, monkeypatch, capsys) -> None:
    before = await stored(sessions)
    keys(monkeypatch, KEY_1, token_secret="another-synthetic-secret")
    assert await script.run(True, sessions) == 1
    out = capsys.readouterr().out
    assert await stored(sessions) == before
    assert "не читается (The key does not open this enc1 value" in out
    assert kit.says_nothing_secret(out, before)


@pytest.mark.asyncio
async def test_the_start_needs_the_volume_and_hides_foreign_errors(sessions, monkeypatch, capsys) -> None:
    async def fail(*_args) -> int:
        raise OSError("tg-session")

    monkeypatch.delenv("TELEGRAM_SESSION_DIR", raising=False)
    assert await script._main(False) == 2
    monkeypatch.setenv("TELEGRAM_SESSION_DIR", str(sessions))
    keys(monkeypatch, "short")
    assert await script._main(False) == 2
    monkeypatch.setattr(script, "run", fail)
    assert await script._main(False) == 2
    err = capsys.readouterr().err
    assert "ingestor-telegram" in err and "TOKEN_STORAGE_KEY must be" in err and "OSError" in err
    assert "tg-session" not in err and "short" not in err


@pytest.mark.asyncio
async def test_a_plaintext_row_is_reported_without_its_text(sessions, monkeypatch, capsys) -> None:
    async with get_session() as s:
        (await s.get(SlackAuthRow, 1)).token_enc = "plain-synthetic"
    keys(monkeypatch, KEY_2)
    assert await script.run(True, sessions) == 1
    out = capsys.readouterr().out
    assert "slack_auth.token_enc: всего 1, без шифра 1, не читается" in out and "plain-synthetic" not in out


def test_every_encrypted_column_is_known_to_the_script() -> None:
    """Новая колонка с шифртекстом без строки в списке осталась бы на прежнем ключе."""
    found = {(t.name, c.name) for t in Base.metadata.tables.values() for c in t.columns
             if c.name.endswith("_enc") or c.name.startswith("encrypted_")}
    places = [*script.PLACES, *(place for place, _ in script.OTHER_KEYS)]
    assert found == {(p.model.__tablename__, p.column) for p in places if not p.key}


def test_the_studio_lock_is_the_one_of_the_pult() -> None:
    from dashboard.console.studio_team import repo

    assert script.STUDIO_LOCK == repo.LOCK_KEY


@pytest.mark.asyncio
async def test_cloud_pickup_key_is_preserved_during_token_rotation(
        sessions, monkeypatch) -> None:
    from vera_shared.db.models_console import ConsoleSecretRow
    from vera_shared.office import cloud_launchers
    from vera_shared.office.cloud_launchers import SECRET
    from vera_shared.timeutil import utc_naive_now

    monkeypatch.setenv("PULT_MCP_KEY", "ab" * 32)
    launcher = cloud_launchers.Launcher("Claude", "claude", "trig_TEST", "private-cloud-token")
    sealed = cloud_launchers.seal([launcher])
    async with get_session() as s:
        s.add(ConsoleSecretRow(name=SECRET, value_enc=sealed, generation=1,
                               verified_at=utc_naive_now()))
    keys(monkeypatch, KEY_1)
    assert await script.run(True, sessions) == 0
    async with get_session() as s:
        assert (await s.get(ConsoleSecretRow, SECRET)).value_enc == sealed
    assert await cloud_launchers.load() == [launcher]
