"""Focused E2 routing and asynchronous E5 boundary tests."""
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from unittest import IsolatedAsyncioTestCase, TestCase

from vera_shared.office.ports.model_gateway import Completed, ModelInfo, QuotaWait
from vera_shared.office.routing.policy import (
    ExecutorSnapshot,
    OwnerPin,
    RoutingInput,
    RoutingRule,
    TriageAdvice,
    route,
)
from vera_shared.office.routing.triage import TriageWork, suggest

NOW = datetime(2026, 12, 12, 15, tzinfo=UTC)
RULES = (RoutingRule("code", 1, ("secondary",)),
         RoutingRule("code", 2, ("primary", "secondary")),
         RoutingRule("code", 3, ("other",), active=False))
TASK = RoutingInput("code", "Vera", 3, frozenset(("a", "b", "c")))


def ready(executor_id: str, tier: str = "primary") -> ExecutorSnapshot:
    return ExecutorSnapshot(
        executor_id, tier, "ready", "ok", NOW + timedelta(seconds=5),
        frozenset(("Vera",)), 0, 1, frozenset(("subscription",)),
    )


class RouteTests(TestCase):
    def test_version_and_order_are_deterministic(self):
        a, b, c = ready("a"), ready("b"), ready("c", "secondary")
        for views in ((c, b, a), (a, b, c), (b, c, a)):
            decision = route(TASK, RULES, views, now=NOW)
            self.assertEqual(decision.rule_version, 2)
            self.assertEqual(decision.executor_ids, ("a", "b", "c"))

    def test_leased_or_accepted_never_dispatches(self):
        for state in ({"live_lease": True}, {"accepted": True}):
            task = replace(TASK, pin=OwnerPin("a"), **state)
            self.assertEqual(route(task, RULES, (ready("a"),), now=NOW).reason,
                             "lease_or_accept")

    def test_unready_expired_paused_quota_full_and_forbidden_are_excluded(self):
        good = ready("a")
        changes = (
            {"status": "enrolling"}, {"status": "offline"}, {"status": "disabled"},
            {"ready_until": None}, {"ready_until": NOW},
            {"paused_until": NOW + timedelta(seconds=1)}, {"quota_state": "exhausted"},
            {"active_leases": 1}, {"projects_available": frozenset(("SIM",))},
            {"executor_id": "not-authorized"},
        )
        for fields in changes:
            with self.subTest(fields=fields):
                result = route(TASK, RULES, (replace(good, **fields), ready("b")), now=NOW)
                self.assertEqual(result.executor_ids, ("b",))

    def test_owner_pin_overrides_order_not_hard_eligibility(self):
        a, c = ready("a"), ready("c", "secondary")
        task = replace(TASK, pin=OwnerPin("c", "subscription"))
        result = route(task, RULES, (a, c), now=NOW, advice=TriageAdvice(3, "a"))
        self.assertEqual(result.executor_ids, ("c",))
        self.assertEqual(result.pinned_model, "subscription")
        for unavailable in (replace(c, quota_state="exhausted"), replace(c, status="offline"),
                            replace(c, subscription_models=frozenset())):
            with self.subTest(unavailable=unavailable):
                result = route(task, RULES, (a, unavailable), now=NOW)
                self.assertEqual(result.reason, "pin_unavailable")
                self.assertFalse(result.executor_ids)
        forbidden = replace(task, authorized_executors=frozenset(("a",)))
        self.assertEqual(route(forbidden, RULES, (a, c), now=NOW).reason, "pin_unavailable")

    def test_only_current_eligible_triage_advice_has_effect(self):
        views = ready("a"), ready("c", "secondary"), ready("not-authorized")
        self.assertEqual(route(TASK, RULES, views, now=NOW,
                               advice=TriageAdvice(3, "c")).executor_ids, ("c", "a"))
        for advice in (TriageAdvice(2, "c"), TriageAdvice(3, "not-authorized")):
            self.assertEqual(route(TASK, RULES, views, now=NOW,
                                   advice=advice).executor_ids, ("a", "c"))

    def test_ambiguous_duplicate_rows_fail_closed(self):
        with self.assertRaisesRegex(ValueError, "snapshot IDs"):
            route(TASK, RULES, (ready("a"), ready("a")), now=NOW)
        ambiguous = (*RULES, RoutingRule("code", 2, ("secondary",)))
        with self.assertRaisesRegex(ValueError, "version"):
            route(TASK, ambiguous, (ready("a"),), now=NOW)

    def test_unknown_task_type_is_not_routed(self):
        self.assertEqual(route(replace(TASK, task_type="unknown"), RULES,
                               (ready("a"),), now=NOW).reason, "no_rule")


class GatewayFake:
    calls = 0

    def __init__(self, reply, *, subscription=True):
        self.reply = reply
        self.subscription = subscription
        self.catalog_calls = 0

    async def catalog(self):
        self.catalog_calls += 1
        return (ModelInfo("subscription", self.subscription, ("batch",)),)

    async def complete(self, model, completion):
        self.calls += 1
        assert model == "subscription" and completion.priority == "batch"
        assert completion.json_schema["additionalProperties"] is False
        return self.reply


class InboxFake:
    def __init__(self, *, open_at_commit=True):
        self.open_at_commit = open_at_commit
        self.advice = []
        self.attempts = []

    async def record_before_accept(self, task_id, advice):
        self.attempts.append((task_id, advice))
        if not self.open_at_commit:
            return False
        self.advice.append(advice)
        return True


WORK = TriageWork("task-1", 3, ("a", "c"), "subscription", "code", "redacted")


class TriageTests(IsolatedAsyncioTestCase):
    async def test_one_subscription_request_and_epoch_envelope(self):
        gateway = GatewayFake(Completed({"executor_id": "c"}, "subscription", "test"))
        inbox = InboxFake()
        self.assertEqual(await suggest(WORK, gateway, inbox), "recorded")
        self.assertEqual(gateway.calls, 1)
        self.assertEqual(inbox.advice, [TriageAdvice(3, "c")])

    async def test_paid_and_post_accept_do_not_call_completion(self):
        gateway = GatewayFake(None, subscription=False)
        inbox = InboxFake()
        self.assertEqual(await suggest(replace(WORK, accepted=True), gateway, inbox),
                         "stale")
        self.assertEqual(gateway.catalog_calls, 0)
        self.assertEqual(await suggest(WORK, gateway, inbox), "not_subscription")
        self.assertEqual(gateway.calls, 0)

    async def test_exhausted_quota_never_falls_back(self):
        gateway = GatewayFake(QuotaWait(None, "exhausted"))
        inbox = InboxFake()
        self.assertEqual(await suggest(WORK, gateway, inbox), "quota_wait")
        self.assertEqual(gateway.calls, 1)
        self.assertFalse(inbox.attempts)

    async def test_only_valid_output_is_forwarded(self):
        for model, output in (("subscription", "c"), ("subscription", {"executor_id": "z"}),
                              ("different", {"executor_id": "c"})):
            with self.subTest(model=model, output=output):
                gateway = GatewayFake(Completed(output, model, "test"))
                inbox = InboxFake()
                self.assertEqual(await suggest(WORK, gateway, inbox), "invalid_output")
                self.assertFalse(inbox.attempts)

    async def test_accept_or_reoffer_during_model_call_rejects_compare_and_set(self):
        gateway = GatewayFake(Completed({"executor_id": "c"}, "subscription", "test"))
        inbox = InboxFake(open_at_commit=False)
        self.assertEqual(await suggest(WORK, gateway, inbox), "stale")
        self.assertEqual(inbox.attempts, [("task-1", TriageAdvice(3, "c"))])
        self.assertFalse(inbox.advice)
