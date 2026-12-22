"""IT STEP cards created before the Office stopped taking them. Creation is closed, reading is not."""
from contextlib import contextmanager
from unittest.mock import patch


@contextmanager
def legacy_jira_cards():
    with patch("vera_shared.room.jira_only.is_jira_only", return_value=False):
        yield
