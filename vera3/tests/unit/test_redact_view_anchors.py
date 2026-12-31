"""Быстрый проход redact_view выдаёт ровно то же, что полный прогон всех шаблонов."""
from __future__ import annotations

import random
import re
import sys

from vera_shared import redact_view as module
from vera_shared.redact_passwords import redact_passwords
from vera_shared.redact_view import MASK, redact_view

LETTERS = "abcdefghiklmnoprstuwxyzпарольтокенсекрет"
VALUES = ["CANARY" * 5, "Qx9" * 12, "a1b2c3", "null", "1200", "слово", "AA" + "x1" * 16, "AIza" + "B" * 35,
          "gh" + "p_" + "C4" * 12, "sk" + "-" + "d5" * 10, "xo" + "xb-" + "1234567890", "AK" + "IA" + "Z" * 16,
          "ey" + "Jabcdef.ey" + "Jabcdef.sig123", "glp" + "at-" + "e6" * 12, "sk" + "_live_" + "f7" * 10]
LABELS = ["token", "TOKEN", "Secret", "password", "passwd", "pwd", "пароль", "Токены", "секрет", "api_key", "API-KEY",
          "api keys", "Authorization", "bearer", "DB_PASSWORD", "MAX_TOKEN", "X_SECRET_KEY", "aws_secret_access_key",
          "tokens", "ſecret", "toKen", "apı_key", "aPİ_key", "authorİzation", "это пароль", "is my password", "input"]
PARAMS = ["access_token", "key", "sig", "signature", "code", "state", "session", "sessionId", "session-id", "auth",
          "client_secret", "X-Amz-Credential", "x-amz-security-token", "id", "pwd", "KEY", "refresh-token"]
GLUE = [" ", ": ", "=", " = ", "\n", ", ", "; ", " для входа: ", '"', "'", "?", "&", "#", "://", "@", ":", "/", ""]
WHOLE = ["https://user:hunter22@host.test/p", "https://x.test/cb?", "-----BEGIN " + "RSA PRIVATE KEY-----\nabcd\n",
         "-----END " + "RSA PRIVATE KEY-----", "12345678:", "postgres://a:", "@db", "готово, проверил сборку", "PR #1558"]


def full(text: str) -> str:
    """Все шаблоны подряд, как до опорных слов."""
    if not text:
        return text
    out = module.hide_pem(redact_passwords(text, MASK))
    out = module._TG.sub(MASK, module._KEYS.sub(MASK, out))
    for rx in (module._AUTH, module._BEARER, module._ENV, module._ENV_TOKEN, module._LABEL):
        out = rx.sub(rf"\g<1>{MASK}", out)
    for rx in (module._LABEL_GAP, module._LABEL_PLURAL):
        out = rx.sub(module._mask_value, out)
    for rx in (module._PARAM, module._KEY_PARAM):
        out = rx.sub(rf"\g<1>{MASK}", out)
    return module._USERINFO.sub(rf"\g<1>{MASK}", module._CHUNK.sub(module._mask_code, out))


def test_same_result_as_every_pattern_on_generated_texts():
    rng = random.Random(20261231)
    parts = [*VALUES, *LABELS, *PARAMS, *WHOLE]
    masked = 0
    for _ in range(40_000):
        text = "".join(rng.choice(parts) + rng.choice(GLUE) for _ in range(rng.randint(1, 6)))
        expected = full(text)
        assert redact_view(text) == expected, ascii(text)
        masked += expected != text
    assert masked > 5_000  # выборка действительно задевает шаблоны


def test_every_label_and_parameter_alone_is_still_found():
    for name in (*LABELS, *PARAMS):
        for value in VALUES:
            for text in (f"{name}: {value}", f"{name}={value}", f"{name} {value}", f"{value} {name}",
                         f"https://x.test/cb?{name}={value}&state=1", f"#{name}={value}"):
                assert redact_view(text) == full(text), ascii(text)


def test_fold_covers_every_character_the_patterns_treat_as_the_same_letter():
    everything = "".join(chr(i) for i in range(sys.maxunicode + 1) if not 0xD800 <= i <= 0xDFFF)
    for letter in sorted(set(LETTERS)):
        for same in re.findall(f"(?i){letter}", everything):
            assert module._fold(same) == letter, (letter, hex(ord(same)))
