"""Все суммы одного события личного источника (почта, Telegram) с направлением, статусом и пояснением."""
from __future__ import annotations

import re
from datetime import UTC

from vera_shared.inbox import read_policy as policy
from vera_shared.money.amounts import MONEY, parse_money
from vera_shared.projects.source_identity import is_veranda_mail

from dashboard.console.finance import bidv, receipt
from dashboard.console.finance import letter_parts as lp
from dashboard.console.finance import letter_query as lq
from dashboard.console.finance import letter_words as lw
from dashboard.console.studio_team import state as st


def _own_bank_letter(row: dict, subject: str, own: frozenset[str]) -> bool:
    """Official BIDV notice about an account the owner confirmed as theirs: the triage project does not matter."""
    meta = row["meta"] or {}
    if row["source"] != "gmail" or not own:
        return False
    for body, attachment in lp._parts(row):
        letter = None if attachment else bidv.read(body, subject, str(meta.get("from") or ""), list(MONEY.finditer(body)))
        if letter and letter.account and bidv.fingerprint(row["account"], letter.account) in own:
            return True
    return False


def extract(row: dict, chats: set[str], own: frozenset[str] = frozenset()) -> list[dict]:
    """Every amount of the letter, nothing is left out: `fold` decides what is a row and what lies inside one."""
    if is_veranda_mail(row["source"], row["account"], row.get("meta")):
        return []
    if (row["source"], row["account"]) not in lq._scope():
        return []
    meta = row["meta"] or {}
    subject = str(meta.get("subject") or "")
    misprojected = row["project"] != "personal"
    if misprojected and not _own_bank_letter(row, subject, own):
        return []
    # The wrong project itself must not hide the letter again; work words, mailbox and chat still do.
    hints = {**row, "project": "personal"} if misprojected else row
    if not policy.visible(row) or policy.work_source(row, chats) or policy.names_work(hints):
        return []
    combined = "\n".join([subject, row["content"] or "", str(meta.get("from", "")), str(meta.get("chat_title", ""))])
    if lw.SENSITIVE.search(combined) or lw.OUTSIDE.search(combined):
        return []
    src = lp._name(row["source"])
    when = row["at"].replace(tzinfo=UTC).astimezone(st.TZ)
    refused = row["source"] == "gmail" and bidv.refused(row["content"] or "", subject, str(meta.get("from") or ""))
    # The bank's own subject speaks of the whole operation, words elsewhere in its text may be a footer.
    final = refused and bidv.refused("", subject, str(meta.get("from") or ""))
    found = []
    pos = -1
    public, seller, bulk = lp._public_chat(row, meta), lp._issuer(row, meta, subject), lw.SKIP.search(combined)
    letter_text = " ".join(" ".join([subject, *(body for body, _ in lp._parts(row))]).split()).casefold()
    receipts = {}
    for body, attachment in lp._parts(row):
        unsafe = lw.SENSITIVE.search(body) or lw.OUTSIDE.search(body) or policy.STEP.search(body)
        matches = list(MONEY.finditer(body))
        letter = (bidv.read(body, subject, str(meta.get("from") or ""), matches)
                  if row["source"] == "gmail" and not attachment else None)
        pair = letter is None and lp._transfer_pair(body, subject, matches)
        quoted, later = lp._quoted(body, matches) if row["source"] == "gmail" and not attachment and not letter else (set(), set())
        slip = None if letter or public else lp._document(body, subject, matches, quoted, later)
        base = group = pos + 1
        total = parse_money(matches[slip.index]) if slip and slip.index is not None else None
        if total:
            # The file may repeat the receipt of the letter, or hold its bill: one number, one sum, no two different days.
            first, day, paid = receipts.get((slip.number if slip.paid else slip.known, total), (base, None, True))
            group = first if (paid or not slip.paid) and (None in (day, slip.when) or day == slip.when) else base
            for number in {slip.number, slip.known} - {""}:
                receipts.setdefault((number, total), (group, slip.when, slip.paid))
        # Preserve original match positions: saved proposals use evt-<event>-<position>.
        for index, match in enumerate(matches):
            pos += 1
            money, cited = parse_money(match), index in quoted
            if unsafe or not money or (pair and index) or (letter and index in letter.skip):
                continue
            left = matches[index-1].end() if index else 0
            right = matches[index+1].start() if index+1 < len(matches) else len(body)
            before = body[max(left, match.start()-95):match.start()]
            after = body[match.end():min(right, match.end()+90)]
            if match["suffix"] and re.match(r"\w", body[match.end():match.end()+1]):
                continue
            line = before.rstrip().split("\n")[-1]
            # An explicit payment next to the amount outweighs every sign that takes a row away from the review.
            told = receipt.stated(line, after.split("\n")[0])
            if lw.BALANCE.search(before) and not told or cited and not told:
                continue
            nearby = line + " " + match[0] + after.split("\n")[0]
            local = line + " " + (after.split("\n")[0] if index+1 == len(matches) else "")
            if not index and not any(rx.search(local) for k, rx in lw.PATTERNS if k != "unknown"):
                local = before + " " + local
            kind = lp._direction(before, local, subject)
            bank = letter if letter and index == letter.index else None
            if bank:
                kind = "transfer" if bidv.between_own(bank, row["account"], own) else bank.kind
            elif pair:
                kind = "transfer" if any(rx.search(subject) for k, rx in lw.PATTERNS if k == "transfer") else "unknown"
            document = slip if total and index == slip.index and group == base else None
            # «$12.00 Paid January 2, 2026» over a numbered receipt is its heading, not one more payment.
            heading = bool(total == money and slip.number and slip.when and receipt.STATED.match(after.lstrip()))
            inner = bool(slip and not document and not cited and (not told or heading or group != base and money == total))
            if document:
                kind = "expense" if document.paid else "bill"
            if not kind and index and re.fullmatch(r"\s*(?:и|and|,)\s*", before, re.I):
                kind = lp._direction("", body[:matches[0].start()][-95:], subject)
            if (bulk or lw.SKIP.search(body)) and not (told or document and document.paid):
                continue
            if not kind and told:
                kind = "unknown"
            if not kind:
                continue
            context = local + " " + subject
            cur, amount = money
            tail = body[match.end():match.end()+90].split("\n")[0]
            following = MONEY.search(tail)
            ref = lw.REFERENCE.search(tail[:following.start()] if following else tail)
            ref = ref or lw.REFERENCE.search(before.split("\n")[-1])
            number = ref[1] if ref else "" if cited else str(meta.get("transaction_id") or "").strip() or (slip.number if slip else "")
            status = kind if kind in ("bill", "transfer", "refund") else "receipt" if lw.CONFIRM.search(context) else "unverified"
            if kind == "unknown":
                status = "unverified"
            elif kind in ("income", "expense") and (lw.CREDIT.search(line) or lw.DEBIT.search(line)):
                status = "receipt"
            if not told and (status in ("receipt", "unverified") and (lw.OFFER.search(line) or lw.OFFERED.match(after))
                             or public and not (ref or lw.PAYING.search(nearby))):
                status = "offer"
            if document:
                status = lp._document_status(document, line + match[0] + after, body)
            elif lw.DECLINE.search(context):
                status = "declined"
            elif lw.HOLD.search(context):
                status = "hold"
            if bank and kind != "unknown":
                status = "receipt" if kind == "expense" else kind
            if refused:
                status = "declined"
            doubt = document and status == "unverified" and lw.DECLINE.search(body) or (told or bank) and status == "declined" and not final
            if doubt or cited:
                status = "unverified"
            owner = "other" if lw.FOREIGN.search(context) else lp._party(meta.get("account_owner"))
            payer = "other" if lw.OTHER_PAYER.search(context) else lp._party(meta.get("payer"))
            account_key = bidv.fingerprint(row["account"], bank.account) if bank else ""
            if account_key in own:
                owner = payer = "self"
            key = f"evt-{row['id']}-{pos}"
            moment, fee, dated = when, None, True
            named, header = (receipt.quoted_on(body, match.start()) if cited else
                             (slip.when if slip and (inner or money == total) else None, ""))
            if bank:
                dated = bidv.trusted(bank.when, when)
                moment = bank.when if dated else when
            elif named:
                dated = receipt.trusted(named, when)
                moment = named if dated else when
            old = index in later and not (document and document.when)
            if status == "receipt" and (old or not dated and not bank):
                status = "unverified"
            reason = [lw.REASONS[status]]
            if old:
                reason.append("Сумма стоит после цитаты прежнего письма, оплата могла быть раньше")
            if doubt:
                reason.append("В письме есть слова об отказе. Сверьте, прошла ли оплата")
            if cited:
                reason.insert(0, "Из цитаты прежнего письма")
            if named and not dated:
                reason.append(f"Письмо говорит о давней оплате {named:%d.%m.%Y}, показана дата письма")
            elif cited and not named:
                reason.append("Даты в цитате нет, показана дата письма")
            if (bank or pair) and kind == "unknown" and status == "unverified":
                reason = ["Деньги ушли с вашего счёта. Укажите, расход это или перевод на другой свой счёт"
                          if account_key in own else
                          "В одном переводе указаны дебет и кредит. Сверьте, какой счёт ваш"]
            elif kind == "unknown":
                reason.append("Выберите направление по выписке")
            if owner == "other" or payer == "other":
                reason.append("Чужой счёт или другой плательщик, исключено из личного баланса")
            elif owner == "unknown" or payer == "unknown":
                reason.append("Уточните владельца счёта и плательщика")
            # Ключ перевода не зависит от того, известен ли уже счёт: иначе проведённое письмо вернётся как новое.
            day, proof = moment.date().isoformat(), ""
            if bank and bank.reference:
                proof = lp._proof("bidv", bank.reference, day, "declined" if status == "declined" else bank.kind, cur, str(amount.normalize()))
            elif number and seller and not bank and not cited:
                proof = lp._proof(seller, number, day, letter_text, str(pos))
            quote = receipt.quote(body, match.start()) if cited else ("", 0)
            text = quote[0] if cited else subject + "\n" + (body[:matches[min(quoted)].start()] if quoted else body)
            paid = receipt.paid_on(text) if cited else named
            numbers = {k: receipt.numbers(k, text) for k in receipt.NUMBERS}
            if ref:
                numbers["payment"] = {re.sub(r"[^a-z0-9]", "", ref[1].casefold())}
            number = re.sub(r"[^a-z0-9]", "", (ref[1] if ref else slip.known if slip and not cited else number).casefold())
            merchant = lp._merchant({**row, "meta": {}} if cited else row)
            if bank:
                merchant["name"] = merchant["name"] or lp._shown(bank.party)[:80]
                fee = parse_money(matches[bank.fee]) if bank.fee is not None else None
                if not dated and status in ("receipt", "refund"):
                    status = "unverified"
                reason += lp._bank_notes(bank, dated, cur, fee)
            found.append({"id": key, "rev": 0, "source": src, "merchant": merchant, "day": day,
                          "amount": str(amount), "currency": cur, "kind": kind, "title": f"{lw.TITLES[kind]} · {src}",
                          "payer": payer, "account_owner": owner, "classification": status,
                          "monthly_hint": bool(lw.MONTHLY.search(context)), "reason": ". ".join(reason),
                          "preview": ("Вложение" if attachment else "Из цитаты" if cited else "Событие") + " · " + moment.strftime("%d.%m.%Y %H:%M"),
                          "proof": proof, "evidence": [key], "needs_review": status not in lw.SETTLED,
                          "twin": lp._proof("twin", number, cur, str(amount.normalize())) if number and not inner else "",
                          "group": f"{row['id']}-{group}", "lead": bool(document), "inner": inner, "cited": cited,
                          "numbers": numbers, "quote": quote, "header": header if named else "", "letter": letter_text,
                          "paid_on": paid.date().isoformat() if paid else "",
                          "issuer": address[0] if len(address := lw.MAILBOX.findall(header)) == 1 else "" if cited else seller,
                          "received_at": when.isoformat(), "fee": str(fee[1]) if fee else "",
                          "account_key": account_key, "bank_code": bank.code if bank else "", "card": bank.card if bank else "",
                          "excerpt": lp._shown(nearby)[:180]})
    return found
