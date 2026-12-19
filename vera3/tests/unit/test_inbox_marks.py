from dashboard.console.inbox import marks


def test_waits_for_owner_only_for_open_owner_reactions():
    assert marks.waits_for_owner({"reaction": "needs_owner", "status": "decided"})
    assert marks.waits_for_owner({"reaction": "security_alert", "status": "new"})
    assert not marks.waits_for_owner({"reaction": "needs_owner", "status": "closed"})
    assert not marks.waits_for_owner({"reaction": "spam", "status": "decided"})
    assert not marks.waits_for_owner(None)


def test_reactions_match_contract():
    from vera_shared.inbox.contracts import REACTIONS
    assert marks.REACTIONS == REACTIONS


def test_can_expect_needs_ready_open_security_alert():
    alert = {"reaction": "security_alert", "status": "decided"}
    assert marks.can_expect(alert, True)
    assert not marks.can_expect(alert, False)
    assert not marks.can_expect({**alert, "status": "closed"}, True)
    assert not marks.can_expect({"reaction": "spam", "status": "decided"}, True)
    assert not marks.can_expect(None, True)
