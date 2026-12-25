"""Секрет маскируется до кодирования в JSON, и граница LLM готовый JSON не портит.

Все значения придуманы и собраны из частей, чтобы секрет-скан не принял их за настоящие.
"""
from __future__ import annotations

import json
from datetime import datetime

import pytest
from brain_triage import triage_calls
from brain_triage.prompts import build_batch_prompt, build_single_prompt
from vera_shared.db.models import EventRow
from vera_shared.graph import rel_extract
from vera_shared.graph.rel_extract_schema import rel_extract_messages
from vera_shared.llm.redact_boundary import redact_messages
from vera_shared.llm.untrusted_block import untrusted_json_message
from vera_shared.redact_view import MASK, redact_view

C = "CANARY"
# По одному примеру на каждый шаблон redact_view и redact_passwords.
SECRETS = {
    "github": "gh" + "p_" + C * 4,
    "github_pat": "github" + "_pat_" + C * 4,
    "slack": "xo" + "xb-" + C + "-1234567890",
    "slack_app": "xa" + "pp-" + C + "-1234567890",
    "sk": "s" + "k-" + C * 4,
    "gitlab": "gl" + "pat-" + C * 4,
    "stripe": "s" + "k_live_" + C * 4,
    "google": "AI" + "za" + C * 5 + "abcde",
    "aws": "AK" + "IA" + C + "0" * 10,
    "jwt": "ey" + "J" + C + ".ey" + "J" + C + ".sig" + C,
    "telegram": "12345678" + ":A" + "A" + C * 6,
    "pem": "-----BEGIN " + "RSA PRIVATE KEY-----\n" + C + "BODY\n-----END " + "RSA PRIVATE KEY-----",
    "label": "api_key: " + C + "-1",
    "label_gap": "token for prod: " + C + "-1",
    "authorization": "Authorization: Basic " + C + "1234",
    "bearer": "Bearer " + C * 4,
    "env": "DB_PASSWORD=" + C + "-1",
    "env_token": "BOT_TOKEN=" + C + "-1",
    "url_param": "https://x.test/cb?sig=" + C + "1&lang=ru",
    "url_key": "https://x.test/cb?key=" + C * 4,
    "oauth_code": "https://x.test/auth?state=s1&code=" + C + "1",
    "userinfo": "ftp://user:" + C + "pw@h.test/p",
    "password": "пароль: " + C + "p9!",
    "password_quoted": 'пароль "' + C + ' phrase with spaces"',
    "password_space": "пароль " + C + "p9!",
    "password_suffix": C + "p9! это пароль",
}
WRAPS = {
    "newline": "до\n{}\nпосле",
    "crlf": "до\r\n{}\r\nпосле",
    "tab": "до\t{}\tпосле",
    "quotes": 'до "{}" после',
    "backslash": "до \\ {} \\ после",
    "backslash_close": "до\\{}\\после",
}
# Такое соседство не ловят сами правила маскирования, и на обычном тексте тоже. Здесь они не меняются.
NOT_A_SECRET_FOR_THE_MASKS = {("password_suffix", "quotes"), ("password_suffix", "backslash_close"),
                              ("url_key", "backslash_close")}


def _row(ident: int, text: str) -> EventRow:
    return EventRow(id=ident, source="gmail", account="box", content_text=text,
                    occurred_at=datetime(2026, 12, 1, 9), metadata_={})


def _data(messages: list[dict[str, str]]) -> dict:
    """Данные блока из того, что уходит Брокеру: после границы."""
    return json.loads(redact_messages(messages)[1]["content"].split("\n")[1])


@pytest.mark.parametrize("wrap", WRAPS)
@pytest.mark.parametrize("kind", SECRETS)
def test_secret_is_masked_as_in_plain_text_on_every_path(kind, wrap):
    text = WRAPS[wrap].format(SECRETS[kind])
    masked = redact_view(text)
    if (kind, wrap) not in NOT_A_SECRET_FOR_THE_MASKS:
        assert C not in masked and MASK in masked
    assert _data(build_single_prompt(_row(1, text)))["content"] == masked
    batch = _data(build_batch_prompt([_row(1, text), _row(2, "обычное"), _row(3, text)]))
    assert [e["content"] for e in batch["events"]] == [masked, "обычное", masked]
    assert _data(rel_extract_messages(text)[0]) == {"text": masked}


@pytest.mark.parametrize("text", [
    f'"password: {C}p9!"', f"пароль: {C}p9!\nдальше обычный текст",
    f'"Authorization: Bearer {C * 4}"', f'{{"token": "{C}-1"}}', f"password: {C}p9!\\\tещё",
])
def test_boundary_leaves_encoded_json_whole(text):
    sent = redact_messages([untrusted_json_message("EVENT", {"content": text})])[0]["content"]
    assert json.loads(sent.split("\n")[1]) == {"content": redact_view(text)}
    assert redact_messages([{"role": "user", "content": sent}])[0]["content"] == sent


def test_other_messages_are_still_masked_at_the_boundary():
    secret = SECRETS["github"]
    system, user = build_single_prompt(_row(1, "x"))
    out = redact_messages([{**system, "content": f"{system['content']}\n{secret}"}, user])
    assert C not in out[0]["content"] and out[1] == user


@pytest.mark.asyncio
async def test_what_the_calls_send_has_no_secret_after_a_line_break(monkeypatch):
    text = "\n".join(SECRETS.values())
    sent = []

    async def model(*, messages, redact_input=True, **_):
        sent.append(redact_messages(messages) if redact_input else messages)
        return "{}", {}

    async def capability():
        return "chat:fast"

    monkeypatch.setattr(triage_calls, "chat_async", model)
    monkeypatch.setattr(triage_calls, "resolve_triage_capability", capability)
    monkeypatch.setattr(rel_extract, "chat_async", model)
    await triage_calls.triage_one(_row(1, text))
    with pytest.raises(ValueError, match="results"):
        await triage_calls.triage_group_batch([_row(1, text), _row(2, text)])
    await rel_extract.extract_and_store(1, text)
    assert len(sent) == 3 and C not in json.dumps(sent, ensure_ascii=False)
