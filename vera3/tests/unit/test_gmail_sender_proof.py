"""A letter of the CI rule needs GitHub's signature and GitHub's own CI reason."""
from __future__ import annotations

import pytest
from ci_auth_headers import AUTH, CC, FROM, SUBJECT
from ingestor_gmail.sender_proof import ci_unproven

DKIM = "dkim=pass header.i=@github.com header.s=pf2014 header.b=abc"
QUOTED = AUTH.replace("header.b=abc", 'header.b="ab/c+d="')


def payload(*results, senders=(FROM,), subjects=(SUBJECT,), cc=(CC,)):
    named = {"Authentication-Results": results, "From": senders, "Subject": subjects, "Cc": cc}
    return {"headers": [{"name": n, "value": v} for n, values in named.items() for v in values]}


@pytest.mark.parametrize("result", [
    AUTH, QUOTED, AUTH.replace("; ", ";\r\n       "),
    AUTH.replace(DKIM, DKIM + "; dkim=neutral header.i=@relay.test header.b=q")])
def test_real_notice_is_proven(result):
    assert not ci_unproven(payload(result))


@pytest.mark.parametrize("sender,subject", [
    ("GitHub <noreply@github.com>", "[GitHub] A third-party application"),
    ("news of github.com <news@example.test>", SUBJECT),
    (FROM, "[zapleoceo/muai] Weekly digest"),
])
def test_letters_of_the_general_rule_are_not_judged(sender, subject):
    assert not ci_unproven(payload(senders=(sender,), subjects=(subject,), cc=()))


@pytest.mark.parametrize("results", [
    (),
    (AUTH.replace("dmarc=pass", "dmarc=fail"),),
    (AUTH.replace("header.from=github.com", "header.from=github.com.evil.test"),),
    (AUTH.replace("header.from=github.com", "header.from=evil.test"),),
    (AUTH.replace("mx.google.com", "mx.evil.test"),),
    (AUTH.split("; dmarc")[0],),
    (AUTH + "; dmarc=fail header.from=evil.test",),
    # DMARC by SPF alone.
    (AUTH.replace("dkim=pass", "dkim=fail"),),
    (AUTH.replace(DKIM + "; ", ""),),
    (AUTH.replace("header.i=@github.com", "header.i=@evil.test"),),
    (AUTH.replace("header.i=@github.com", "header.i=@github.com.evil.test"),),
    # The verdict hides in what the sender controls.
    ("mx.google.com; " + DKIM + "; spf=pass (x; dmarc=pass header.from=github.com) smtp.mailfrom=a@evil.test",),
    ("mx.google.com; " + DKIM + '; spf=pass smtp.mailfrom="a; dmarc=pass header.from=github.com; b"@evil.test',),
    (AUTH.replace(DKIM, f'spf=pass smtp.mailfrom="a; {DKIM}; b"@evil.test'),),
    (QUOTED.replace("ab/c+d=", "ab; dkim=pass header.i=@github.com; c"),),
    (QUOTED + '; spf=pass smtp.mailfrom="x"@evil.test',),
    (AUTH.replace("permitted sender)", "permitted sender))"),),
    # Gmail's header is the top one, the sender's copy is below it.
    ("mx.google.com; spf=fail smtp.mailfrom=a@evil.test", AUTH),
])
def test_imitation_is_unproven(results):
    assert ci_unproven(payload(*results))


@pytest.mark.parametrize("changes", [
    {"senders": (FROM, "x@evil.test")}, {"senders": (FROM, FROM)},
    {"subjects": (SUBJECT, "other")},
    {"cc": ()},
    {"cc": ("Subscribed <subscribed@noreply.github.com>",)},
    {"cc": ('"ci_activity@noreply.github.com" <mention@noreply.github.com>',)},
    {"cc": ("ci_activity@noreply.github.com.evil.test",)},
])
def test_other_github_letter_is_unproven(changes):
    assert ci_unproven(payload(AUTH, **changes))
