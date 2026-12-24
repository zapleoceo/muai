"""A letter that names GitHub is trusted only with Gmail's own DMARC pass."""
from __future__ import annotations

import pytest
from ci_auth_headers import AUTH, FROM
from ingestor_gmail.sender_proof import github_unproven


def payload(*results, senders=(FROM,)):
    return {"headers": [{"name": "Authentication-Results", "value": r} for r in results]
            + [{"name": "From", "value": s} for s in senders]}


def test_real_github_and_other_senders_pass():
    assert not github_unproven(payload(AUTH))
    assert not github_unproven(payload(AUTH.replace("; ", ";\r\n       ")))
    assert not github_unproven(payload(senders=("Shop <news@example.test>",)))
    assert not github_unproven({})


@pytest.mark.parametrize("results", [
    (),
    (AUTH.replace("dmarc=pass", "dmarc=fail"),),
    (AUTH.replace("header.from=github.com", "header.from=github.com.evil.test"),),
    (AUTH.replace("header.from=github.com", "header.from=evil.test"),),
    (AUTH.replace("mx.google.com", "mx.evil.test"),),
    (AUTH.split("; dmarc")[0],),
    # The verdict hides in what the sender controls.
    ("mx.google.com; spf=pass (x; dmarc=pass header.from=github.com) smtp.mailfrom=a@evil.test",),
    ('mx.google.com; spf=pass smtp.mailfrom="a; dmarc=pass header.from=github.com; b"@evil.test',),
    (AUTH + "; dmarc=fail header.from=evil.test",),
    # Gmail's header is the top one, the sender's copy is below it.
    ("mx.google.com; spf=fail smtp.mailfrom=a@evil.test", AUTH),
])
def test_imitation_is_unproven(results):
    assert github_unproven(payload(*results))


@pytest.mark.parametrize("senders", [
    (FROM, "x@evil.test"), (FROM, FROM), ("GitHub <notifications@github.com.evil.test>",),
    ('"notifications@github.com" <x@evil.test>',),
])
def test_odd_sender_is_unproven(senders):
    assert github_unproven(payload(AUTH, senders=senders))
