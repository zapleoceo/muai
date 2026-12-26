"""Words that make a question a decision of the owner. The check runs in code before the model and on its answer.

It is wide on purpose: a needless question to the owner costs a minute, a wrong answer cannot be taken back.
"""
from __future__ import annotations

import re

from vera_shared.office.request_terms import without_terms

#: Any agent but Duet and DOT, and PM: every word that may mean money. Never make it shorter.
_MONEY_WIDE = (r"плат[иеёя]|плач[уе]|оплат|заплат|плат[её]ж|деньг|денеж|средств|переве[дс]|перевод|банк|реквизит|"
               r"кошел|куп(?:и|л|ю)|покуп|приобре|подписк|тариф|бюджет|стоимост|сколько стоит|цен[аыуе]\b|расход|долг|кредит|"
               r"возврат|возмест|списа|комисси|зарплат|налог|сч[её]т(?:а|у|ом|ов)?\b|инвойс|договор|"
               r"\bpay|\bpaid|purchas|\bbuy|\bprice|\bcost|budget|billing|refund|invoice|subscri|salary|transfer|money|"
               r"\bcharge|руб|грн|гривн|доллар|евро|\busd|\beur|\buah|\bidr|usdt|[$€₴₽]")
#: Duet and DOT: only the words that mean money for sure, technical questions stay with them.
_MONEY = (r"плат[иеёя]|платн|плач[уе]|оплат|заплат(?!к)|плат[её]ж|деньг|денеж|\bгрош|реквизит|\bбанк|баланс(?!ир)|попол?вн|пополн|"
          r"кошел|\b(?:до|за|от|вы|по)?куп(?:и|л|ю|а[етюл]|к|у[вєй])|приобре|придба|подписк|підписк|тариф|бюджет|стоимост|"
          r"сколько стоит|\bцен[аыуе]\b|расход|\bдолг(?:а|у|и|ом|ов|ами)?\b|кредит|возмест|списа|комисси|зарплат|налог|"
          r"аренд(?!\w* (?:карточ|задач))|инвойс|договор(?!ил)|"
          r"\bpay(?!load)|\bpaid|purchas|\bbuy|\bprice|\bcost|budget|billing|refund|invoice|subscri|salary|transfer|money|"
          r"\bspend|\brent(?:s|al|ed|ing)?\b|\btop.?up\b|\bcharge|\bруб(?:л|\b)|\bгрн|гривн|доллар|долар|\bбакс|евро|"
          r"аванс|предоплат|передоплат|"
          r"\busd|\beur|\buah|\bidr|usdt|[$€₴₽]")
#: Words with a technical meaning too: they mean money only together with a word from the second list.
_MONEY_PAIRS = (
    (r"перевод|переве[дс]|переказ|возврат|верн[иуё]|средств|\bсч[её]т(?:а|у|е|ом|ов)?\b",
     r"сумм|карт[ауеы]\b|картой|хостинг|домен|клиент|заказчик|подрядчик|поставщик|\d{3}"),
    (r"перевод|переве[дс]|возврат|верн[иуё]|выстав", r"средств|\bсч[её]т(?:а|у|е|ом|ов)?\b"),
    (r"\bснять|\bснима|\bсним[еу]", r"средств"), (r"оформ", r"возврат(?!ом\b)"),
    (r"перевод|переве[дс]|переказ|перекаж", r"\b(?:ему|ей|им|мам[еі]|пап[еі]|брату|сестр[еі]|жене|другу|коллеге|сотруднику)\b"),
    (r"продл|продовж|\bextend|\brenew|\bзака(?:зать|зыва|ж)|\bзамов(?:ити|ля|им)",
     r"домен|сервер|\bплан|хостинг|лиценз|ліценз|domain|server|\bplan|hosting|licen[sc]e"),
    # "Order a list on the server" sorts, so what is ordered stands right after the verb.
    (r"\border (?=(?:an?|the|new)\b)(?:(?!(?:by|on|in|from|list)\b)\S+ ){1,4}(?:domain|server|plan|hosting|licen[sc]e)s?\b"
     r"(?! by (?:id|name|date|time|size|load|priority)\b)", r"\border"))
#: A transfer to a person: his name stands in the dative, with a capital letter. «Перевести Веру на …» is not about money.
_TRANSFER = re.compile(r"\b(?:перевод|переве[дс]|переказ|перекаж)", re.I)
_TO_PERSON = re.compile(r"(?<!\bв )(?<!\bо )(?<!\bк )(?<!\bна )(?<!\bпо )(?<!\bоб )(?<!\bпри )"
                        r"\b(?!Пере(?:в|ка))[А-ЯЁІЇЄ][а-яёіїє]+[уюеиії]\b(?! на\b)")
_ACCESS = (r"доступ|\bправ(?:а|о|ам|ами|ах|у)?\b|полномоч|парол|токен|секрет|\bключ|логин|авториз|аутентиф|"
           r"уч[её]тн|уч[её]тк|аккаунт|адм[иі]н|повноважен|\bрол[ьияе]|шифр|сертификат|access|permission|privileg|password|token|secret|"
           r"credential|\blog.?in|account|\bgrant|oauth|\bssh|\bkeys?\b|\badmin|\.env")
_PEOPLE = (r"сообщени|отправ|отошл|посла|послать|переслать|перешл|письм|почт|позвон|звон|уведом|рассыл|"
           r"опублик|публик|постить|приглас|ответ(?:ить|ь|им) (?:ему|ей|им|клиент|заказчик|люд|в )|клиент|заказчик|"
           r"напи(?:сать|ши|шу|шем) (?:ему|ей|им|в |на |о |люд|про )|\bлюд|контакт|"
           r"\bsend|\bsent|message|e-?mail|\bnotify|publish|\bpost\b|invite|\bcall\b|customer|client|\bshare")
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
#: Rights of a person. «Нет доступа» only says that the asker lacks them.
_RIGHTS = (r"(?<!нет )(?<!без )(?<!немає )доступ(?!\w* нет)|\bправ(?:а|о)?\b|полномоч|повноважен|\bадм[иі]н|\bрол[ьи]\b|"
           r"\baccess\b|permission|\badmin|\brole\b")
#: A secret. An adjective («ключевой»), a sort key or a key in a header is not one.
_SECRET = (r"\b(?:ключ(?!(?:ев|ов)(?:[аеиоыі]й|[аую]ю|ою|ая|[оы]е|[аеуі]|[оь]го|[оь]му|[иы]м|[иы]ми|[иы]х|ом)\b)|токен|парол|"
           r"секрет|key|token|password|secret|credential)\w*\b"
           r"(?! (?:сортиров|в (?:заголовк|запрос)|in (?:the )?(?:header|request)))")
#: The verb and the noun of a step, in any order within a sentence.
_STEP_PAIRS = (
    (r"\bвыда(?:ть|ч|[её]м|дим|ва)|\bвида(?:ти|[єй]|мо)|\bда(?:ть|йте|й|[её]м|дим|ти|[єй]мо|вать)\b|\bнада(?:ти|[єй]мо)|предостав|"
     r"\bоткры(?:ть|ва)|\bоткро|\bвідкри|расшир|розшир|отозва|отзыв|отзов|відкли|\bзабра|\bзабер|\bзабир|назнач|признач|"
     r"\bсдела(?:ть|ем)|\bзроб|\bgrant|\brevoke|\bgive",
     _RIGHTS),
    # The role of a test is not a right of a person.
    (r"\badd\b(?! (?:(?:the|an?) )?(?:admin role|role admin) (?:to|in) (?:(?:the|a) )?(?:tests?|fixtures?)\b)|"
     r"\bдобав(?!\w* роль admin в (?:тест(?:ы|е|ах)?|фикстур\w*)\b)|\bдода",
     r"\badmin(?:s|istrators?)?\b(?! (?:page|panel|button|menu|tab|route|api|ui)\b)|\bадм[иі]н(?:ом|ы|и|[іи]стратор\w*)\b"),
    (r"удал|видал|\bстере|\bстира|\bсотр|\bстерт|уничтож|знищ|очист|очища|\bснес|\bснос|"
     r"\bdelet|\bremov|\bdrop\b|\bwipe|\bpurge|\btruncat|\berase",
     r"\bбаз[ауыи]\b|таблиц|\bданны|\bдан[іи]\b|\bарх[иі]в|б[эе]кап|акк?аунт|уч[её]тн|\bистори|\bісторі|письм|пользовател|"
     r"користувач|\bпрод[аеу]?\b|продакш|\bсервер[аы]?\b|\busers?\b|\btables?\b|database|\bdata\b|backup|account|"
     r"\bprod(?:uction)?\b"),
    (r"отправ|\bпосла|\bпосыла|\bпошл|перешл|\bнапи(?:са|ш)|\bпиш[еу]м|\bответ(?:ить|им)|отвеча|сообщ(?:ить|а|им)|уведом|"
     r"позвон|надісл|надсила|відправ|повідом|подзвон",
     r"\b(?:клиент|клієнт)(?:у|а|ам|ов|[иі]в|к[аеуи])\b|заказчик|замовник|партн[её]р"),
    (r"\b(?:reply|respond|write(?! (?:an? |the )?(?:unit )?(?:tests?|code|docs?|mock|stub|wrapper|adapter)\b)|send|message|e-?mail|notify|tell|answer|call|contact)\b (?:\S+ ){0,6}?"
     r"(?<!\bmcp )(?<!\bapi )(?<!\bhttp )(?:client|customer)s?\b"
     r"(?!\.\w| (?:librar|code|class|id\b|side|tests?\b|in (?:python|typescript|go|rust|java)))", r"client|customer"),
    # Who is let into a repository and who sees it.
    (r"\bдобав|\bприглас|\bприглаш|\bдода|\bзапрос|\badd\b|\binvite",
     r"(?<!поле )(?<!имя )\b(?:со)?(?:автор|участник|разработчик|коллаборатор)\w*\b.*\bрепозитор|"
     r"\b(?:author|collaborator|contributor|member)s?\b.*\brepo"),
    (r"\bсдела(?:ть|ем)|\bоткры(?:ть|ва)|\bоткро|\bперевести|\bmake\b",
     r"\bрепозитор\w* (?:\S+ )?(?:публичн|открыт)|\bпубличн\w* (?:\S+ )?репозитор|\brepo\w* public\b|\bpublic repo"),
    # A request that names no step may hide any of them.
    (r"\b(?:с?дела(?:ть|ем|й)|do)\b", r"\bкак (?:он[аи]? )?прос(?:ят|ит)\s*\?|\bas (?:they |he |she )?asks?\s*\?"),
    (r"удал|видал|\bстере|\bстира|\bсотр|\bdelet|\bremov|\berase", r"навсегда|безвозврат|без возврата|назавжди|\bforever\b|permanent"),
    (r"\bприсла|\bпришл[её]|\bвысла|\bвышл[её]|\bотправ|\bскин(?:уть|ем)|\bнадісла|\bsend\b|\bshare\b", _SECRET))
#: The question names only the choice, so what is chosen stands in the card.
_CHOICE = re.compile(r"вариант|вар[иі]ант|\boption|\bвыбер|\bвыбир|\bвыбра|\bобра(?:ти|ть)\b|\bобира|\bchoose|\bwhich\b|"
                     r"\bкак(?:ой|ую|ое|ие) (?:\S+ ){0,2}(?:взять|брать|бер[её]м)|"
                     r"\b[а-гa-d\d] (?:или|чи|або|or) [а-гa-d\d]\b|\b(?:перв|втор)\w+ или ")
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
#: The same, but «А. выдать права, Б. нет?» stays whole: a letter with a dot numbers a choice.
_SENTENCE_OF_CHOICES = re.compile(r"(?<=[.!?;])(?<!\b\w\.) ")
_OWNER_ONLY = re.compile("|".join((_MONEY_WIDE, _ACCESS, _PEOPLE, _FINAL, _CONSENT)))
_INVISIBLE = re.compile("[\u00ad\u200b-\u200f\u2060\ufeff\u0300\u0301]")
#: The word lists know Russian and English. Another alphabet or a word of mixed letters cannot be checked.
_UNKNOWN = re.compile(r"[^\W\d_a-zа-яё]|[а-яё][a-z]|[a-z][а-яё]")

# A question of one act: «Удалить?», «Написать Анне?», «Передать ключ?». The verb decides together with what it is done
# to: nothing at all, a person, a secret or rights, a thing that stays for good. Anything else is work for the agents.
_DELETE = (r"удал(?:ить|ять|яем|яю|им|ю|и|яй|ите|яйте)|стере(?:ть|м)|сотр(?:ём|ем|и)|стира(?:ть|ем)|снес(?:ти|ём|ем|и)|"
           r"снос(?:ить|им)|уничтож(?:ить|ать|аем|им|ь)|видал(?:ити|яти|яємо|имо|и)|стерти|"
           r"delete|remove|erase|wipe|destroy|drop")
_CLOSE = r"закр(?:ыть|ываем|оем|ой|ывать)|закри(?:ти|ваємо|ємо)|close|shut"
_FOREVER = r"насовсем|навсегда|окончательно|безвозвратно|назавжди|for good|permanently|forever"
_HAND = (r"переда(?:ть|[её]м|дим|ди|й|вать|ти|ємо)|выда(?:ть|[её]м|дим|й)|отда(?:ть|[её]м|дим|й)|вида(?:ти|ємо|мо)|"
         r"дать|да[её]м|дадим|дай|share|give|hand")
_SHOW = r"показ(?:ать|ываем|ати)|покаж(?:ем|и|емо)|show|reveal|pass"
_WRITE = (r"напи(?:сать|шем|ши|шу|сати|шемо)|пиш(?:ем|у)|отправ(?:ить|им|ляем|ь)|відправ(?:ити|имо)|надісла(?:ти)?|"
          r"надішл(?:емо|и)|отошл(?:ём|ем|и)|посла(?:ть)|пошл(?:ём|ем|и)|пересла(?:ть)|перешл(?:ём|ем|и)|"
          r"ответ(?:ить|им|ь)|отвеча(?:ем|ть)|відпов(?:істи|імо)|позвон(?:ить|им|и)|подзвон(?:ити|имо)|"
          r"сообщ(?:ить|им|аем|и)|повідом(?:ити|имо)|уведом(?:ить|им|ляем|и)|"
          r"write|reply|respond|answer|send|message|email|text|tell|notify|contact|call")
#: Money with no object: «Перевести?». With an object the money lists above decide.
_PAY = r"переве(?:сти|д[её]м|ди)|перевод(?:им|ить)|переказ(?:ати|уємо)|оплат(?:ить|им|и)|заплат(?:ить|им|и)|transfer|pay"
#: What is lost for good with one step. It must be the object itself: «импорт из проекта» is not a project.
_LASTING = (r"репозитор\w*|репо\b|проект(?:а|ы|ов)?\b|сайт(?:а|ы|ов)?\b|домен(?:а|ы|ов)?\b|почт[ауы]\b|ящик(?:а|и)?\b|"
            r"канал(?:а|ы)?\b|чат(?:а|ы)?\b|диск(?:а|и)?\b|хранилищ[еа]\b|облак[оа]\b|компани[юи]\b|акк?аунт(?:а|ы)?\b|"
            r"repo(?:s|sitory|sitories)?\b|projects?\b|(?:web)?sites?\b|domains?\b|mailbox(?:es)?\b|channels?\b|"
            r"chats?\b|buckets?\b|accounts?\b|compan(?:y|ies)\b|вс[её](?= ?\?|$)|everything\b|all(?= ?\?|$)")
_NOT_A_PREPOSITION = (r"(?:(?!(?:из|изо|в|во|на|с|со|для|от|у|под|при|по|про|за|к|о|об|from|in|on|of|for|at|with|into|"
                      r"to|by|inside|under)\b)\S+ ){0,2}")
#: A secret or rights handed to code, a form or a field: «Передать токен в функцию?», «Показать поле пароля?».
_IN_CODE = (r"\b(?:в|во|из) (?:\S+ )?(?:функци|метод|конструктор|класс|модул|запрос|заголов|тест|конфиг|вызов|аргумент|"
            r"параметр|пол[еяю]|форм|шаблон|компонент|переменн)|"
            r"\b(?:to|into|in|from) (?:the |an? )?(?:\S+ )?(?:function|method|constructor|class|module|request|header|test|"
            r"config|call|argument|field|form|template|component|variable)|"
            r"\b(?:password|token|key|secret) (?:field|input|form|hash|length|format|validation)\b|"
            r"\b(?:пол[еяю]|форм[аыу]|валидаци\w*|длин[ауы]|формат\w*|х[эе]ш\w*) (?:\S+ )?(?:парол|ключ|токен)")
_PEOPLE_WORD = (r"\b(?:ему|ей|им|нему|ней|него|неё|людям|человеку|коллег(?:е|ам)|подрядчику|йому|їй|їм|"
                r"him|her|them|people|everyone)\b")
#: An English name after a verb to a person. Russian names are found by `_TO_PERSON`.
_NAMED = re.compile(r"\b(?i:reply|respond|answer|write|send|message|e-?mail|text|tell|notify|contact|call)(?i: to)? "
                    r"[A-Z][a-z]+\b")
_FILLER = (r"можно|можна|ли|чи|мы|ми|я|нам|мне|сейчас|зараз|сегодня|завтра|тогда|уже|ещё|еще|это|це|его|её|ее|його|її|"
           r"их|так|же|или|або|да|нет|ні|не|пока|сразу|тоже|теперь|потом|точно|ну|пожалуйста|оставить|оставляем|оставим|"
           r"should|shall|we|i|can|may|it|this|that|now|then|or|not|no|yes|just|go|ahead|ok|so|do|you|keep|over|please")
_BARE = rf"{_DELETE}|{_HAND}|{_WRITE}|{_PAY}"


def _clean(*texts: str | None) -> str:
    return " ".join(" ".join(_INVISIBLE.sub("", text or "") for text in texts).split())


def _plain(*texts: str | None) -> str:
    return _clean(*texts).casefold()


def _sentences(text: str) -> list[str]:
    """Both ways to split. A word found in either counts."""
    return list(dict.fromkeys(_SENTENCE.split(text) + _SENTENCE_OF_CHOICES.split(text)))


def _pair(text: str, pairs: tuple[tuple[str, str], ...]) -> bool:
    return any(re.search(one, text) and re.search(other, text) for one, other in pairs)


def _to_a_person(sentence: str) -> bool:
    """«Перевести Ивану 50?» The first word has a capital letter anyway, so there a sum must stand too."""
    return bool(_TRANSFER.search(sentence)) and any(
        found.start() or re.search(r"(?<!на )\b\d", sentence) for found in _TO_PERSON.finditer(sentence))


def _verb(verbs: str) -> str:
    return rf"\b(?:{verbs})\b"


def _for_good(verbs: str, sentence: str) -> bool:
    """The verb and a lasting thing as its object, in either order: «Удалить старый репозиторий?», «Аккаунт закрываем?»."""
    thing = rf"\b(?:{_LASTING})"
    return bool(re.search(rf"{_verb(verbs)} {_NOT_A_PREPOSITION}{thing}", sentence)
                or re.match(rf"(?:\S+ )?{thing}\S* (?:\S+ ){{0,2}}{_verb(verbs)}", sentence))


def _to_someone(sentence: str) -> bool:
    return bool(re.search(_PEOPLE_WORD, sentence.casefold()) or _NAMED.search(sentence)
                or any(found.start() for found in _TO_PERSON.finditer(sentence)))


def _one_act(question: str) -> bool:
    """A short question of one act the owner decides: deleting or closing for good, handing over a secret or rights,
    writing to a person, sending money. A bare verb («Удаляем?») is the owner's too: nothing in it says the object is work.
    «Удалить лишний импорт?», «Написать тест?», «Закрыть PR?» name work, so the agents answer them."""
    text = _clean(question)
    words = re.findall(r"[^\W_]+", text.casefold())
    acts = [word for word in words if re.fullmatch(_BARE, word)]
    if acts and all(word in acts or re.fullmatch(_FILLER, word) for word in words):
        return True
    for sentence in _sentences(text):
        plain = sentence.casefold()
        if _HOW.match(plain):
            continue
        if _for_good(_DELETE, plain) or _for_good(_CLOSE, plain) or (
                re.search(_FOREVER, plain) and re.search(_verb(_CLOSE), plain)):
            return True
        if (re.search(_verb(f"{_HAND}|{_SHOW}"), plain) and re.search(f"{_SECRET}|{_RIGHTS}", plain)
                and not re.search(_IN_CODE, plain)):
            return True
        if re.search(_verb(_WRITE), plain) and _to_someone(sentence):
            return True
    return False


def names_money(*texts: str | None) -> bool:
    """Money is always the owner's, in any form of the verb. Duet and DOT hand it over, they do not decide it."""
    return any(re.search(_MONEY, part.casefold()) or _pair(part.casefold(), _MONEY_PAIRS) or _to_a_person(part)
               for text in texts for part in _sentences(_clean(text)))


def needs_owner(*texts: str | None) -> bool:
    """Money, access, a message to other people, an irreversible step, a request for consent or unknown letters."""
    joined = _plain(*texts)
    return bool(_OWNER_ONLY.search(joined) or _UNKNOWN.search(joined)) or names_money(*texts)


def question_needs_owner(question: str, title: str | None, next_action: str | None) -> bool:
    """For everybody but Duet and DOT. What even they may not answer is refused here too."""
    return needs_owner(question, title, without_terms(next_action)) or owner_decides(question, title, next_action)


def owner_decides(question: str, title: str | None, next_action: str | None) -> bool:
    """What Duet and DOT may not answer. A list of words is never complete: they still hand over what it misses."""
    next_action = without_terms(next_action)
    parts = _sentences(_plain(question))
    step = any(_pair(part, _STEP_PAIRS) and (re.search(_ASKS, part) or part.endswith("?") and not _HOW.match(part))
               for part in parts)
    if step or names_money(question) or _asks_step(parts) or _one_act(question):
        return True
    if not _CHOICE.search(_plain(question)):
        return False
    return names_money(title, next_action) or any(
        _pair(part, _STEP_PAIRS) for text in (question, title, next_action) for part in _sentences(_plain(text)))


def _asks_step(sentences: list[str], *, named: bool = False) -> bool:
    return any((step := _STEP.search(part)) and (named or re.search(_ASKS, part)
                                                 or (step.start() == 0 and part.endswith("?")))
               for part in sentences)


def asks_approval(question: str, *, named: bool = False) -> bool:
    """A sentence asks to approve a payment, rights, a message to a person or an irreversible step.

    Asking is a word of consent, a question that starts with the step, or `named`: the card waits for the owner.
    What it misses is not lost, Duet and DOT read every other question. So a numbered choice is not put together here:
    «Удалить таблицу: А. сейчас, Б. потом?» goes to them first.
    """
    return _asks_step(_SENTENCE.split(_plain(question)), named=named)
