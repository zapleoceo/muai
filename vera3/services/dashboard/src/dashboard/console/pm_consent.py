"""Words that make a question a decision of the owner. The check runs in code before the model and on its answer.

It is wide on purpose: a needless question to the owner costs a minute, a wrong answer cannot be taken back.
"""
from __future__ import annotations

import re

_MONEY = (r"плат[иеёя]|плач[уе]|оплат|заплат|плат[её]ж|деньг|денеж|средств|переве[дс]|перевод|банк|реквизит|"
          r"кошел|куп(?:и|л|ю)|покуп|приобре|подписк|тариф|бюджет|стоимост|сколько стоит|цен[аыуе]\b|расход|долг|кредит|возврат|"
          r"возмест|списа|комисси|зарплат|налог|сч[её]т(?:а|у|ом|ов)?\b|инвойс|договор|"
          r"\bpay|\bpaid|purchas|\bbuy|\bprice|\bcost|budget|billing|refund|invoice|subscri|salary|transfer|money|"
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
_OWNER_ONLY = re.compile("|".join((_MONEY, _ACCESS, _PEOPLE, _FINAL, _CONSENT)))
_INVISIBLE = re.compile("[\u00ad\u200b-\u200f\u2060\ufeff\u0300\u0301]")
#: The word lists know Russian and English. Another alphabet or a word of mixed letters cannot be checked.
_UNKNOWN = re.compile(r"[^\W\d_a-zа-яё]|[а-яё][a-z]|[a-z][а-яё]")


def needs_owner(*texts: str | None) -> bool:
    """Money, access, a message to other people, an irreversible step, a request for consent or unknown letters."""
    joined = " ".join(" ".join(_INVISIBLE.sub("", text or "") for text in texts).casefold().split())
    return bool(_OWNER_ONLY.search(joined) or _UNKNOWN.search(joined))


def question_needs_owner(question: str, title: str | None, next_action: str | None) -> bool:
    return needs_owner(question, title, next_action)
