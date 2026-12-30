"""Guard the website prompt contract, without calling a model or external service."""

from dashboard.stepan_public_role import PUBLIC_PROMPT


def test_public_demo_sales_scope():
    assert len(PUBLIC_PROMPT) < 2000
    for term in ("Stepan", "Instagram", "WhatsApp", "per lead", "visitor's language",
                 "at most one", "fictional buyer message"):
        assert term in PUBLIC_PROMPT


def test_demo_separates_product_handoff_from_chat_capabilities():
    assert "on connected channels" in PUBLIC_PROMPT
    assert "only replies in this chat" in PUBLIC_PROMPT
    assert "no tools" in PUBLIC_PROMPT
    assert "Never ask for or repeat contact details" in PUBLIC_PROMPT
    assert "Never promise later contact" in PUBLIC_PROMPT
    assert "@" not in PUBLIC_PROMPT and "://" not in PUBLIC_PROMPT
