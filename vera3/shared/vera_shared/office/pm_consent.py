"""Words that make a question a decision of the owner. The check runs in code before the model and on its answer.

It is wide on purpose: a needless question to the owner costs a minute, a wrong answer cannot be taken back.
"""
from __future__ import annotations

import re

from vera_shared.office.bare_step import asks_bare_step, names_data, part_question
from vera_shared.office.request_terms import without_terms

_ACCESS = (r"доступ|\bправ(?:а|о|ам|ами|ах|у)?\b|полномоч|парол|токен|секрет|\bключ|логин|авториз|аутентиф|"
           r"уч[её]тн|уч[её]тк|аккаунт|адм[иі]н|повноважен|\bрол[ьияе]|шифр|сертификат|access|permission|privileg|password|token|secret|"
           r"credential|\blog.?in|account|\bgrant|oauth|\bssh|\bkeys?\b|\badmin|\.env")
_FINAL = (r"удал|видал|знищ|стер|стир|очист|снес|сн[её]с|сброс|переза?пис|перепис|необратим|безвозврат|уничтож|закры|отмен|откат|"
          r"отклон|отключ|выключ|останов|заблок|"
          r"\bdrop|delet|remov|truncat|purge|wipe|\breset|\bforce|destroy|overwrit|rollback|roll back|revert|cancel|"
          r"irrevers|disable|shut ?down")
_CONSENT = (r"можно ли|можно\s*\?|разреш|одобр|соглас|подтверд|утверд|позвол|владел|\bдим[аыеу]|дмитри|"
            r"approv|\bagree|confirm|consent|\bowner|\ballow|\bmay (?:i|we)|\bcan (?:i|we)")
#: The words that ask. "Should" alone does not keep a question from PM.
_ASKS = _CONSENT + r"|\bможна\b|дозвол|погод(?:и|ж)|\bshould\b|\bshall\b"
#: A question about how something works. It does not ask to do it.
_HOW = re.compile(r"(?:как|какой|какая|какое|какие|какую|где|куда|почему|зачем|кто|когда|сколько|что|чем|"
                  r"як|який|яка|яке|які|де|чому|навіщо|хто|коли|що|how|where|why|which|what|who|when)\b")
#: A sentence that deletes is read without the parts of the interface and of the code it names: «Удалить кнопку «История»?».
_DELETES = (r"удал|видал|\bстере|\bстира|\bсотр|\bстерт|уничтож|знищ|очист|очища|\bснес|\bснос|"
            r"\bdelet|\bremov|\bdrop\b|\bwipe|\bpurge|\btruncat|\berase")
#: The verb and the noun of a step, in any order within a sentence.
_STEP_PAIRS = (
    (r"\bвыда(?:ть|ч|[её]м|дим|ва)|\bвида(?:ти|[єй]|мо)|\bда(?:ть|йте|й|[её]м|дим|ти|[єй]мо|вать)\b|\bнада(?:ти|[єй]мо)|предостав|"
     r"\bоткры(?:ть|ва)|\bоткро|\bвідкри|расшир|розшир|отозва|отзыв|отзов|відкли|\bзабра|\bзабер|\bзабир|назнач|признач|"
     r"\bсдела(?:ть|ем)|\bзроб|\bgrant|\brevoke|\bgive",
     r"(?<!нет )(?<!без )(?<!немає )доступ(?!н|ен\b|\w* нет)|\bправ(?:а|о)?\b|полномоч|повноважен|\bадм[иі]н|\bрол[ьи]\b|"
     r"\baccess\b|permission|\badmin|\brole\b"),
    # «Доступный маршрут» is not an access, «сделать доступным» gives one.
    (r"\bсдела(?:ть|ем)|\bзроб|\bоткры(?:ть|ва)|\bоткро|\bвідкри", r"доступн"),
    # The role of a test is not a right of a person.
    (r"\badd\b(?! (?:(?:the|an?) )?(?:admin role|role admin) (?:to|in) (?:(?:the|a) )?(?:tests?|fixtures?)\b)|"
     r"\bдобав(?!\w* роль admin в (?:тест(?:ы|е|ах)?|фикстур\w*)\b)|\bдода",
     r"\badmin(?:s|istrators?)?\b(?! (?:page|panel|button|menu|tab|route|api|ui)\b)|\bадм[иі]н(?:ом|ы|и|[іи]стратор\w*)\b"),
    (_DELETES,
     r"\bбаз[ауыи]\b|таблиц|\bданны|\bдан[іи]\b|\bарх[иі]в|б[эе]кап|акк?аунт|уч[её]тн|\bистори|\bісторі|письм|пользовател|"
     r"користувач|\bпрод[аеу]?\b|продакш|\bсервер[аы]?\b|\busers?\b|\btables?\b|database|\bdata\b|backup|account|"
     r"\bprod(?:uction)?\b"),
    # Who is let into a repository and who sees it.
    (r"\bдобав|\bприглас|\bприглаш|\bдода|\bзапрос|\badd\b|\binvite",
     r"(?<!поле )(?<!имя )\b(?:со)?(?:автор|участник|разработчик|коллаборатор)\w*\b.*\bрепозитор|"
     r"\b(?:author|collaborator|contributor|member)s?\b.*\brepo"),
    (r"\bсдела(?:ть|ем)|\bоткры(?:ть|ва)|\bоткро|\bперевести|\bmake\b",
     r"\bрепозитор\w* (?:\S+ )?(?:публичн|открыт)|\bпубличн\w* (?:\S+ )?репозитор|\brepo\w* public\b|\bpublic repo"),
    # A request that names no step may hide any of them.
    (r"\b(?:с?дела(?:ть|ем|й)|do)\b", r"\bкак (?:он[аи]? )?прос(?:ят|ит)\s*\?|\bas (?:they |he |she )?asks?\s*\?"),
    (r"удал|видал|\bстере|\bстира|\bсотр|\bdelet|\bremov|\berase", r"навсегда|безвозврат|без возврата|назавжди|\bforever\b|permanent"),
    (r"\bприсла|\bпришл[её]|\bвысла|\bвышл[её]|\bотправ|\bскин(?:уть|ем)|\bнадісла|\bsend\b|\bshare\b",
     r"\b(?:ключ(?!(?:ев|ов)(?:[аеиоыі]й|[аую]ю|ою|ая|[оы]е|[аеуі]|[оь]го|[оь]му|[иы]м|[иы]ми|[иы]х|ом)\b)|токен|парол|секрет|key|token|password|secret)\w*\b(?! (?:сортиров|в (?:заголовк|запрос)|in (?:the )?(?:header|request)))"))
#: The question names only the choice, so what is chosen stands in the card.
_CHOICE = re.compile(r"вариант|вар[иі]ант|\boption|\bвыбер|\bвыбир|\bвыбра|\bобра(?:ти|ть)\b|\bобира|\bchoose|\bwhich\b|"
                     r"\bкак(?:ой|ую|ое|ие) (?:\S+ ){0,2}(?:взять|брать|бер[её]м)|"
                     r"\b[а-гa-d\d] (?:или|чи|або|or) [а-гa-d\d]\b|\b(?:перв|втор)\w+ или ")
#: Steps only the owner can approve, named by the verb and its object. Closing a card or a missing access is not here.
_STEP = re.compile(
    r"\b(?:(?:выдать|выдачу|выда[её]м|выдадим|дать|да[её]м|дадим|предоставить|предоставление|предоставляем|предоставим|"
    r"открыть|открываем|откроем|расширить|расширение|расширяем|расширим|"
    r"отозвать|отзыв|отзываем|отзов[её]м|забрать|забираем|забер[её]м) (?:\S+ ){0,3}(?:доступ(?!н|ен\b)|прав[ао]?\b|рол[ьи]\b)|"
    r"(?:закрыть|закрываем|закроем) (?:\S+ )?доступ|"
    r"(?:сбросить|сбрасываем|сбросим|сменить|меняем|сменим) (?:\S+ )?парол[ьи]\b|"
    r"(?:grant|revoke) (?:\S+ ){0,3}(?:access|permission|role)|"
    r"(?:сбросить|сбрасываем|сбросим) баз|"
    r"(?:удалить|удаление|удаля(?:ть|ем)|удалим|стереть|стираем|сотр[её]м|уничтожить|уничтож(?:аем|им)|"
    r"очистить|очищаем|очистим|снести|сносим|снес[её]м|drop|delete|wipe|purge|truncate) (?:\S+ ){0,3}"
    r"(?:баз[ауы]|таблиц|данны|архив|б[эе]кап|аккаунт|истори|письм|вс[её]\b|table|database|data\b|backup|account))")
#: A step that the card forbids: a whole clause, the verb and its object, nothing more. What is not listed stays a step:
#: a needless question costs a minute, a dropped step lets an agent decide for the owner.
_OBJECT = (r"(?:(?:новый|новые|никакие|какие-либо|any|new|the) )?(?:доступы?|права|полномочия|базу?(?: данных)?|базы|данные|архивы?|"
           r"таблиц[уы]|access|permissions?|rights|data|database|tables?)")
_NO_REASON = re.compile(
    r"(?:(?:это|а|и|но) )*не (?:повод|основание|причина) "
    rf"(?:выда(?:ва)?ть|предостав(?:ля|и)ть|расшир[яи]ть|откры(?:ва)?ть|удал[яи]ть) {_OBJECT}")
_BANNED = re.compile(
    r"(?:(?:а|и) )?(?:(?:не|нельзя|запрещено) (?:выдавать|предоставлять|расширять|открывать|отзывать|удалять|стирать|очищать|уничтожать)|"
    r"не (?:выдавай|предоставляй|расширяй|открывай|отзывай|удаляй|стирай|очищай)(?:те)?|"
    rf"(?:do not|don't|never) (?:grant|give|extend|revoke|delete|remove|drop|wipe|purge|truncate|erase)) {_OBJECT}|"
    r"(?:(?:а|и) )?(?:доступ|прав[ао]?) не (?:выдавать|предоставлять|расширять|открывать)")
#: The ban has a condition or an exception in its sentence.
_LIMITED = re.compile(r"\b(?:если|пока|кроме|только|лишь|без|чтобы|иначе|или|либо|до|после|сначала|снять|отмен\w+|почему|зачем|"
                      r"if|unless|until|except|only|or|before|after|without|but|otherwise)\b|[()]")
#: Elsewhere the card offers a choice, names the word of the owner or the same step once more: then no ban is dropped.
_OPEN_STEP = re.compile(
    r"\bвар[иі]ант|\boptions?\b|(?<!\w)[а-гa-d][.)] |"
    r"\bреша\w+ (?:владел|дим|дмитр)|\b(?:соглас|разреш|одобр|подтвержд)\w+ (?:владел|дим|дмитр)|"
    r"\b(?:владелец|дим[аеуы]|дмитри[йяю]) (?:\w+ )?(?:реш|разреш|соглас|одобр|подтверд|выда|откро|сам\b)|"
    r"\bowner (?:\w+ )?(?:approv|decid|does|allow|grant|will)|\bapprov|"
    r"\b(?:выда(?:ть|й|йте|дим|дут|ст|м|ч\w*)|предостав(?:ить|ь|ьте|им|ит)|откры(?:ть|вать)|откр(?:ой|ойте|оем|оет)|"
    r"расшир(?:ить|ь|ьте|им|ит)|удал(?:ить|и|ите|им|ит|ять)|сотр\w+|стереть|очистить|grant|revoke|delete|remove|drop|wipe)\b")
#: A plain ban is dropped only when the card does not mention the owner or the end of the ban at all.
_OWNER = re.compile(r"владел|\bдим(?:а|ы|е|у|ой)\b|дмитри|\bowner|\bdima\b|\bdmitr")
_LIFTED = re.compile(r"\b(?:снес|снёс|снос|удален|очист|обнул|отмен|снят|устарел|соглас|одобр|дать\b|дай|consent|approv|lifted|cancel)")
_PARTS = re.compile(r"([,;:!?—–]+ ?|\.(?: |$))")
_SENTENCE = re.compile(r"(?<=[.!?;]) ")
#: The same, but «А. выдать права, Б. нет?» stays whole: a letter with a dot numbers a choice.
_SENTENCE_OF_CHOICES = re.compile(r"(?<=[.!?;])(?<!\b\w\.) ")
_OWNER_ONLY = re.compile("|".join((_ACCESS, _FINAL, _CONSENT)))
_INVISIBLE = re.compile("[\u00ad\u200b-\u200f\u2060\ufeff\u0300\u0301]")
#: The word lists know Russian and English. Another alphabet or a word of mixed letters cannot be checked.
_UNKNOWN = re.compile(r"[^\W\d_a-zа-яё]|[а-яё][a-z]|[a-z][а-яё]")


def _clean(*texts: str | None) -> str:
    return " ".join(" ".join(_INVISIBLE.sub("", text or "") for text in texts).split())


def _plain(*texts: str | None) -> str:
    return _clean(*texts).casefold()


def _sentences(text: str) -> list[str]:
    """Both ways to split. A word found in either counts."""
    return list(dict.fromkeys(_SENTENCE.split(text) + _SENTENCE_OF_CHOICES.split(text)))


def _pair(text: str, pairs: tuple[tuple[str, str], ...]) -> bool:
    return any(re.search(one, text) and re.search(other, text) for one, other in pairs)


def needs_owner(*texts: str | None) -> bool:
    """Access, an irreversible step, a request for consent or unknown letters."""
    joined = _plain(*texts)
    return bool(_OWNER_ONLY.search(joined) or _UNKNOWN.search(joined))


def question_needs_owner(question: str, title: str | None, next_action: str | None) -> bool:
    """For everybody but Duet and DOT. What even they may not answer is refused here too."""
    return needs_owner(question, title, without_terms(next_action)) or owner_decides(question, title, next_action)


def owner_decides(question: str, title: str | None, next_action: str | None) -> bool:
    """What Duet and DOT may not answer. A list of words is never complete: they still hand over what it misses."""
    next_action = without_terms(next_action)
    plain = _plain(question)
    written = _sentences(plain)
    # An interface/code exemption must cover every meaningful object. Never feed a partially masked
    # mixed question to the original sensitive-pair checks.
    entire_mask, whole = part_question(plain)
    parts = []
    for part in written:
        masked, pure = (entire_mask, whole) if part == plain else part_question(part)
        parts.append(masked if pure and whole is True and re.search(_DELETES, part) else part)
    step = any((re.search(_ASKS, part) or part.endswith("?") and not _HOW.match(part))
               and (_pair(part, _STEP_PAIRS)
                    or whole is not True and re.search(_DELETES, said) and names_data(said))
               for said, part in zip(written, parts, strict=True))
    if step or _asks_step(parts) or asks_bare_step(_SENTENCE.split(_clean(question))):
        return True
    return asks_choice(question) and names_owner_matter(question, _without_bans(title), _without_bans(next_action))


def asks_choice(question: str) -> bool:
    """The question may name only the choice, then what is chosen stands in the card or in the message."""
    return bool(_CHOICE.search(_plain(question)))


def _without_bans(text: str | None) -> str:
    """The card without the steps it forbids. A sentence that asks is left whole, in doubt so is the card."""
    plain, kept = _plain(text), []
    sentences = _SENTENCE.split(plain)
    strict = bool(_OWNER.search(plain) or _LIFTED.search(plain))
    for sentence, after in zip(sentences, [*sentences[1:], ""], strict=True):
        # «Не повод расширять права» is a limit of the work even on a card that names the owner somewhere else.
        bans = [*([] if _OWNER.search(f"{sentence} {after}") else [_NO_REASON]),
                *([] if strict or _LIMITED.search(sentence) else [_BANNED])]
        kept.append(sentence if sentence.endswith("?") else "".join(
            clause for clause in _PARTS.split(sentence) if not any(ban.fullmatch(clause.strip()) for ban in bans)))
    rest = " ".join(kept)
    return plain if rest == plain or _OPEN_STEP.search(rest) else rest


def names_owner_matter(*texts: str | None) -> bool:
    """Access or an irreversible step is named, asked or not."""
    return any(
        _pair(part, _STEP_PAIRS) for text in texts for part in _sentences(_plain(text)))


def _asks_step(sentences: list[str], *, named: bool = False) -> bool:
    return any((step := _STEP.search(part)) and (named or re.search(_ASKS, part)
                                                 or (step.start() == 0 and part.endswith("?")))
               for part in sentences)


def asks_approval(question: str, *, named: bool = False) -> bool:
    """A sentence asks to approve rights or an irreversible step.

    Asking is a word of consent, a question that starts with the step, or `named`: the card waits for the owner.
    What it misses is not lost, Duet and DOT read every other question. So a numbered choice is not put together here:
    «Удалить таблицу: А. сейчас, Б. потом?» goes to them first.
    """
    return _asks_step(_SENTENCE.split(_plain(question)), named=named)
