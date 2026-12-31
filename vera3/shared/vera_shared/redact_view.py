"""Редакция выдачи: маскируется только значение секрета, остальной текст цел.

Отличие от `redact.py` (комната агентов, агрессивно, с потерей слов): здесь
высокая точность. Не трогаются hex 32/40/64, UUID, длинные числа, base64 без
метки (включая data: URI) и обычные URL с идентификаторами. Все шаблоны
линейны: якорь в начале прогона символов (lookbehind) и ограниченные классы.
"""
from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from typing import Any

from vera_shared.redact_passwords import redact_passwords

MASK = "[скрыто]"

_B = r"(?<![A-Za-z0-9_-])"
_KEYS = re.compile(
    rf"{_B}(?:gh[pousr]_[A-Za-z0-9]{{20,}}|github_pat_[A-Za-z0-9_]{{20,}}"
    rf"|xox[abprs]-[A-Za-z0-9-]{{10,}}|xapp-[A-Za-z0-9-]{{10,}}|sk-[A-Za-z0-9_-]{{16,}}"
    rf"|glpat-[A-Za-z0-9_-]{{20,}}|[sr]k_(?:live|test)_[A-Za-z0-9]{{16,}}"
    rf"|AIza[0-9A-Za-z_-]{{35}}"
    rf"|(?:AKIA|ASIA)[0-9A-Z]{{16}}(?![A-Za-z0-9])"
    rf"|eyJ[A-Za-z0-9_-]{{5,}}\.eyJ[A-Za-z0-9_-]{{5,}}\.[A-Za-z0-9_-]{{5,}})")
# Бот-токен Telegram: допустим префикс `bot` в URL, поэтому якорь только по цифрам.
_TG = re.compile(r"(?<![0-9])[0-9]{6,12}:AA[A-Za-z0-9_-]{30,}")
# NL: настоящий перевод строки или литерал "\n" (JSON). Без END (обрезанный превью)
# маскируются только заголовки и строки чисто из base64: проза после не съедается.
_NL = r"(?:\r?\n|\\n)"
_PEM = re.compile(
    r"-----BEGIN [A-Z ]{0,20}PRIVATE KEY-----[ \t]*" + _NL + r"?"
    r"(?:[A-Za-z][A-Za-z0-9-]{0,30}:[^\r\n\\]{0,200}" + _NL + r"){0,6}"
    + _NL + r"?"
    r"(?:[A-Za-z0-9+/=]+[ \t]*(?:" + _NL + r"|$))*"
    r"(?:-----END [A-Z ]{0,20}PRIVATE KEY-----)?")
_LABELS = r"token|secret|password|passwd|пароль|токен|секрет|api[_-]?key"
_VALUE_END = r"(?![^\s\"',;&])"
_LABEL = re.compile(
    rf"(?i)((?<![^\W_])(?<!(?-i:[A-Z0-9]_))(?:{_LABELS})[\"']?\s*[:=]\s*[\"']?)"
    r"(?!(?:null|none|true|false)(?![\w]))[^\s\"',;&]{4,}")
# Счётчик расхода («input=1200») внутри закрытого списка остаётся виден, остальное скрыто.
_COUNTER = re.compile(
    r"(?i)(?<!\S)((?:(?:input|output|prompt|completion|reasoning|total|cached?|read|write"
    r"|вход|выход|всего|кэш)[_-]?){1,4}(?:tokens?)?=[0-9]{1,12}(?:\.[0-9]{1,3})?[kmкм%]?\.?)(?=[,;]?(?:\s|$))")
_COUNTED = re.compile(r"(?i)token|токен")
_REST = re.compile(r"[^\s,;](?:.*[^\s,;])?")
# С лишними словами между меткой и «:» («token limit: 4096») фраза часто обычная
# речь: числа, URL и короткие строчные слова не маскируются.
_LABEL_GAP = re.compile(
    rf"(?i)((?<![^\W_])(?:{_LABELS})(?:[ \t]+[\w.@-]{{1,40}}){{1,3}}[\"']?\s*[:=]\s*[\"']?)"
    rf"(?!(?:null|none|true|false){_VALUE_END}|[0-9]+{_VALUE_END}|https?://"
    rf"|(?-i:[a-zа-яё]{{1,6}}){_VALUE_END})[^\s\"',;&]{{4,}}")
# Метки во множественном числе чаще проза, поэтому значением считается только слово с цифрой
# или знаком; числа, даты, URL и адреса почты остаются. Список значений закрывается целиком.
_PLURALS = (r"passwords|passwds|tokens|secrets|api[ _-]?keys"
            r"|парол(?:и|ей|ям|ями|ях)|(?:токен|секрет)(?:ы|ов|ам|ами|ах)")
_PLURAL_VALUE = (
    rf"(?!https?://|[0-9][0-9.,:/-]*[a-zа-яё%]{{0,4}}{_VALUE_END}|[\w.+-]+@[\w-]+\.)"
    r"""(?=[^\s"',;&]{0,499}[0-9!@#$%^*+=_])[^\s"',;&]{4,}""")
_LABEL_PLURAL = re.compile(
    rf"(?i)((?<![^\W_])(?:{_PLURALS})(?:[ \t]+[\w.@()/-]{{1,40}}){{0,5}}[\"']?[ \t]*[:=]\s*[\"']?)"
    rf"{_PLURAL_VALUE}(?:[,;]?[ \t]+(?:(?:и|and)[ \t]+)?{_PLURAL_VALUE}){{0,9}}")
_AUTH = re.compile(
    r"(?i)((?<![^\W_])authorization[\"']?\s*[:=]\s*[\"']?(?:(?:bearer|basic|token)[ \t]+)?)"
    r"[^\s\"',;]{4,}")
_BEARER = re.compile(r"(?i)(\bbearer[ \t]+)[A-Za-z0-9._~+/=-]{16,}")
_ENV_TAIL = r"""[\"']?[ \t]*[:=][ \t]*[\"']?)"""
_ENV_VALUE = r"""[^\s\"',;&]{4,}"""
_ENV_PREFIX = r"(?:[A-Z][A-Z0-9]*_)*"
# Числовое значение *_TOKEN (`MAX_TOKEN=4096`) - лимит, не секрет; числовой пароль
# или ключ (`DB_PASSWORD=12345678`) маскируется всегда.
_ENV = re.compile(
    rf"((?<![A-Za-z0-9_])(?:{_ENV_PREFIX}(?:SECRET(?:_KEY)?|PASSWORD|PASSWD|API_KEY)"
    rf"|aws_secret_access_key|passwd){_ENV_TAIL}{_ENV_VALUE}")
_ENV_TOKEN = re.compile(
    rf"((?<![A-Za-z0-9_]){_ENV_PREFIX}TOKEN{_ENV_TAIL}"
    rf"(?![0-9]+(?![^\s\"',;&])){_ENV_VALUE}")
_NAMES = (r"access[-_]?token|refresh[-_]?token|id[-_]?token|token|api[-_]?key|sig|signature"
          r"|secret|password|pwd|auth|client[-_]?secret|session|session[-_]?id"
          r"|x-amz-(?:signature|credential|security-token)")
_PARAM = re.compile(rf"(?i)((?<=[?&#;])(?:{_NAMES})=)[^&#\s\"'<>]+")
# `key=` в URL — и просто id страницы (`?key=page2`); маскируется лишь похожее на ключ.
_KEY_PARAM = re.compile(
    r"(?i)((?<=[?&#;])key=)(?:AIza[0-9A-Za-z_-]{35}|[A-Za-z0-9_-]{20,})(?=[&#\s\"'<>]|$)")
_CHUNK = re.compile(r"[?#][^\s\"'<>]+")
_CODE = re.compile(r"(?i)((?<=[?&#;])code=)[^&#\s\"'<>]+")
_OAUTH_CTX = re.compile(r"(?i)(?:^|[?&])(?:state|redirect_uri)=")
_USERINFO = re.compile(
    r"((?<![A-Za-z0-9+.-])[A-Za-z][A-Za-z0-9+.-]{0,20}://[^\s:/@]{0,200}:)[^\s/@]+(?=@)")

# Ключ секретный, если после нормализации (camelCase -> snake, `-` -> `_`, нижний
# регистр) равен имени или кончается на `_<имя>` (граница сегмента): `x-api-key`,
# `accessToken`, `Set-Cookie` да; `token_count`, `max_tokens`, `secret_santa` нет.
_SECRET_NAMES = ("secret", "client_secret", "token", "access_token", "refresh_token",
                 "id_token", "api_key", "x_api_key", "apikey", "password", "passwd",
                 "private_key", "authorization", "cookie", "credentials")
_SECRET_SUFFIXES = tuple("_" + n for n in _SECRET_NAMES)
# Курсоры пагинации не секрет, хотя кончаются на `_token`.
_PAGING_KEYS = frozenset({"page_token", "next_page_token", "prev_page_token",
                          "continuation_token", "cursor"})
_CAMEL = re.compile(r"(?<=[a-z0-9])(?=[A-Z])")


def _is_secret_key(key: object) -> bool:
    if not isinstance(key, str):
        return False
    norm = _CAMEL.sub("_", key).lower().replace("-", "_")
    if norm in _PAGING_KEYS:
        return False
    return norm in _SECRET_NAMES or norm.endswith(_SECRET_SUFFIXES)


def _mask_code(m: re.Match[str]) -> str:
    chunk = m.group(0)
    if chunk[0] == "#" or _OAUTH_CTX.search(chunk):
        return _CODE.sub(rf"\g<1>{MASK}", chunk)
    return chunk


def _mask_value(m: re.Match[str]) -> str:
    label, value = m.group(1), m.group(0)[len(m.group(1)):]
    if not _COUNTED.search(label):
        return label + MASK
    parts = _COUNTER.split(value)
    return label + "".join(part if i % 2 else _REST.sub(MASK, part) for i, part in enumerate(parts))


def hide_pem(text: str) -> str:
    """Только ключи PEM: их узнают по переносам строк, поэтому закрывают до схлопывания."""
    return _PEM.sub(MASK, text)


# Опорные слова: без них шаблон совпасть не может, а поиск подстроки в десятки раз дешевле шаблона.
# Новую ветку шаблона добавлять вместе с её словом: `test_redact_view_anchors` сверяет выдачу с полным проходом.
_KEY_WORDS = ("ghp_", "gho_", "ghu_", "ghs_", "ghr_", "github_pat_", "xox", "xapp-", "sk-", "glpat-",
              "k_live_", "k_test_", "AIza", "AKIA", "ASIA", "eyJ")
_PASSWORD_WORDS = ("passw", "pwd", "парол")
_LABEL_WORDS = ("token", "secret", "passw", "парол", "токен", "секрет", "api")
_PARAM_WORDS = ("token=", "key=", "sig=", "signature=", "secret=", "password=", "pwd=", "auth=",
                "session=", "session_id=", "session-id=", "sessionid=", "credential=")


def _fold(text: str) -> str:
    """Регистр снят так же, как его не различает `(?i)`: турецкие «İ» и «ı» тоже «i»."""
    return text.casefold().replace("\u0307", "").replace("ı", "i")


def _has(text: str, words: tuple[str, ...]) -> bool:
    for word in words:  # noqa: SIM110 - генератор в any() вдвое дороже, а строк десятки тысяч
        if word in text:
            return True
    return False


def redact_view(text: str) -> str:
    if not text:
        return text
    # Маска опорных слов не содержит и новых не создаёт, поэтому исходного текста достаточно.
    low, out, labelled = _fold(text), text, rf"\g<1>{MASK}"
    if _has(low, _PASSWORD_WORDS):
        out = redact_passwords(out, MASK)
    out = hide_pem(out)
    if _has(text, _KEY_WORDS):
        out = _KEYS.sub(MASK, out)
    if ":AA" in text:
        out = _TG.sub(MASK, out)
    if "authorization" in low:
        out = _AUTH.sub(labelled, out)
    if "bearer" in low:
        out = _BEARER.sub(labelled, out)
    if _has(low, _LABEL_WORDS):
        for rx in (_ENV, _ENV_TOKEN, _LABEL):
            out = rx.sub(labelled, out)
        for rx in (_LABEL_GAP, _LABEL_PLURAL):
            out = rx.sub(_mask_value, out)
    if "=" in low and _has(low, _PARAM_WORDS):
        for rx in (_PARAM, _KEY_PARAM):
            out = rx.sub(labelled, out)
    if "code=" in low:
        out = _CHUNK.sub(_mask_code, out)
    if "://" in text and "@" in text:
        out = _USERINFO.sub(labelled, out)
    return out


def _mask_leaves(obj: Any) -> Any:
    if isinstance(obj, dict):
        return {k: _mask_leaves(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_mask_leaves(v) for v in obj]
    if isinstance(obj, str | int | float) and not isinstance(obj, bool) and obj != "":
        return MASK
    return obj


def redact_tree(obj: Any) -> Any:
    if isinstance(obj, str):
        return redact_view(obj)
    if isinstance(obj, dict):
        return {k: (_mask_leaves(v) if _is_secret_key(k)
                    else redact_tree(v)) for k, v in obj.items()}
    if isinstance(obj, list | tuple):
        return [redact_tree(v) for v in obj]
    return obj


def redact_fields(obj: Mapping[str, Any], text_keys: Iterable[str] = (),
                  tree_keys: Iterable[str] = ()) -> dict[str, Any]:
    """Копия: строки в `text_keys` через redact_view, не-None в `tree_keys` через redact_tree."""
    out = dict(obj)
    for key in text_keys:
        if isinstance(out.get(key), str):
            out[key] = redact_view(out[key])
    for key in tree_keys:
        if out.get(key) is not None:
            out[key] = redact_tree(out[key])
    return out
