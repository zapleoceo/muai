"""Headers of a GitHub notification as Gmail returns them, with synthetic values."""
AUTH = ("mx.google.com; dkim=pass header.i=@github.com header.s=pf2014 header.b=abc; "
        "spf=pass (google.com: domain of noreply@github.com designates 192.0.2.1 as permitted sender) "
        "smtp.mailfrom=noreply@github.com; "
        "dmarc=pass (p=REJECT sp=REJECT dis=NONE) header.from=github.com")
FROM = "GitHub <notifications@github.com>"
GITHUB_HEADERS = [{"name": "Authentication-Results", "value": AUTH}, {"name": "From", "value": FROM}]
