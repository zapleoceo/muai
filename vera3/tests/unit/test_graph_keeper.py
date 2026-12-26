"""Одно правило «кого оставить» и один рабочий домен.

Три места (`collisions.pick_keeper`, `merge_candidates.recommend_keep`,
`dupe_actions.heaviest`) раньше решали это каждое по-своему. Здесь их старые тела
сохранены как эталон и сверены с новыми на случайных наборах: результат выбора
не должен поменяться ни в одном месте. Имена и адреса вымышленные.
"""
from __future__ import annotations

import random

import pytest
from vera_shared.graph import dupe_detect, twin_suggest
from vera_shared.graph.collisions import pick_keeper
from vera_shared.graph.dupe_actions import heaviest
from vera_shared.graph.dupe_keys import WORK_DOMAIN, is_work_email
from vera_shared.graph.dupe_snapshot import Ent
from vera_shared.graph.keeper import choose_keeper
from vera_shared.graph.merge_candidates import data_weight, recommend_keep

ROUNDS = 2000


# ─── старые тела до MEM-17, дословно ────────────────────────────────────────


def _old_pick_keeper(candidates):
    ranked = sorted(candidates, key=lambda c: (-c["weight"], c["id"]))
    return ranked[0], ranked[1]


def _old_recommend_keep(a, b):
    if data_weight(a) != data_weight(b):
        return a["id"] if data_weight(a) > data_weight(b) else b["id"]
    return min(a["id"], b["id"])


def _old_heaviest(ents):
    return min(ents, key=lambda e: (-e.degree, e.id))


def _old_is_work(mail):
    return mail.lower().endswith("@itstep.org")


# ─── случайные наборы: малые числа, чтобы равенства встречались часто ───────


def _ids(rng, n):
    """Номера с повторами иногда: правило должно вести себя как раньше и тогда."""
    pool = range(1, 3 * n + 1)
    return [rng.choice(pool) for _ in range(n)] if rng.random() < 0.2 \
        else rng.sample(pool, n)


class TestSameResultAsBefore:

    def test_pick_keeper(self):
        rng = random.Random(17)
        for _ in range(ROUNDS):
            n = rng.randint(2, 6)
            cands = [{"id": i, "name": "Test Person", "weight": rng.randint(0, 3),
                      "sources": []} for i in _ids(rng, n)]
            old = _old_pick_keeper(cands)
            new = pick_keeper(cands)
            assert new[0] is old[0] and new[1] is old[1], cands

    def test_recommend_keep(self):
        rng = random.Random(18)
        for _ in range(ROUNDS):
            a, b = ({"id": i, "aliases": rng.randint(0, 2), "relationships": rng.randint(0, 2),
                     "groups": rng.randint(0, 2)} for i in _ids(rng, 2))
            assert recommend_keep(a, b) == _old_recommend_keep(a, b), (a, b)
            assert recommend_keep(b, a) == _old_recommend_keep(b, a), (b, a)

    def test_heaviest(self):
        rng = random.Random(19)
        for _ in range(ROUNDS):
            ents = [Ent(id=i, type="person", name="Test Person", degree=rng.randint(0, 3))
                    for i in _ids(rng, rng.randint(1, 6))]
            assert heaviest(ents) is _old_heaviest(ents), ents


class TestRule:

    def test_more_data_wins(self):
        assert choose_keeper([(5, 1), (9, 4)], lambda x: x[1], lambda x: x[0]) == (9, 4)

    def test_tie_keeps_smaller_number(self):
        assert choose_keeper([(9, 2), (5, 2)], lambda x: x[1], lambda x: x[0]) == (5, 2)

    def test_empty_is_an_error(self):
        with pytest.raises(ValueError):
            choose_keeper([], lambda x: x, lambda x: x)


class TestWorkDomain:

    @pytest.mark.parametrize("addr", ["anna.test@itstep.org", "Anna.Test@ITSTEP.ORG",
                                      "@itstep.org"])
    def test_work(self, addr):
        assert is_work_email(addr)

    @pytest.mark.parametrize("addr", ["anna.test@itstep.org.example", "anna@evil-itstep.org",
                                      "anna@mail.itstep.org", "itstep.org", "", None,
                                      "anna@example.test"])
    def test_not_work(self, addr):
        assert not is_work_email(addr)

    def test_same_answer_as_before(self):
        rng = random.Random(20)
        parts = ["anna", "@", "itstep.org", ".example", "evil-", "mail.", "ITSTEP.ORG", ""]
        for _ in range(ROUNDS):
            mail = "".join(rng.choice(parts) for _ in range(rng.randint(1, 4)))
            assert is_work_email(mail) == _old_is_work(mail), mail

    def test_defined_once(self):
        assert WORK_DOMAIN == "itstep.org"
        assert not hasattr(dupe_detect, "WORK_DOMAIN")
        assert not hasattr(twin_suggest, "WORK_DOMAIN")
