"""D2: подтверждённый провайдером домен отправителя из Authentication-Results."""
import pytest
from ingestor_gmail.message_parse import _format_event, authenticated_domain

GOOD = ("mx.google.com; dkim=pass header.i=@bybit.com header.s=s1; spf=pass smtp.mailfrom=bybit.com; "
        "dmarc=pass (p=REJECT sp=REJECT dis=NONE) header.from=bybit.com")


def hdr(value, name="Authentication-Results"):
    return {"name": name, "value": value}


@pytest.mark.parametrize("headers, from_, want", [
    ([hdr(GOOD)], "Bybit <noreply@bybit.com>", "bybit.com"),
    ([hdr("mx.google.com; dkim=pass header.d=mail.bybit.com")], "x@bybit.com", None),
    ([hdr("mx.google.com; dkim=pass header.d=bybit.com")], "x@mail.bybit.com", "mail.bybit.com"),
    ([hdr("mx.google.com; dmarc=fail header.from=bybit.com; dkim=fail header.i=@bybit.com")], "x@bybit.com", None),
    ([hdr("mx.google.com; dmarc=pass header.from=evil.io")], "x@bybit.com", None),
    ([], "x@bybit.com", None),
    # Чужой сервер первым: заголовок, дописанный отправителем, не считается.
    ([hdr("evil.example; dmarc=pass header.from=bybit.com"), hdr(GOOD)], "x@bybit.com", None),
    ([hdr(GOOD)], "no address", None),
])
def test_authenticated_domain(headers, from_, want):
    assert authenticated_domain(headers, from_) == want


def test_event_metadata_carries_only_the_verdict():
    msg = {"id": "m1", "payload": {"headers": [hdr(GOOD), hdr("Bybit <noreply@bybit.com>", "From"),
                                               hdr("Hi", "Subject")], "mimeType": "text/plain",
                                    "body": {"data": ""}}}
    meta = _format_event("me@mail.com", msg)["metadata_"]
    assert meta["auth_from"] == "bybit.com" and "dkim" not in str(meta)
