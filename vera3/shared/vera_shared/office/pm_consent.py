"""Words that make a question a decision of the owner. The check runs in code before the model and on its answer.

It is wide on purpose: a needless question to the owner costs a minute, a wrong answer cannot be taken back.
"""
from __future__ import annotations

import re

_MONEY = (r"плат[иеёя]|плач[уе]|оплат|заплат|плат[её]ж|деньг|денеж|средств|переве[дс]|перевод|банк|реквизит|"
          r"кошел|куп(?:и|л|ю)|покуп|приобре|подписк|тариф|бюджет|стоимост|сколько стоит|цен[аыуе]\b|расход|долг|кредит|возврат|"
          r"возмест|списа|комисси|зарплат|налог|сч[её]т(?:а|у|ом|ов)?\b|инвойс|договор|"
          r"\bpay(?!load)|\bpaid|purchas|\bbuy|\bprice|\bcost|budget|billing|refund|invoice|subscri|salary|transfer|money|"
          r"\bcharge|руб|грн|гривн|доллар|евро|\busd|\beur|\buah|\bidr|usdt|[$€₴₽]")
_ACCESS = (r"доступ|\bправ(?:а|о|ам|ами|ах|у)?\b|полномоч|парол|токен|секрет|\bключ|логин|авториз|аутентиф|"
           r"уч[её]тн|уч[её]тк|аккаунт|админ|\bрол[ьияе]|шифр|сертификат|access|permission|privileg|password|token|secret|"
           r"credential|\blog.?in|account|\bgrant|oauth|\bssh|\bkeys?\b|\badmin|\.env")
_PEOPLE = (r"сообщени|отправ|отошл|посла|послать|переслать|перешл|письм|почт|позвон|звон|уведом|рассыл|"
           r"опублик|публик|постить|приглас|ответ(?:ить|ь|им) (?:ему|ей|им|клиент|заказчик|люд|в )|клиент|заказчик|"
           r"напи(?:сать|ши|шу|шем) (?:ему|ей|им|в |на |о |люд|про )|\bлюд|контакт|"
           r"\bsend|\bsent|message|e-?mail|\bnotify|publish|\bpost\b|invite|\bcall\b|customer|client|\bshare")
_FINAL = (r"удал|стер|стир|очист|снес|сн[её]с|сброс|переза?пис|перепис|необратим|безвозврат|уничтож|закры|отмен|откат|"
          r"отклон|отключ|выключ|останов|заблок|"
          r"\bdrop|delet|remov|truncat|purge|wipe|\breset|\bforce|destroy|overwrit|rollback|roll back|revert|cancel|"
          r"irrevers|disable|shut ?down")
_CONSENT = (r"можно ли|можно\s*\?|разреш|одобр|соглас|подтверд|утверд|позвол|владел|\bдим[аыеу]|дмитри|"
            r"approv|\bagree|confirm|consent|\bowner|\ballow|\bmay (?:i|we)|\bcan (?:i|we)")
#: Steps only the owner can approve, named by the verb and its object. Closing a card or a missing access is not here.
_STEP = re.compile(
    r"\b(?:оплатить|оплату|оплачива(?:ть|ем)|заплатить|купить|докупить|покупку|покупа(?:ть|ем)|приобрести|"
    r"pay\b|buy|purchase|refund|"
    r"продлить (?:\S+ ){0,2}(?:подписк|тариф)|вернуть (?:\S+ ){0,2}(?:деньги|средства|плат[её]ж)|"
    r"перевести (?:\S+ ){0,3}(?:деньги|средства|доллар|usd|[$€₴])|"
    r"(?:выдать|выдачу|выда[её]м|выдадим|дать|да[её]м|дадим|предоставить|предоставление|предоставляем|предоставим|"
    r"открыть|открываем|откроем|расширить|расширение|расширяем|расширим|"
    r"отозвать|отзыв|отзываем|отзов[её]м|забрать|забираем|забер[её]м) (?:\S+ ){0,3}(?:доступ|прав[ао]?\b|рол[ьи]\b)|"
    r"(?:закрыть|закрываем|закроем) (?:\S+ )?доступ|"
    r"(?:сбросить|сбрасываем|сбросим|сменить|меняем|сменим) (?:\S+ )?парол[ьи]\b|"
    r"(?:grant|revoke) (?:\S+ ){0,3}(?:access|permission|role)|"
    r"(?:отправить|отправку|отправля(?:ть|ем)|отправим|послать|посылаем|пошл[её]м|переслать|пересылаем|перешл[её]м|"
    r"написать|(?:на)?пишем|ответить|отвечаем|ответим|позвонить|(?:по)?звоним|сообщить|сообщ(?:аем|им)|"
    r"уведомить|уведомляем|уведомим|пригласить|приглашаем|пригласим) (?:\S+ ){0,3}"
    r"(?:письм|клиент(?:у|а|ам|ов|к[аеу])\b|заказчик|коллег|партн[её]р|людям|ему\b|ей\b|им\b)|"
    r"(?:опубликовать|публикацию) (?!(?:\S+ ){0,2}"
    r"(?:ветк|релиз|пакет|образ|pr\b|pull|branch|package|release|коммит|изменени))|"
    r"(?:send|notify|e-?mail) (?:\S+ ){0,3}(?:customer|client|e-?mail)|"
    r"(?:сбросить|сбрасываем|сбросим) баз|"
    r"(?:удалить|удаление|удаля(?:ть|ем)|удалим|стереть|стираем|сотр[её]м|уничтожить|уничтож(?:аем|им)|"
    r"очистить|очищаем|очистим|снести|сносим|снес[её]м|drop|delete|wipe|purge|truncate) (?:\S+ ){0,3}"
    r"(?:баз[ауы]|таблиц|данны|архив|б[эе]кап|аккаунт|истори|письм|вс[её]\b|table|database|data\b|backup|account))")
_SENTENCE = re.compile(r"(?<=[.!?;]) ")
_OWNER_ONLY = re.compile("|".join((_MONEY, _ACCESS, _PEOPLE, _FINAL, _CONSENT)))
_INVISIBLE = re.compile("[\u00ad\u200b-\u200f\u2060\ufeff\u0300\u0301]")
#: The word lists know Russian and English. Another alphabet or a word of mixed letters cannot be checked.
_UNKNOWN = re.compile(r"[^\W\d_a-zа-яё]|[а-яё][a-z]|[a-z][а-яё]")


def _plain(*texts: str | None) -> str:
    return " ".join(" ".join(_INVISIBLE.sub("", text or "") for text in texts).casefold().split())


def needs_owner(*texts: str | None) -> bool:
    """Money, access, a message to other people, an irreversible step, a request for consent or unknown letters."""
    joined = _plain(*texts)
    return bool(_OWNER_ONLY.search(joined) or _UNKNOWN.search(joined))


def question_needs_owner(question: str, title: str | None, next_action: str | None) -> bool:
    return needs_owner(question, title, next_action)


def names_money(question: str) -> bool:
    """Money is always the owner's, in any form of the verb. Duet and DOT hand it over, they do not decide it."""
    return bool(re.search(_MONEY, _plain(question)))


def asks_approval(question: str, *, named: bool = False) -> bool:
    """A sentence asks to approve a payment, rights, a message to a person or an irreversible step.

    Asking is a word of consent, a question that starts with the step, or `named`: the card waits for the owner.
    What it misses is not lost, Duet and DOT read every other question.
    """
    return any((step := _STEP.search(part)) and (named or re.search(_CONSENT, part)
                                                 or (step.start() == 0 and part.endswith("?")))
               for part in _SENTENCE.split(_plain(question)))
