"""Compatibility import for vera_shared.inbox.event_repo."""
import sys

from vera_shared.inbox import event_repo

sys.modules[__name__] = event_repo
