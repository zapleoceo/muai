import pytest
from dashboard.console.financier.event_queue import progress_status


@pytest.mark.parametrize(("decision", "question", "expected"), [
    ("clarify", "open", "waiting_owner"),
    ("clarify", "answered", "done"),
    ("clarify", "resolved", "done"),
    ("clarify", None, "left"),
    ("clarify", "unknown", "left"),
    (None, "open", "left"),
    ("include", None, "done"),
])
def test_event_progress(decision: str | None, question: str | None, expected: str) -> None:
    assert progress_status(decision, question) == expected
