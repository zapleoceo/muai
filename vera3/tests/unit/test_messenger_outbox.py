"""WhatsApp and Zalo hand events to the gateway with one and the same outbox code.

Each image is built from its own service folder, so the module is kept as two copies.
"""
from __future__ import annotations

from pathlib import Path

SERVICES = Path(__file__).resolve().parents[2] / "services"


def test_whatsapp_and_zalo_outbox_copies_are_identical():
    whatsapp = (SERVICES / "ingestor-whatsapp" / "outbox.mjs").read_bytes()
    zalo = (SERVICES / "ingestor-zalo" / "outbox.mjs").read_bytes()
    assert whatsapp == zalo, "edit both copies of outbox.mjs together"


def test_both_services_deliver_through_the_outbox():
    for service in ("ingestor-whatsapp", "ingestor-zalo"):
        source = (SERVICES / service / "delivery.mjs").read_text(encoding="utf-8")
        assert "from './outbox.mjs'" in source, service
        assert "transport(" not in source, service
